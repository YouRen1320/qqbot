"""Provider-neutral chat client with capability-aware provider fallbacks."""

import asyncio
import json
import os
import re
import time
import uuid
import warnings
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace

import httpx

# Avoid an undocumented startup network request; operators may explicitly override this before import.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "true")

# litellm 的流返回有时缺字段，pydantic 会打 "Pydantic serializer warnings: ..."
# 一天能刷十几条纯噪音，运行毫无影响。在 import litellm 之前装 filter。
warnings.filterwarnings(
    "ignore",
    message="Pydantic serializer warnings",
    category=UserWarning,
)
import litellm
from litellm import acompletion
from litellm.exceptions import (
    APIError,
    AuthenticationError,
    BadRequestError,
    RateLimitError,
    Timeout,
)
from nonebot.log import logger

from . import omni_circuit

# 关 litellm 自带 verbose 和遥测，避免污染日志和外联
litellm.suppress_debug_info = True
litellm.telemetry = False
litellm.drop_params = True  # 自动丢弃 provider 不支持的参数（容错）


def _key_pool(pool_name: str, single_name: str) -> tuple[str, ...]:
    """Load a deduplicated secret pool while keeping the legacy single-key variable valid."""
    values = [os.getenv(single_name, "").strip()]
    values.extend(item.strip() for item in os.getenv(pool_name, "").replace("\n", ",").split(","))
    return tuple(dict.fromkeys(item for item in values if item))


_PRIMARY_KEYS = _key_pool("AI_PRIMARY_API_KEYS", "AI_PRIMARY_API_KEY")
_PRIMARY_KEY = _PRIMARY_KEYS[0] if _PRIMARY_KEYS else ""
_PRIMARY_BASE = os.getenv("AI_PRIMARY_BASE_URL", "https://api.openai.com/v1").rstrip("/")
_PRIMARY_MODEL = os.getenv("AI_PRIMARY_MODEL", "gpt-4.1-mini").strip()
_PRO_MODEL = os.getenv("AI_PRIMARY_MODEL_PRO", "").strip() or _PRIMARY_MODEL
_REASONING_EFFORT = os.getenv("AI_REASONING_EFFORT", "").strip().lower()
_SECONDARY_KEY = os.getenv("AI_SECONDARY_API_KEY", "").strip()
_SECONDARY_BASE = os.getenv("AI_SECONDARY_BASE_URL", "").rstrip("/")
_SECONDARY_MODEL = os.getenv("AI_SECONDARY_MODEL", "").strip()
_TERTIARY_KEY = os.getenv("AI_TERTIARY_API_KEY", "").strip()
_TERTIARY_BASE = os.getenv("AI_TERTIARY_BASE_URL", "").rstrip("/")
_TERTIARY_MODEL = os.getenv("AI_TERTIARY_MODEL", "").strip()
_FALLBACK_KEY = os.getenv("AI_FALLBACK_API_KEY", "").strip()
_FALLBACK_BASE = os.getenv("AI_FALLBACK_BASE_URL", "").rstrip("/")
_FALLBACK_MODEL = os.getenv("AI_FALLBACK_MODEL", "").strip()

_SECONDARY_READY = bool(_SECONDARY_KEY and _SECONDARY_BASE and _SECONDARY_MODEL)
_TERTIARY_READY = bool(_TERTIARY_KEY and _TERTIARY_BASE and _TERTIARY_MODEL)
_FALLBACK_READY = bool(_FALLBACK_KEY and _FALLBACK_BASE and _FALLBACK_MODEL)
_PRIMARY_FALLBACK = (
    "secondary"
    if _SECONDARY_READY
    else "tertiary"
    if _TERTIARY_READY
    else "fallback"
    if _FALLBACK_READY
    else None
)
_SECONDARY_FALLBACK = "tertiary" if _TERTIARY_READY else "fallback" if _FALLBACK_READY else None
_TERTIARY_FALLBACK = "fallback" if _FALLBACK_READY else None

# Business code selects a capability profile; environment variables select providers.
_PROFILES = {
    "default": {
        "api_key": _PRIMARY_KEY,
        "api_keys": _PRIMARY_KEYS,
        "api_base": _PRIMARY_BASE,
        "model": _PRIMARY_MODEL,
        "fallback": _PRIMARY_FALLBACK,
    },
    "secondary": {
        "api_key": _SECONDARY_KEY,
        "api_base": _SECONDARY_BASE,
        "model": _SECONDARY_MODEL,
        "fallback": _SECONDARY_FALLBACK,
    },
    "tertiary": {
        "api_key": _TERTIARY_KEY,
        "api_base": _TERTIARY_BASE,
        "model": _TERTIARY_MODEL,
        "fallback": _TERTIARY_FALLBACK,
    },
    "fallback": {
        "api_key": _FALLBACK_KEY,
        "api_base": _FALLBACK_BASE,
        "model": _FALLBACK_MODEL,
        "fallback": None,
    },
    "pro": {
        "api_key": os.getenv("AI_PRO_API_KEY") or _PRIMARY_KEY,
        "api_keys": ((os.getenv("AI_PRO_API_KEY") or "").strip(),)
        if os.getenv("AI_PRO_API_KEY", "").strip()
        else _PRIMARY_KEYS,
        "api_base": (os.getenv("AI_PRO_BASE_URL") or _PRIMARY_BASE).rstrip("/"),
        "model": _PRO_MODEL,
        "fallback": _PRIMARY_FALLBACK,
    },
    "omni": {
        "api_key": os.getenv("AI_OMNI_API_KEY") or _PRIMARY_KEY,
        "api_keys": ((os.getenv("AI_OMNI_API_KEY") or "").strip(),)
        if os.getenv("AI_OMNI_API_KEY", "").strip()
        else _PRIMARY_KEYS,
        "api_base": (os.getenv("AI_OMNI_BASE_URL") or _PRIMARY_BASE).rstrip("/"),
        "model": os.getenv("AI_MODEL_OMNI", "").strip() or _PRIMARY_MODEL,
        # User-facing vision follows the same ordered recovery chain as normal chat.
        "fallback": _PRIMARY_FALLBACK,
    },
    "image_initial": {
        # Safety classification stays on a dedicated low-cost model even when
        # user-facing vision is routed to an expensive multimodal model.
        "api_key": os.getenv("AI_IMAGE_INITIAL_API_KEY", "").strip() or _PRIMARY_KEY,
        "api_base": (os.getenv("AI_IMAGE_INITIAL_BASE_URL") or _PRIMARY_BASE).rstrip("/"),
        "model": os.getenv("AI_IMAGE_INITIAL_MODEL", "").strip() or _PRIMARY_MODEL,
        "fallback": None,
    },
    "image_review": {
        # An enabled media feature may reuse the primary transport credentials;
        # the independent review model itself remains explicit and distinct.
        "api_key": os.getenv("AI_IMAGE_REVIEW_API_KEY", "").strip() or _PRIMARY_KEY,
        "api_base": (os.getenv("AI_IMAGE_REVIEW_BASE_URL") or _PRIMARY_BASE).rstrip("/"),
        "model": os.getenv("AI_IMAGE_REVIEW_MODEL", "").strip(),
        "fallback": None,
    },
    "agent": {
        "api_key": os.getenv("AI_AGENT_API_KEY") or _PRIMARY_KEY,
        "api_keys": ((os.getenv("AI_AGENT_API_KEY") or "").strip(),)
        if os.getenv("AI_AGENT_API_KEY", "").strip()
        else _PRIMARY_KEYS,
        "api_base": (os.getenv("AI_AGENT_BASE_URL") or _PRIMARY_BASE).rstrip("/"),
        "model": os.getenv("AI_AGENT_MODEL", "").strip() or _PRO_MODEL,
        # Tool chat may fail over to the inexpensive primary provider. The
        # conversation (including completed tool results) is preserved, so a
        # state-changing tool is never executed twice during provider failover.
        "fallback": _PRIMARY_FALLBACK,
    },
    "memory": {
        # Same transport as default; the distinct name exists so post-reply
        # memory extraction shows up as its own line in usage/cost reports.
        "api_key": _PRIMARY_KEY,
        "api_keys": _PRIMARY_KEYS,
        "api_base": _PRIMARY_BASE,
        "model": _PRIMARY_MODEL,
        "fallback": _PRIMARY_FALLBACK,
    },
}


def _profile_chain(profile: str) -> list[str]:
    """Resolve the configured provider chain once, rejecting cycles and missing entries."""
    start = profile if profile in _PROFILES else "default"
    chain: list[str] = []
    seen: set[str] = set()
    current: str | None = start
    while current and current not in seen and len(chain) < 8:
        cfg = _PROFILES.get(current)
        if cfg is None:
            break
        seen.add(current)
        chain.append(current)
        next_profile = cfg.get("fallback")
        current = str(next_profile) if next_profile else None
    return chain


def _configured_profile_chain(profile: str) -> list[str]:
    """Return only providers with a complete key, endpoint, and model configuration."""
    return [
        name
        for name in _profile_chain(profile)
        if all(_PROFILES[name].get(key) for key in ("api_key", "api_base", "model"))
    ]


# An optional circuit breaker avoids repeatedly waiting on an unhealthy primary provider.
_FALLBACK_BREAKER_WINDOW = 300
_FALLBACK_BREAKER_THRESHOLD = int(os.getenv("AI_PRIMARY_BREAKER_THRESHOLD", "0"))
_fallback_failures: dict[str, deque] = defaultdict(lambda: deque(maxlen=20))
_key_pool_cursor: dict[str, int] = defaultdict(int)


def _ordered_api_keys(profile: str, cfg: dict) -> tuple[str, ...]:
    """Round-robin pool order for one logical request without exposing secret values."""
    keys = tuple(item for item in cfg.get("api_keys", ()) if item)
    if not keys:
        key = str(cfg.get("api_key") or "")
        keys = (key,) if key else ()
    if len(keys) <= 1:
        return keys
    start = _key_pool_cursor[profile] % len(keys)
    _key_pool_cursor[profile] = (start + 1) % len(keys)
    return keys[start:] + keys[:start]


def _is_primary_circuit_open(profile: str) -> bool:
    """主模型是否处于熔断中; 是 → caller 应直接走 fallback 不再试主"""
    if _FALLBACK_BREAKER_THRESHOLD <= 0:
        return False
    dq = _fallback_failures[profile]
    cutoff = time.time() - _FALLBACK_BREAKER_WINDOW
    while dq and dq[0] < cutoff:
        dq.popleft()
    return len(dq) >= _FALLBACK_BREAKER_THRESHOLD


def _record_primary_failure(profile: str) -> None:
    _fallback_failures[profile].append(time.time())


# 想换 provider 改这里前缀：openai/ -> deepseek/, anthropic/, gemini/ 等
_PROVIDER_PREFIX = os.getenv("AI_PROVIDER_PREFIX", "openai")

# Keep primary failures bounded so a configured fallback can take over promptly.
_TIMEOUT = float(os.getenv("AI_TIMEOUT_SECONDS", "30"))
_MEDIA_TIMEOUT = float(os.getenv("AI_MEDIA_TIMEOUT_SECONDS", "180"))
_MAX_RETRIES = 1


@dataclass(frozen=True)
class _ProviderAttempt:
    """Privacy-safe facts about one concrete provider request."""

    profile: str
    model: str
    status: str
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True)
class _ProviderReply:
    """Text plus the provider stop signal needed to avoid sending cut-off replies."""

    content: str
    profile: str
    finish_reason: str
    length_limited: bool


@dataclass
class _RequestTrace:
    """Logical request telemetry; prompts and replies are intentionally absent."""

    requested_profile: str
    group_id: int
    route_mode: str
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started_at: float = field(default_factory=time.monotonic)
    attempts: list[_ProviderAttempt] = field(default_factory=list)
    final_profile: str = ""
    final_model: str = ""

    def record(
        self,
        *,
        profile: str,
        model: str,
        status: str,
        started_at: float,
        usage: tuple[int, int, int] = (0, 0, 0),
    ) -> None:
        prompt, completion, total = usage
        self.attempts.append(
            _ProviderAttempt(
                profile=profile,
                model=model,
                status=status,
                latency_ms=max(0, int((time.monotonic() - started_at) * 1000)),
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=total,
            )
        )
        if status == "success":
            self.final_profile = profile
            self.final_model = model

    def persist(self, status: str, *, error_type: str = "") -> None:
        # Import lazily to keep the provider layer usable in isolated unit tests.
        from . import db

        profiles: list[str] = []
        for attempt in self.attempts:
            if not profiles or profiles[-1] != attempt.profile:
                profiles.append(attempt.profile)
        fallback_count = max(0, len(profiles) - 1)
        if profiles and profiles[0] != self.requested_profile:
            fallback_count += 1
        if not error_type and status != "success" and self.attempts:
            error_type = self.attempts[-1].status
        db.fire_and_forget(
            db.log_ai_request(
                request_id=self.request_id,
                group_id=self.group_id,
                route_mode=self.route_mode,
                requested_profile=self.requested_profile,
                final_profile=self.final_profile,
                final_model=self.final_model,
                status=status,
                latency_ms=max(0, int((time.monotonic() - self.started_at) * 1000)),
                attempt_count=len(self.attempts),
                fallback_count=fallback_count,
                prompt_tokens=sum(item.prompt_tokens for item in self.attempts),
                completion_tokens=sum(item.completion_tokens for item in self.attempts),
                total_tokens=sum(item.total_tokens for item in self.attempts),
                error_type=error_type,
            ),
            name="ai_request_telemetry",
        )

# ── 共享 httpx 客户端（vision / video_parse 等 AI API 调用复用连接池） ──
_shared_client: httpx.AsyncClient | None = None


def get_shared_client() -> httpx.AsyncClient:
    """返回共享 httpx.AsyncClient，复用 TCP/TLS 连接。"""
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _shared_client


async def close_shared_client() -> None:
    """driver shutdown 时调用，释放连接池。"""
    global _shared_client
    if _shared_client is not None:
        await _shared_client.aclose()
        _shared_client = None


def _is_deepseek_v4(model_name: str, api_base: str) -> bool:
    """Recognize the explicit V4 model family and the official V4-compatible endpoint."""
    return model_name.startswith("deepseek-v4-") or "api.deepseek.com" in api_base.lower()


def _is_dots(model_name: str, api_base: str) -> bool:
    """Recognize the Dots OpenAI-compatible endpoint and model family."""
    return model_name.startswith("dots3-") or "askdiandian.com" in api_base.lower()


def _supports_capability(cfg: dict, capability: str | None) -> bool:
    """Only route native media to providers whose request contract is known."""
    if capability in {"video", "audio"}:
        return _is_dots(str(cfg.get("model") or ""), str(cfg.get("api_base") or ""))
    return True


def _capability_chain(profile: str, capability: str | None) -> list[str]:
    """Filter the normal recovery chain without changing its configured order."""
    return [
        name
        for name in _configured_profile_chain(profile)
        if _supports_capability(_PROFILES[name], capability)
    ]


def _provider_request_kwargs(
    *,
    cfg: dict,
    thinking: str,
    reasoning_effort: str | None,
    temperature: float | None,
) -> dict:
    """Build provider-specific request options again for every primary or fallback call."""
    kwargs: dict = {}
    effective_effort = reasoning_effort
    if thinking == "enabled" and not effective_effort:
        effective_effort = _REASONING_EFFORT or None
    if temperature is not None:
        kwargs["temperature"] = temperature

    if _is_dots(cfg["model"], cfg["api_base"]):
        # Dots documents an `api-key` header and its own thinking switch. Do not
        # forward the generic reasoning_effort field because it is not part of
        # the Dots Chat Completions contract.
        kwargs["extra_headers"] = {"api-key": cfg["api_key"]}
        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": thinking == "enabled"}}
        return kwargs

    if _is_deepseek_v4(cfg["model"], cfg["api_base"]):
        body: dict = {"thinking": {"type": thinking}}
        if thinking == "enabled" and effective_effort:
            body["reasoning_effort"] = effective_effort
        # LiteLLM 1.91.1 merges extra_body into the upstream JSON for both the
        # openai/ and deepseek/ prefixes. This also avoids its deepseek mapper
        # dropping the V4 disabled mode or the concrete effort value.
        kwargs["extra_body"] = body
        return kwargs

    if effective_effort:
        kwargs["reasoning_effort"] = effective_effort
    return kwargs


async def _call_dots_multimodal(
    *,
    cfg: dict,
    api_key: str,
    messages: list[dict],
    temperature: float | None,
    max_tokens: int | None,
    thinking: str,
) -> dict:
    """Call Dots directly so its native image/video/audio blocks pass through unchanged."""
    payload: dict = {
        "model": cfg["model"],
        "messages": messages,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": thinking == "enabled"},
    }
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    endpoint = f"{str(cfg['api_base']).rstrip('/')}/chat/completions"
    response = await get_shared_client().post(
        endpoint,
        json=payload,
        headers={
            "api-key": api_key,
            "Content-Type": "application/json",
        },
        timeout=httpx.Timeout(connect=10.0, read=_MEDIA_TIMEOUT, write=30.0, pool=10.0),
    )
    response.raise_for_status()
    return response.json()


# 上游"软审核"信号：200 OK 但 content 直接是拒绝文案。当 content 命中任意片段时视为无返回。
_REJECT_PATTERNS = (
    "The request was rejected because it was considered high risk",
    "rejected because it was considered high risk",
    "considered high risk",
    "content was filtered",
    "I cannot assist with",
    "I can't assist with",
    "抱歉，我无法",
    "抱歉，我不能",
    "无法回答这个问题",
    "出于安全考虑",
    "存在合规风险",
)


def _is_rejected(content: str) -> bool:
    if not content:
        return False
    low = content.strip()
    return any(p in low for p in _REJECT_PATTERNS)


_LENGTH_FINISH_REASONS = frozenset({"length", "max_tokens", "max_output_tokens"})
_CONTINUATION_PROMPT = (
    "从上一条回答中断的位置直接继续，只补全没有写完的内容。"
    "不要重写开头，不要解释为什么继续。"
)
_COMPLETE_SENTENCE_RE = re.compile(r"[。！？!?](?:[\"'”’）】])?")


def _is_length_limited(
    *,
    finish_reason: str,
    completion_tokens: int,
    max_tokens: int | None,
) -> bool:
    """Prefer the provider stop signal, with token usage as a compatibility fallback."""
    if finish_reason in _LENGTH_FINISH_REASONS:
        return True
    return bool(max_tokens and completion_tokens >= max_tokens)


def _merge_continuation(partial: str, continuation: str) -> str:
    """Join a bounded continuation while removing a repeated boundary fragment."""
    left = partial.rstrip()
    right = continuation.lstrip()
    max_overlap = min(len(left), len(right), 240)
    for size in range(max_overlap, 7, -1):
        if left[-size:] == right[:size]:
            right = right[size:]
            break
    return left + right


def _trim_incomplete_tail(text: str) -> str | None:
    """Keep only complete sentences when the bounded continuation still cannot finish."""
    stripped = text.rstrip()
    if not stripped:
        return None
    matches = list(_COMPLETE_SENTENCE_RE.finditer(stripped))
    if not matches:
        return None
    return stripped[: matches[-1].end()].rstrip() or None


# 软审核熔断：某群短时间连续被上游拒绝时，主动插话（at_me=False）暂停一段
# 防止 bot 反复试错把 token 烧掉，也避免上游把这个 key 标为高风险源
_REJECT_WINDOW_SEC = 300  # 5 分钟滑窗
_REJECT_THRESHOLD = 3  # 窗口内 >=3 次 → 熔断
_reject_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=20))


def _record_soft_reject(group_id: int) -> None:
    if not group_id or group_id <= 0:
        return
    _reject_history[group_id].append(time.time())


def should_skip_volunteer(group_id: int) -> bool:
    """供 caller 在 at_me=False 时探测：本群是否处于软审核熔断中。"""
    if not group_id or group_id <= 0:
        return False
    dq = _reject_history[group_id]
    cutoff = time.time() - _REJECT_WINDOW_SEC
    while dq and dq[0] < cutoff:
        dq.popleft()
    return len(dq) >= _REJECT_THRESHOLD


def breaker_status() -> dict[int, int]:
    """admin /status 用：返回当前熔断中的群 → 窗内拒次数。
    顺手把过期条目清掉（懒清理）。"""
    cutoff = time.time() - _REJECT_WINDOW_SEC
    out: dict[int, int] = {}
    for gid, dq in _reject_history.items():
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= _REJECT_THRESHOLD:
            out[gid] = len(dq)
    return out


async def _call_one_key(
    profile: str,
    api_key: str,
    messages: list[dict],
    temperature: float | None,
    max_tokens: int | None,
    group_id: int,
    thinking: str,
    reasoning_effort: str | None,
    capability: str | None,
    trace: _RequestTrace,
    provider_retries: int | None,
    provider_deadline: float | None = None,
) -> tuple[_ProviderReply | None, bool]:
    """Call one concrete key and report whether another key should be attempted."""
    cfg = dict(_PROFILES.get(profile) or _PROFILES["default"])
    cfg["api_key"] = api_key

    # litellm 通过 "openai/<model>" 走 OpenAI 兼容协议(GPT / MiMo / DeepSeek 都兼容)
    model = f"{_PROVIDER_PREFIX}/{cfg['model']}"
    provider_kwargs = _provider_request_kwargs(
        cfg=cfg,
        thinking=thinking,
        reasoning_effort=reasoning_effort,
        temperature=temperature,
    )
    logger.info(
        f"AI request profile={profile} model={cfg['model']} thinking={thinking} "
        f"temp={temperature} max_tokens={max_tokens}"
    )
    attempt_started = time.monotonic()
    usage = (0, 0, 0)

    try:
        request_kwargs = {
            "model": model,
            "messages": messages,
            "api_base": cfg["api_base"],
            "api_key": cfg["api_key"],
            "timeout": _TIMEOUT,
            "num_retries": _MAX_RETRIES if provider_retries is None else provider_retries,
            **provider_kwargs,
        }
        if max_tokens is not None:
            request_kwargs["max_tokens"] = max_tokens
        # All retries/keys for this provider share one deadline; keep native media transport intact.
        async with asyncio.timeout_at(provider_deadline):
            if capability in {"image", "video", "audio"} and _is_dots(cfg["model"], cfg["api_base"]):
                data = await _call_dots_multimodal(
                    cfg=cfg,
                    api_key=api_key,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    thinking=thinking,
                )
                choice = (data.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                content = message.get("content") or ""
                usage = _log_usage_dict_safe(data, group_id, profile, cfg["model"])
                reasoning_present = bool(message.get("reasoning_content"))
                finish_reason = str(choice.get("finish_reason") or "").strip().lower()
            else:
                resp = await acompletion(
                    **request_kwargs,
                )
                choice = resp.choices[0]
                content = choice.message.content
                usage = _log_usage_safe(resp, group_id, profile, cfg["model"])
                reasoning_present = bool(
                    getattr(choice.message, "reasoning_content", None)
                    or (getattr(choice.message, "provider_specific_fields", None) or {}).get(
                        "reasoning_content"
                    )
                )
                finish_reason = str(getattr(choice, "finish_reason", "") or "").strip().lower()
        if isinstance(content, list):
            content = "".join(str(item.get("text") or "") for item in content if isinstance(item, dict))
        # 不管 content 空不空都记 usage —— 空回复也烧了 token; profile 区分主/fallback 便于查账
        if content and _is_rejected(content):
            trace.record(
                profile=profile,
                model=cfg["model"],
                status="rejected",
                started_at=attempt_started,
                usage=usage,
            )
            logger.warning(f"AI({profile}/{cfg['model']}) 软审核拒绝 content_chars={len(content)}")
            _record_soft_reject(group_id)
            return None, False
        if content:
            length_limited = _is_length_limited(
                finish_reason=finish_reason,
                completion_tokens=usage[1],
                max_tokens=max_tokens,
            )
            trace.record(
                profile=profile,
                model=cfg["model"],
                status="success",
                started_at=attempt_started,
                usage=usage,
            )
            logger.info(
                f"AI response profile={profile} capability={capability or 'text'} "
                f"reasoning_present={reasoning_present} "
                f"finish_reason={finish_reason or 'unknown'} length_limited={length_limited} "
                f"content_chars={len(content)}"
            )
            if profile == "omni":
                omni_circuit.reset()
            return (
                _ProviderReply(
                    content=content.strip(),
                    profile=profile,
                    finish_reason=finish_reason,
                    length_limited=length_limited,
                ),
                False,
            )
        logger.warning(f"AI({profile}/{cfg['model']}) content 为空(可能 reasoning 吃满 max_tokens)")
        trace.record(
            profile=profile,
            model=cfg["model"],
            status="empty",
            started_at=attempt_started,
            usage=usage,
        )
        return None, False
    except BadRequestError as e:
        trace.record(
            profile=profile,
            model=cfg["model"],
            status="bad_request",
            started_at=attempt_started,
        )
        logger.warning(f"AI({profile}/{cfg['model']}) 请求不兼容，不轮换 key: {e}")
        return None, False
    except AuthenticationError as e:
        trace.record(
            profile=profile,
            model=cfg["model"],
            status="auth_error",
            started_at=attempt_started,
        )
        logger.warning(f"AI({profile}/{cfg['model']}) key 认证失败: {e}")
        if profile == "omni":
            omni_circuit.record_fail()
        return None, True
    except (RateLimitError, APIError, Timeout) as e:
        trace.record(
            profile=profile,
            model=cfg["model"],
            status="timeout" if isinstance(e, Timeout) else "provider_error",
            started_at=attempt_started,
        )
        logger.warning(f"AI({profile}/{cfg['model']}) 网络/超时/限速重试用尽: {e}")
        return None, True
    except httpx.HTTPStatusError as e:
        retry_key = e.response.status_code in {401, 403, 408, 429} or e.response.status_code >= 500
        logger.warning(f"AI({profile}/{cfg['model']}) HTTP {e.response.status_code} key_retry={retry_key}")
        trace.record(
            profile=profile,
            model=cfg["model"],
            status=f"http_{e.response.status_code}",
            started_at=attempt_started,
        )
        if profile == "omni" and e.response.status_code in {401, 403}:
            omni_circuit.record_fail()
        return None, retry_key
    except httpx.HTTPError as e:
        trace.record(
            profile=profile,
            model=cfg["model"],
            status="timeout" if isinstance(e, httpx.TimeoutException) else "network_error",
            started_at=attempt_started,
        )
        logger.warning(f"AI({profile}/{cfg['model']}) 媒体网络异常: {type(e).__name__}")
        return None, True
    except TimeoutError:
        trace.record(
            profile=profile,
            model=cfg["model"],
            status="timeout",
            started_at=attempt_started,
        )
        logger.warning(f"AI({profile}/{cfg['model']}) provider budget exhausted; reserving time for fallback")
        return None, False
    except asyncio.CancelledError:
        trace.record(
            profile=profile,
            model=cfg["model"],
            status="cancelled",
            started_at=attempt_started,
        )
        raise
    except Exception as e:
        trace.record(
            profile=profile,
            model=cfg["model"],
            status="unexpected_error",
            started_at=attempt_started,
        )
        logger.warning(f"AI({profile}/{cfg['model']}) 未预期异常: {e}")
        return None, False


async def _call_one(
    profile: str,
    messages: list[dict],
    temperature: float | None,
    max_tokens: int | None,
    group_id: int,
    thinking: str,
    reasoning_effort: str | None,
    capability: str | None,
    trace: _RequestTrace,
    provider_retries: int | None,
    max_keys_per_provider: int | None,
    provider_deadline: float | None = None,
) -> _ProviderReply | None:
    """Call one provider, rotating its configured key pool only for retryable failures."""
    cfg = _PROFILES.get(profile) or _PROFILES["default"]
    keys = _ordered_api_keys(profile, cfg)
    if max_keys_per_provider is not None:
        keys = keys[: max(1, max_keys_per_provider)]
    if not keys:
        logger.error(f"AI key({profile}) 未配置")
        return None
    for index, api_key in enumerate(keys):
        if provider_deadline is not None and time.monotonic() >= provider_deadline:
            break
        result, retry_key = await _call_one_key(
            profile,
            api_key,
            messages,
            temperature,
            max_tokens,
            group_id,
            thinking,
            reasoning_effort,
            capability,
            trace,
            provider_retries,
            provider_deadline,
        )
        if result is not None or not retry_key:
            return result
        if index + 1 < len(keys):
            logger.info(f"AI({profile}) key_pool rotate {index + 1}/{len(keys)} after retryable failure")
    return None


def _provider_deadline(request_deadline: float | None, providers_remaining: int) -> float | None:
    """Reserve recovery time without extending the logical request's absolute deadline."""
    if request_deadline is None:
        return None
    now = time.monotonic()
    remaining = max(0.0, request_deadline - now)
    # A slightly larger first share gives two providers about 10s + 8s in an 18s request.
    share = 1.25 / (max(1, providers_remaining) + 0.25)
    return min(request_deadline, now + remaining * share)


async def _chat_completion_impl(
    messages: list[dict],
    *,
    temperature: float | None,
    max_tokens: int | None,
    profile: str,
    group_id: int,
    thinking: str,
    reasoning_effort: str | None,
    capability: str | None,
    max_provider_fallbacks: int | None,
    provider_retries: int | None,
    max_keys_per_provider: int | None,
    trace: _RequestTrace,
    request_deadline: float | None = None,
    allowed_profiles: set[str] | None = None,
) -> _ProviderReply | None:
    if profile == "omni" and omni_circuit.is_open():
        # 媒体消息体只有 omni 能读，链上的文字 fallback 收到也是白烧；直接让降级路径接管。
        logger.info(f"omni 熔断开启中，跳过原生多模态请求（剩余 {omni_circuit.remaining_sec():.0f}s）")
        return None
    chain = _capability_chain(profile, capability)
    if allowed_profiles:
        chain = [name for name in chain if name in allowed_profiles]
    if not chain:
        logger.error(f"AI key({profile}) 未配置")
        return None
    if max_provider_fallbacks is not None:
        chain = chain[: max(1, max_provider_fallbacks + 1)]
    # Freeze the initial allowance after capability/circuit checks; continuations cannot extend it.
    if allowed_profiles is not None:
        allowed_profiles.update(chain)

    # 熔断只跳过业务 profile 的首个 provider；后续层仍按既定顺序尝试。
    if len(chain) > 1 and _is_primary_circuit_open(profile):
        logger.info(f"AI({profile}) 主模型熔断中, 直接走 fallback={chain[1]}")
        chain = chain[1:]

    for index, active_profile in enumerate(chain):
        if request_deadline is not None and time.monotonic() >= request_deadline:
            raise TimeoutError
        result = await _call_one(
            active_profile,
            messages,
            temperature,
            max_tokens,
            group_id,
            thinking,
            reasoning_effort,
            capability,
            trace,
            provider_retries,
            max_keys_per_provider,
            _provider_deadline(request_deadline, len(chain) - index),
        )
        if result is not None:
            return result
        if index == 0:
            _record_primary_failure(profile)
        if index + 1 < len(chain):
            logger.info(f"AI({active_profile}) 返回 None, fallback → {chain[index + 1]}")
    return None


async def chat_completion(
    messages: list[dict],
    temperature: float | None = 0.95,
    max_tokens: int | None = None,
    profile: str = "default",
    group_id: int = 0,
    thinking: str = "disabled",
    reasoning_effort: str | None = None,
    capability: str | None = None,
    route_mode: str = "other",
    request_timeout_seconds: float | None = None,
    max_provider_fallbacks: int | None = None,
    provider_retries: int | None = None,
    max_keys_per_provider: int | None = None,
    continue_on_length: bool = False,
) -> str | None:
    """Call the provider chain and optionally complete one length-limited text reply."""
    trace = _RequestTrace(profile, int(group_id), route_mode)
    final_status = "failed"
    error_type = ""
    request_deadline = (
        time.monotonic() + request_timeout_seconds if request_timeout_seconds is not None else None
    )
    # A continuation shares both the original budget and provider allowance, rather than opening a new chain.
    allowed_profiles: set[str] = set()
    try:
        async def run() -> _ProviderReply | None:
            result = await _chat_completion_impl(
                messages,
                temperature=temperature,
                max_tokens=max_tokens,
                profile=profile,
                group_id=group_id,
                thinking=thinking,
                reasoning_effort=reasoning_effort,
                capability=capability,
                max_provider_fallbacks=max_provider_fallbacks,
                provider_retries=provider_retries,
                max_keys_per_provider=max_keys_per_provider,
                trace=trace,
                request_deadline=request_deadline,
                allowed_profiles=allowed_profiles,
            )
            if (
                result is None
                or not result.length_limited
                or not continue_on_length
                or capability is not None
            ):
                return result

            logger.warning(
                f"AI({result.profile}) reply hit length limit; requesting one bounded continuation"
            )
            continuation_messages = [
                *messages,
                {"role": "assistant", "content": result.content},
                {"role": "user", "content": _CONTINUATION_PROMPT},
            ]
            continuation = await _chat_completion_impl(
                continuation_messages,
                temperature=temperature,
                max_tokens=max_tokens,
                profile=result.profile,
                group_id=group_id,
                thinking=thinking,
                reasoning_effort=reasoning_effort,
                capability=capability,
                max_provider_fallbacks=max_provider_fallbacks,
                provider_retries=provider_retries,
                max_keys_per_provider=max_keys_per_provider,
                trace=trace,
                request_deadline=request_deadline,
                allowed_profiles=allowed_profiles,
            )
            if continuation is None:
                completed = _trim_incomplete_tail(result.content)
                logger.warning(
                    "AI continuation failed; dropping incomplete tail "
                    f"kept_chars={len(completed or '')}"
                )
                if not completed:
                    return None
                return _ProviderReply(
                    content=completed,
                    profile=result.profile,
                    finish_reason=result.finish_reason,
                    length_limited=False,
                )

            merged = _merge_continuation(result.content, continuation.content)
            if continuation.length_limited:
                completed = _trim_incomplete_tail(merged)
                logger.warning(
                    "AI continuation also hit length limit; dropping incomplete tail "
                    f"merged_chars={len(merged)} kept_chars={len(completed or '')}"
                )
                if not completed:
                    return None
                merged = completed
            logger.info(
                f"AI length continuation merged first_chars={len(result.content)} "
                f"continued_chars={len(continuation.content)} merged_chars={len(merged)}"
            )
            return _ProviderReply(
                content=merged,
                profile=continuation.profile,
                finish_reason=continuation.finish_reason,
                length_limited=False,
            )

        call = run()
        if request_deadline is not None:
            async with asyncio.timeout_at(request_deadline):
                result = await call
        else:
            result = await call
        final_status = "success" if result is not None else "failed"
        return result.content if result is not None else None
    except TimeoutError:
        final_status = "timeout"
        error_type = "total_deadline"
        # Total-budget cancellation is a timeout, while caller cancellation remains a separate outcome.
        if trace.attempts and trace.attempts[-1].status == "cancelled":
            trace.attempts[-1] = replace(trace.attempts[-1], status="timeout")
        logger.warning(
            f"AI({profile}) logical request exceeded total deadline={request_timeout_seconds}s"
        )
        return None
    except asyncio.CancelledError:
        final_status = "cancelled"
        error_type = "caller_cancelled"
        raise
    finally:
        trace.persist(final_status, error_type=error_type)


# Dots 私有工具调用标记：部分响应没走 tool_calls 通道，把调用原文写进 content。
# 这里把它解析回可执行的调用，而不是让正文把 <dots_function_call> 泄漏进群。
_DOTS_BLOCK_RE = re.compile(r"<dots_function_call>([\s\S]*?)</dots_function_call>", re.IGNORECASE)
_DOTS_INVOKE_RE = re.compile(r"<invoke\s+name=[\"']([^\"']+)[\"']\s*>([\s\S]*?)</invoke>", re.IGNORECASE)
_DOTS_PARAM_RE = re.compile(r"<parameter\s+name=[\"']([^\"']+)[\"']\s*>([\s\S]*?)</parameter>", re.IGNORECASE)


class _ParsedDotsCall:
    __slots__ = ("id", "name", "arguments")

    def __init__(self, index: int, name: str, arguments: str) -> None:
        self.id = f"dots-{index}"
        self.name = name
        self.arguments = arguments

    class _Fn:
        __slots__ = ("name", "arguments")

        def __init__(self, name: str, arguments: str) -> None:
            self.name = name
            self.arguments = arguments

    @property
    def function(self) -> "_ParsedDotsCall._Fn":
        return self._Fn(self.name, self.arguments)


def _parse_dots_tool_markup(content: str) -> list[_ParsedDotsCall]:
    """Extract tool invocations from raw dots markup; empty when none parse cleanly."""
    calls: list[_ParsedDotsCall] = []
    for block in _DOTS_BLOCK_RE.finditer(content or ""):
        for invoke in _DOTS_INVOKE_RE.finditer(block.group(1)):
            name = invoke.group(1).strip()
            body = invoke.group(2).strip()
            params = _DOTS_PARAM_RE.findall(body)
            if params:
                args = {key.strip(): (value or "").strip() for key, value in params}
            else:
                try:
                    args = json.loads(body)
                except Exception:
                    args = {}
            calls.append(_ParsedDotsCall(len(calls), name, json.dumps(args, ensure_ascii=False)))
    return calls


async def _chat_with_tools_impl(
    messages: list[dict],
    tools: list[dict],
    tool_handlers: dict,
    *,
    profile: str,
    group_id: int,
    max_iterations: int,
    temperature: float | None,
    max_tokens: int | None,
    thinking: str,
    reasoning_effort: str | None,
    require_initial_tool_call: bool,
    max_provider_fallbacks: int | None,
    provider_retries: int | None,
    max_keys_per_provider: int | None,
    request_timeout_seconds: float | None,
    trace: _RequestTrace,
) -> tuple[str | None, list[dict]]:
    """
    Agent tool calling 多轮对话(给群管理用)。
    - GPT 决定要不要调工具; 调了 → 我们执行 → 把结果塞回下一轮 → GPT 给最终人话回复
    - tool_handlers: {tool_name: async fn(args:dict) → str (人话, 进下一轮 messages)}
    - max_iterations 防 GPT 死循环重复调工具
    - 返回: (最终用户回复文本, 执行过的 tool_calls 摘要列表)
    """
    import json as _json

    executed: list[dict] = []
    executed_tool_ids: set[str] = set()
    executed_tool_signatures: set[str] = set()
    chain = _configured_profile_chain(profile)
    if not chain:
        logger.error(f"AI key({profile}) 未配置")
        return None, []
    if max_provider_fallbacks is not None:
        chain = chain[: max(1, max_provider_fallbacks + 1)]
    active_index = 0
    active_profile = chain[active_index]
    cfg = _PROFILES[active_profile]

    for iteration in range(max_iterations):
        while True:
            request_complete = False
            keys = _ordered_api_keys(active_profile, cfg)
            if max_keys_per_provider is not None:
                keys = keys[: max(1, max_keys_per_provider)]
            for key_index, api_key in enumerate(keys):
                active_cfg = dict(cfg)
                active_cfg["api_key"] = api_key
                model = f"{_PROVIDER_PREFIX}/{active_cfg['model']}"
                provider_kwargs = _provider_request_kwargs(
                    cfg=active_cfg,
                    thinking=thinking,
                    reasoning_effort=reasoning_effort,
                    temperature=temperature,
                )
                logger.info(
                    f"AI agent request profile={active_profile} model={active_cfg['model']} "
                    f"thinking={thinking} temp={temperature} max_tokens={max_tokens} "
                    f"iter={iteration} key_slot={key_index + 1}/{len(keys)}"
                )
                attempt_started = time.monotonic()
                try:
                    request_kwargs = {
                        "model": model,
                        "messages": messages,
                        "tools": tools,
                        # Explicit action requests must execute exactly one handler:
                        # require it on the first turn, then force a final answer so
                        # Dots cannot fan one request out into repeated searches/actions.
                        "tool_choice": (
                            "required"
                            if require_initial_tool_call and not executed
                            else "none"
                            if require_initial_tool_call
                            else "auto"
                        ),
                        "api_base": active_cfg["api_base"],
                        "api_key": api_key,
                        "timeout": _TIMEOUT,
                        "num_retries": _MAX_RETRIES if provider_retries is None else provider_retries,
                        **provider_kwargs,
                    }
                    if max_tokens is not None:
                        request_kwargs["max_tokens"] = max_tokens
                    call = acompletion(**request_kwargs)
                    if request_timeout_seconds is not None:
                        async with asyncio.timeout(request_timeout_seconds):
                            resp = await call
                    else:
                        resp = await call
                    usage = _log_usage_safe(resp, group_id, active_profile, active_cfg["model"])
                    trace.record(
                        profile=active_profile,
                        model=active_cfg["model"],
                        status="success",
                        started_at=attempt_started,
                        usage=usage,
                    )
                    request_complete = True
                    break
                except BadRequestError as e:
                    trace.record(
                        profile=active_profile,
                        model=active_cfg["model"],
                        status="bad_request",
                        started_at=attempt_started,
                    )
                    logger.warning(f"agent chat({active_cfg['model']}) 请求不兼容 iter={iteration}: {e}")
                    break
                except AuthenticationError as e:
                    trace.record(
                        profile=active_profile,
                        model=active_cfg["model"],
                        status="auth_error",
                        started_at=attempt_started,
                    )
                    logger.warning(f"agent chat({active_cfg['model']}) key 认证失败 iter={iteration}: {e}")
                except (RateLimitError, APIError, Timeout) as e:
                    trace.record(
                        profile=active_profile,
                        model=active_cfg["model"],
                        status="timeout" if isinstance(e, Timeout) else "provider_error",
                        started_at=attempt_started,
                    )
                    logger.warning(f"agent chat({active_cfg['model']}) key 网络/限速 iter={iteration}: {e}")
                except TimeoutError:
                    trace.record(
                        profile=active_profile,
                        model=active_cfg["model"],
                        status="timeout",
                        started_at=attempt_started,
                    )
                    logger.warning(
                        f"agent chat({active_cfg['model']}) provider deadline exceeded "
                        f"iter={iteration} deadline={request_timeout_seconds}s"
                    )
                except asyncio.CancelledError:
                    trace.record(
                        profile=active_profile,
                        model=active_cfg["model"],
                        status="cancelled",
                        started_at=attempt_started,
                    )
                    raise
                except Exception as e:
                    trace.record(
                        profile=active_profile,
                        model=active_cfg["model"],
                        status="unexpected_error",
                        started_at=attempt_started,
                    )
                    logger.warning(f"agent chat({active_cfg['model']}) 未预期 iter={iteration}: {e}")
                    break
            if request_complete:
                break

            if active_index + 1 >= len(chain):
                return None, executed
            active_index += 1
            active_profile = chain[active_index]
            cfg = _PROFILES[active_profile]
            logger.info(f"agent chat provider 失败, 保留已完成工具结果并切换 fallback={active_profile}")

        msg = resp.choices[0].message
        tc = list(getattr(msg, "tool_calls", None) or [])

        # Dots 原生标记兜底：content 里带 <dots_function_call> 说明这条本意是工具调用，
        # 解析后按正常 tool_calls 执行，避免标记被当正文发进群。
        if not tc:
            parsed = _parse_dots_tool_markup(msg.content or "")
            if parsed:
                logger.warning(
                    f"agent chat 从 content 解析出 {len(parsed)} 个 dots 工具调用 "
                    f"({[c.name for c in parsed]})"
                )
                tc = parsed

        if not tc:
            # 没工具调用 → 最终回复
            content = msg.content or ""
            if content.strip():
                return content.strip(), executed
            if active_index + 1 < len(chain):
                active_index += 1
                active_profile = chain[active_index]
                cfg = _PROFILES[active_profile]
                logger.info(f"agent chat 返回空内容, 切换 fallback={active_profile}")
                continue
            return None, executed

        # 有 tool_calls: 把这条 assistant 消息(含 tool_calls)塞回 messages, 然后逐个执行
        assistant_message = {
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [
                {
                    "id": t.id,
                    "type": "function",
                    "function": {"name": t.function.name, "arguments": t.function.arguments},
                }
                for t in tc
            ],
        }
        reasoning_content = getattr(msg, "reasoning_content", None)
        if not reasoning_content:
            fields = getattr(msg, "provider_specific_fields", None) or {}
            reasoning_content = fields.get("reasoning_content")
        if reasoning_content:
            assistant_message["reasoning_content"] = reasoning_content
        messages.append(assistant_message)
        for tool_call in tc:
            name = tool_call.function.name
            try:
                args = _json.loads(tool_call.function.arguments or "{}")
            except Exception:
                args = {}
            signature = _json.dumps(
                {"name": name, "args": args},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if tool_call.id in executed_tool_ids or signature in executed_tool_signatures:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": "该工具调用已执行过，不能重复执行。",
                    }
                )
                continue
            executed_tool_ids.add(tool_call.id)
            executed_tool_signatures.add(signature)
            handler = tool_handlers.get(name)
            if handler is None:
                result = f"工具 {name} 不存在"
            else:
                try:
                    result = await handler(args)
                except Exception as e:
                    result = f"执行失败: {type(e).__name__}: {e}"
            executed.append({"name": name, "args": args, "result": result})
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": result,
                }
            )

    # 超出最大迭代仍未给最终文本回复
    logger.warning(f"agent chat 超过 {max_iterations} 轮仍未收敛, 放弃")
    return None, executed


async def chat_with_tools(
    messages: list[dict],
    tools: list[dict],
    tool_handlers: dict,
    profile: str = "agent",
    group_id: int = 0,
    max_iterations: int = 5,
    temperature: float | None = 0.7,
    max_tokens: int | None = None,
    thinking: str = "disabled",
    reasoning_effort: str | None = None,
    require_initial_tool_call: bool = False,
    route_mode: str = "tool",
    request_timeout_seconds: float | None = None,
    max_provider_fallbacks: int | None = None,
    provider_retries: int | None = None,
    max_keys_per_provider: int | None = None,
) -> tuple[str | None, list[dict]]:
    """Run bounded tool chat while preserving completed side effects during failover."""
    trace = _RequestTrace(profile, int(group_id), route_mode)
    final_status = "failed"
    error_type = ""
    try:
        result = await _chat_with_tools_impl(
            messages,
            tools,
            tool_handlers,
            profile=profile,
            group_id=group_id,
            max_iterations=max_iterations,
            temperature=temperature,
            max_tokens=max_tokens,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            require_initial_tool_call=require_initial_tool_call,
            max_provider_fallbacks=max_provider_fallbacks,
            provider_retries=provider_retries,
            max_keys_per_provider=max_keys_per_provider,
            request_timeout_seconds=request_timeout_seconds,
            trace=trace,
        )
        final_status = "success" if result[0] is not None else "failed"
        return result
    except asyncio.CancelledError:
        final_status = "cancelled"
        error_type = "caller_cancelled"
        raise
    finally:
        trace.persist(final_status, error_type=error_type)


def _log_usage_safe(resp, group_id: int, profile: str, model: str) -> tuple[int, int, int]:
    """从 litellm response 抽 usage 落库 —— 容错，任何异常都吞掉"""
    try:
        usage = getattr(resp, "usage", None)
        if usage is None:
            return (0, 0, 0)
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        total = int(getattr(usage, "total_tokens", 0) or prompt + completion)
        # 延迟 import 避免循环
        from . import db

        db.fire_and_forget(db.log_usage(group_id, profile, model, prompt, completion, total))
        return (prompt, completion, total)
    except Exception as e:
        logger.debug(f"usage 抽取失败（不影响主流程）: {e}")
        return (0, 0, 0)


def _log_usage_dict_safe(
    data: dict, group_id: int, profile: str, model: str
) -> tuple[int, int, int]:
    """Record usage from a direct OpenAI-compatible JSON response."""
    try:
        usage = data.get("usage") or {}
        prompt = int(usage.get("prompt_tokens", 0) or 0)
        completion = int(usage.get("completion_tokens", 0) or 0)
        total = int(usage.get("total_tokens", 0) or prompt + completion)
        from . import db

        db.fire_and_forget(db.log_usage(group_id, profile, model, prompt, completion, total))
        return (prompt, completion, total)
    except Exception as exc:
        logger.debug(f"direct usage 抽取失败（不影响主流程）: {exc}")
        return (0, 0, 0)
