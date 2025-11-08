"""
AI 维修工 —— 让 bot 自己看日志、改代码、安全重启。
入口:
- diagnose(hint): 只读 — 看 logs + 相关代码，输出诊断报告
- propose_fix(hint): 看 logs + 代码，输出修复 plan
- apply_fix(plan): 备份原文件 → 原子写入 → 写恢复清单 → 触发容器重启
- rollback(): 按最近一次批次清单精确还原
- patrol(): 巡逻一次, 返回异常 issue 列表

安全栏(代码层, GPT 改不动):
- FORBIDDEN_PATHS: .env / data/ / scripts/ / docker / Dockerfile 等永远不许改
- 所有改动必有 .bak 备份, 落 maintain_log 表
- 重启通过进程退出触发 Compose restart policy，不访问 Docker socket
- 可选 host watchdog 在重连超时后按同一清单回滚；Git commit/push 需单独启用

成本取决于所配置的 Anthropic-compatible model；默认不开启。
"""

import asyncio
import base64
import json
import os
import shutil
import time
from pathlib import Path, PurePosixPath
from typing import Optional

from nonebot.log import logger

from ..profile_loader import PROFILE
from . import db, log_ring

# ===== 配置 =====
# ANTHROPIC_BASE_URL 留空时使用 SDK 默认端点；自定义端点由操作者自行评估。
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_BASE_URL = os.getenv("ANTHROPIC_BASE_URL", "").strip()
MAINTENANCE_MODEL = os.getenv("ANTHROPIC_MODEL", "").strip()
THINKING_BUDGET = int(os.getenv("MAINTAIN_THINKING_BUDGET", "8000"))
MAX_OUTPUT_TOKENS = int(os.getenv("MAINTAIN_MAX_TOKENS", "16000"))
INPUT_USD_PER_M = float(os.getenv("MAINTAIN_INPUT_USD_PER_M", "0"))
OUTPUT_USD_PER_M = float(os.getenv("MAINTAIN_OUTPUT_USD_PER_M", "0"))
CACHE_READ_USD_PER_M = float(os.getenv("MAINTAIN_CACHE_READ_USD_PER_M", "0"))
CACHE_WRITE_USD_PER_M = float(os.getenv("MAINTAIN_CACHE_WRITE_USD_PER_M", "0"))

# ===== 路径 =====
APP_ROOT = Path(os.getenv("QQBOT_APP_ROOT", "."))
PLUGIN_DIR = APP_ROOT / "src" / "qqbot_app" / "plugin"
BACKUP_DIR = APP_ROOT / "data" / "maintain_backups"
PENDING_FLAG = APP_ROOT / "data" / ".maintain_pending"  # bot 重启后通知管理员
APPLY_LOG_FLAG = APP_ROOT / "data" / ".maintain_apply_log"  # host-side watchdog 用 (git commit / 回滚判定)

# ===== 文件白名单 / 黑名单 =====
# 白:plugin 业务代码 + JSON 配置
# 黑:绝对不能改的(secret / 数据 / 部署元信息)
FORBIDDEN_PATH_SUBSTRINGS = (
    ".env",
    "secret",
    "/__pycache__",
    "scripts/backup.sh",
    "scripts/safe_restart.sh",
    "docker-compose",
    "Dockerfile",
    "requirements.txt",  # 改 deps 要重建镜像, 别让 AI 自己改
    "src/qqbot_app/plugin/data/sensitive_words.txt",
    "src/qqbot_app/plugin/self_maintain.py",
    "src/qqbot_app/plugin/maintain_commands.py",
)

# ===== 维护模型系统 prompt =====
SYSTEM_PROMPT = """你是一个 senior Python 工程师, 维护一个 NoneBot QQ 群聊机器人。

【项目概况】
- 框架: NoneBot 2 + OneBot v11 + NapCat
- 业务代码: /app/src/qqbot_app/plugin/*.py
- 跑在 Docker 容器里, 容器有 `restart: unless-stopped`, 进程 sys.exit 后会自动重启
- 授权管理员由 ADMIN_QQ 环境变量配置，不在源码中保存真实账号
- 关键能力: AI 聊天 / 可选群管理工具 / 消息反应 / 视频解析 / 生图 / 看图等

【你被调用的两种场景】

A. **诊断模式**(纯只读)
   输入: 管理员提示 + 最近日志 + 相关代码节选
   输出: 简短中文报告 - 1)状态是否异常 2)若有, 根因 3)建议(高层, 不要 patch)
   控制在 300 字内, 别废话

B. **修复模式**
   输入: 管理员描述 + 日志 + 相关代码
   输出: ★ **严格 raw JSON, 不要任何 markdown 包裹, 不要任何 preamble/explanation, 第一个字符必须是 { ** ★
   JSON 结构:
     {
       "summary": "中文一句话描述这次改了啥",
       "risk": "low" | "medium" | "high",
       "files": [
         {"path": "src/qqbot_app/plugin/xxx.py", "new_content": "...完整文件...", "reason": "..."}
       ]
     }
   要求:
     - **不要 ```json ... ``` 包裹**, 不要"我先分析..." 之类前言, 直接 { 开头
     - 只改业务代码 src/qqbot_app/plugin/*.py 或 src/qqbot_app/plugin/data/*.json
     - 改 < 200 行, 不大重构
     - new_content 是完整新文件内容(不是 patch), 注意保留所有 import 和现有逻辑
     - 改 .env / data/ / Dockerfile / scripts/ → 不要改, 由管理员手动处理
     - 如果 hint 模糊, 输出 {"files": [], "summary": "需要管理员明确 X / Y", "risk": "low"}

【硬规矩】
- 身份必须保持为“__PROFILE_NAME__”，不得冒充真人
- 不要假设没看到的文件存在, 只参考给到的代码
- 别猜测不存在的函数; 拿不准就在 summary 里说"建议管理员手动确认 X"
- 涉及管理员保护或安全边界的代码，修改要保守
""".replace("__PROFILE_NAME__", PROFILE.display_name)


# ===== 工具函数 =====


def _is_allowed_path(rel_path: str) -> tuple[bool, str]:
    """Validate a path relative to the configured application root."""
    raw = rel_path.replace("\\", "/").strip()
    candidate = PurePosixPath(raw)
    if candidate.is_absolute() or ".." in candidate.parts or "." in candidate.parts:
        return False, f"路径 '{rel_path}' 不是安全的相对路径"
    p = candidate.as_posix()
    # 黑名单优先
    for forbid in FORBIDDEN_PATH_SUBSTRINGS:
        if forbid in p:
            return False, f"路径 '{p}' 命中黑名单 '{forbid}'"
    # 白名单 — 简单 glob 检查
    if (
        len(candidate.parts) == 4
        and candidate.parts[:3] == ("src", "qqbot_app", "plugin")
        and candidate.suffix == ".py"
    ):
        return True, ""
    if (
        len(candidate.parts) == 5
        and candidate.parts[:4] == ("src", "qqbot_app", "plugin", "data")
        and candidate.suffix == ".json"
    ):
        return True, ""
    return False, f"路径 '{p}' 不在白名单(src/qqbot_app/plugin/*.py / data/*.json)"


def _ensure_backup_dir() -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)


def _target_path(rel_path: str) -> Path:
    """Resolve an allowlisted target and reject symlink escapes from the plugin tree."""
    ok, reason = _is_allowed_path(rel_path)
    if not ok:
        raise ValueError(reason)
    plugin_root = PLUGIN_DIR.resolve()
    target = (APP_ROOT / rel_path.lstrip("/")).resolve(strict=False)
    if not target.is_relative_to(plugin_root):
        raise ValueError(f"路径 '{rel_path}' 解析后越出 plugin 目录")
    return target


def _backup_file(rel_path: str, batch_id: str) -> Optional[Path]:
    """备份原文件到 BACKUP_DIR/{rel_path}.{ts}.bak。文件不存在则返 None"""
    src = _target_path(rel_path)
    if not src.exists():
        return None
    _ensure_backup_dir()
    # URL-safe base64 keeps the original relative path reversible without nesting.
    flat = base64.urlsafe_b64encode(rel_path.lstrip("/").encode()).decode().rstrip("=")
    dst = BACKUP_DIR / f"{flat}.{batch_id}.bak"
    shutil.copy2(src, dst)
    return dst


async def _gather_runtime_context() -> str:
    """
    从 SQLite 读取维护模型需要的运行时上下文:
      - 最近 50 条聊天记录 (history)
      - 最近 20 条 agent 工具调用 (admin_log)
      - 最近 10 条 self_maintain 历史 (maintain_log)
    """
    chunks = []
    try:
        chats = await db.history_recent(limit=50)
        if chats:
            lines = []
            for c in chats:
                role = PROFILE.short_name if c["role"] == "assistant" else f"群友(uid={c['user_id']})"
                lines.append(f"{c['ts_str']} [群{c['group_id']}] {role}: {c['content']}")
            chunks.append("=== 最近 50 条群聊记录 ===\n" + "\n".join(lines))
    except Exception as e:
        chunks.append(f"=== 聊天记录读取失败: {e} ===")
    try:
        admins = await db.admin_log_recent(limit=20)
        if admins:
            lines = []
            for a in admins:
                flag = "✓" if a["success"] else "✗"
                lines.append(f"{a['ts_str']} {flag} {a['tool']} args={a['args'][:80]} msg={a['msg'][:40]}")
            chunks.append("=== 最近 20 次 agent 工具调用 (admin_log) ===\n" + "\n".join(lines))
    except Exception as e:
        chunks.append(f"=== admin_log 读取失败: {e} ===")
    try:
        mains = await db.maintain_log_recent(limit=10)
        if mains:
            lines = []
            for m in mains:
                lines.append(
                    f"{m['ts_str']} {m['kind']}({m['verdict']}) ${m['cost_usd']:.2f} "
                    f"hint={m['hint'][:50]} → {m['details'][:80]}"
                )
            chunks.append("=== 最近 10 次维修工历史 (maintain_log) ===\n" + "\n".join(lines))
    except Exception as e:
        chunks.append(f"=== maintain_log 读取失败: {e} ===")
    return "\n\n".join(chunks)


def _parse_time_window(hint: str) -> tuple[float | None, float | None]:
    """
    从 hint 解析时间窗, 返回 (start_ts, end_ts) Unix 秒;
    都 None = 没指定时间窗(全量)
    支持模式:
      "最近 5 分钟" / "最近 10min" / "最近 1 小时"
      "22:00-22:30" / "22:00 到 22:30"
      "今天 22:00 起"
    """
    import re
    from datetime import datetime, timedelta

    now = time.time()
    now_dt = datetime.now()
    h = hint.replace(" ", "").lower()
    # 最近 N 分钟/小时
    m = re.search(r"最近(\d+)(分钟|min|小时|hour|h)", h)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        sec = n * 60 if unit in ("分钟", "min") else n * 3600
        return (now - sec, now)
    # HH:MM-HH:MM
    m = re.search(r"(\d{1,2}):(\d{2})[-到~](\d{1,2}):(\d{2})", h)
    if m:
        h1, m1, h2, m2 = map(int, m.groups())
        start = now_dt.replace(hour=h1, minute=m1, second=0, microsecond=0)
        end = now_dt.replace(hour=h2, minute=m2, second=59, microsecond=0)
        # 如果 end 在未来(用户问昨天 22:00-22:30), 减一天
        if end.timestamp() > now:
            start = start - timedelta(days=1)
            end = end - timedelta(days=1)
        return (start.timestamp(), end.timestamp())
    return (None, None)


def _filter_logs_by_window(logs: list[str], start_ts: float | None, end_ts: float | None) -> list[str]:
    """按时间窗过滤 log_ring 输出。loguru 日志开头是 HH:MM:SS"""
    if start_ts is None and end_ts is None:
        return logs
    import re
    from datetime import datetime

    today = datetime.now().date()
    filtered = []
    for line in logs:
        m = re.match(r"^(\d{2}):(\d{2}):(\d{2})", line)
        if not m:
            filtered.append(line)  # 解析不出来时保留, 不过激删
            continue
        h, mn, s = map(int, m.groups())
        # 拼成今天的时间戳(粗;跨天问题罕见)
        dt = datetime.combine(today, datetime.min.time()).replace(hour=h, minute=mn, second=s)
        ts = dt.timestamp()
        if start_ts and ts < start_ts:
            continue
        if end_ts and ts > end_ts:
            continue
        filtered.append(line)
    return filtered


def _gather_code_context() -> str:
    """
    给模型看的代码全 dump — 当前 plugin 下所有 *.py 文件。
    1M context 撑得起, 而且 prompt caching 让重复调用便宜(同样 system 内容 5 分钟内 1.5/M token)。
    skip:
      - 自己 (self_maintain.py / maintain_commands.py)，避免维护模型修改自身安全边界
      - __pycache__ / .pyc / 太大单文件 > 60KB(只有可能的极端情况)
    """
    chunks = []
    files = sorted(PLUGIN_DIR.glob("*.py"))
    skipped_self = {"self_maintain.py", "maintain_commands.py"}
    for p in files:
        if p.name in skipped_self:
            continue
        try:
            content = p.read_text(encoding="utf-8")
        except Exception as e:
            chunks.append(f"=== src/qqbot_app/plugin/{p.name} 读取失败: {e} ===")
            continue
        if len(content) > 60000:
            content = content[:60000] + f"\n... (truncated, full size {len(content)})"
        chunks.append(f"=== src/qqbot_app/plugin/{p.name} ({len(content)} 字符) ===\n{content}")
    # 顺手也读 plugin/data 下的 JSON（例如静态查询数据）。
    data_dir = PLUGIN_DIR / "data"
    if data_dir.exists():
        for p in sorted(data_dir.glob("*.json")):
            try:
                content = p.read_text(encoding="utf-8")
                if len(content) > 20000:
                    content = content[:20000] + f"\n... (truncated, full size {len(content)})"
                chunks.append(f"=== src/qqbot_app/plugin/data/{p.name} ===\n{content}")
            except Exception:
                pass
    return "\n\n".join(chunks)


def _maintenance_model_configured() -> bool:
    return bool(ANTHROPIC_API_KEY and MAINTENANCE_MODEL)


# ===== Anthropic 调用封装 =====


async def _call_maintenance_model(
    user_content: str,
    *,
    use_thinking: bool = True,
    purpose: str = "diagnose",
) -> tuple[Optional[str], dict]:
    """
    调配置的维护模型，返回文本与 usage 信息。
    失败返 (None, {error: ...})
    """
    if not _maintenance_model_configured():
        return None, {"error": "ANTHROPIC_API_KEY 或 ANTHROPIC_MODEL 未配置"}
    try:
        # 延迟 import, 没装时不会爆
        from anthropic import AsyncAnthropic
    except ImportError:
        return None, {"error": "anthropic SDK 未安装"}
    client_kwargs = {"api_key": ANTHROPIC_API_KEY}
    if ANTHROPIC_BASE_URL:
        client_kwargs["base_url"] = ANTHROPIC_BASE_URL
    client = AsyncAnthropic(**client_kwargs)
    kwargs = {
        "model": MAINTENANCE_MODEL,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "system": [
            {
                "type": "text",
                "text": SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "messages": [{"role": "user", "content": user_content}],
    }
    if use_thinking:
        kwargs["thinking"] = {"type": "enabled", "budget_tokens": THINKING_BUDGET}
    try:
        resp = await client.messages.create(**kwargs)
    except Exception as e:
        logger.warning(f"self_maintain Anthropic 调用失败 purpose={purpose}: {type(e).__name__}: {e}")
        return None, {"error": str(e)[:300]}
    # 抽 text(skip thinking block)
    text = ""
    for block in resp.content:
        if hasattr(block, "type") and block.type == "text":
            text += block.text
        elif type(block).__name__ == "TextBlock":
            text += getattr(block, "text", "")
    # usage
    u = resp.usage
    usage = {
        "input": getattr(u, "input_tokens", 0),
        "output": getattr(u, "output_tokens", 0),
        "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
        "cache_creation": getattr(u, "cache_creation_input_tokens", 0) or 0,
    }
    # Pricing is operator-supplied; zero means cost is intentionally unknown.
    cost = (
        usage["input"] / 1e6 * INPUT_USD_PER_M
        + usage["output"] / 1e6 * OUTPUT_USD_PER_M
        + usage["cache_read"] / 1e6 * CACHE_READ_USD_PER_M
        + usage["cache_creation"] / 1e6 * CACHE_WRITE_USD_PER_M
    )
    usage["cost_usd"] = round(cost, 4)
    return text, usage


# ===== 公开入口:诊断 =====


async def diagnose(hint: str = "") -> tuple[Optional[str], dict]:
    """诊断模式 — 只读, 出报告 str。返回 (report, usage)"""
    logs = log_ring.recent(800)
    error_lines = log_ring.recent(200, level_filter="ERROR")
    warn_lines = log_ring.recent(200, level_filter="WARNING")
    # 时间窗过滤: hint 含 "最近 10 分钟" / "22:00-22:30" 时只送窗内日志
    start_ts, end_ts = _parse_time_window(hint)
    if start_ts or end_ts:
        logs = _filter_logs_by_window(logs, start_ts, end_ts)
        error_lines = _filter_logs_by_window(error_lines, start_ts, end_ts)
        warn_lines = _filter_logs_by_window(warn_lines, start_ts, end_ts)
        from datetime import datetime

        window_desc = (
            "\n[时间窗] "
            + (f"{datetime.fromtimestamp(start_ts):%H:%M:%S} " if start_ts else "起始不限 ")
            + "→ "
            + (f"{datetime.fromtimestamp(end_ts):%H:%M:%S}" if end_ts else "末尾不限")
            + "\n"
        )
    else:
        window_desc = ""
    code_context = _gather_code_context()
    runtime_context = await _gather_runtime_context()

    user_content = (
        ("[管理员提示]\n" + hint + window_desc + "\n\n" if hint.strip() else window_desc)
        + "[最近 ERROR 级别日志]\n"
        + ("\n".join(error_lines) if error_lines else "(空, 没有 ERROR)")
        + "\n\n[最近 WARNING 级别日志]\n"
        + ("\n".join(warn_lines[-50:]) if warn_lines else "(空)")
        + "\n\n[最近 INFO 全量日志]\n"
        + "\n".join(logs)[-30000:]  # 截断防爆 token
        + "\n\n[运行时上下文 — 聊天记录 / 工具调用 / 维修历史]\n"
        + runtime_context[:50000]
        + "\n\n[相关代码]\n"
        + code_context[:200000]  # 1M context 撑得起 ~200K 字符
        + "\n\n请按 [诊断模式] 输出报告。"
    )
    text, usage = await _call_maintenance_model(user_content, use_thinking=True, purpose="diagnose")
    # 落审计
    asyncio.create_task(
        db.maintain_log(
            kind="diagnose",
            hint=hint[:200],
            verdict="ok" if text else "fail",
            cost_usd=usage.get("cost_usd", 0),
            details=text[:2000] if text else usage.get("error", "")[:200],
        )
    )
    return text, usage


def _robust_parse_plan(raw: str) -> Optional[dict]:
    """
    把维护模型的 raw response 解析成 plan dict;允许:
    - 前后有 ``` 代码块包裹 (```json ...```)
    - 前面有 "我先分析..." 之类 preamble
    - 末尾有 trailing 文字
    - 末尾 trailing comma (用 json5-like 兜底)
    思路: 找第一个 { 和最后一个 } 之间的内容,反复尝试。
    """
    import re

    text = raw.strip()

    # 1) 直接 json.loads 试
    try:
        return json.loads(text)
    except Exception:
        pass

    # 2) 去除 ```json ... ``` 包裹
    m = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
    if m:
        candidate = m.group(1).strip()
        try:
            return json.loads(candidate)
        except Exception:
            pass

    # 3) 找第一个 { 到最后一个 } 的子串
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        candidate = text[start : end + 1]
        try:
            return json.loads(candidate)
        except Exception:
            pass
        # 4) 容忍 trailing comma  —— 用正则去掉 },} ],] 之前的逗号
        cleaned = re.sub(r",(\s*[}\]])", r"\1", candidate)
        try:
            return json.loads(cleaned)
        except Exception:
            pass

    return None


# ===== 公开入口:提修复方案 =====


async def propose_fix(hint: str) -> tuple[Optional[dict], dict]:
    """生成 plan dict {summary, risk, files}。返回 (plan, usage)"""
    logs = log_ring.recent(800)
    code_context = _gather_code_context(hint)
    runtime_context = await _gather_runtime_context()

    user_content = (
        f"[管理员请求]\n{hint}\n\n"
        + "[最近日志]\n"
        + "\n".join(logs)[-25000:]
        + "\n\n[运行时上下文 — 看历史避免重复改 / 看聊天定位 bug]\n"
        + runtime_context[:30000]
        + "\n\n[相关代码 — 你的修改基于这些文件的当前内容]\n"
        + code_context[:200000]
        + "\n\n请按 [修复模式] 输出 JSON。"
        + "记住:JSON 是 raw response 的全部内容, 不要包 markdown 代码块, 直接以 { 开头。"
        + "new_content 是文件**完整**新内容, 不是 patch。"
    )
    text, usage = await _call_maintenance_model(user_content, use_thinking=True, purpose="propose")
    if not text:
        asyncio.create_task(
            db.maintain_log(
                kind="propose_fix",
                hint=hint[:200],
                verdict="fail",
                cost_usd=usage.get("cost_usd", 0),
                details=usage.get("error", "")[:200],
            )
        )
        return None, usage
    plan = _robust_parse_plan(text)
    if plan is None:
        logger.warning(f"propose_fix JSON 解析失败; raw head={text[:300]!r}")
        asyncio.create_task(
            db.maintain_log(
                kind="propose_fix",
                hint=hint[:200],
                verdict="parse_fail",
                cost_usd=usage.get("cost_usd", 0),
                details=f"raw head: {text[:300]}",
            )
        )
        return None, usage
    asyncio.create_task(
        db.maintain_log(
            kind="propose_fix",
            hint=hint[:200],
            verdict="ok",
            cost_usd=usage.get("cost_usd", 0),
            details=json.dumps(
                {
                    "summary": plan.get("summary"),
                    "risk": plan.get("risk"),
                    "n_files": len(plan.get("files", [])),
                },
                ensure_ascii=False,
            )[:500],
        )
    )
    return plan, usage


# ===== 公开入口:应用 plan =====


def validate_plan(plan: dict) -> tuple[bool, str]:
    """plan sanity check; 返回 (ok, reason)"""
    if not isinstance(plan, dict):
        return False, "plan 不是 dict"
    files = plan.get("files")
    if not isinstance(files, list):
        return False, "plan.files 不是 list"
    if not files:
        return False, "plan.files 空 - 没东西改"
    if len(files) > 8:
        return False, f"一次改 {len(files)} 个文件太多, 拒"
    total_chars = 0
    seen_paths: set[str] = set()
    for f in files:
        if not isinstance(f, dict):
            return False, "plan.files 的每一项都必须是对象"
        path = (f.get("path") or "").strip()
        new_content = f.get("new_content", "")
        if not path or not isinstance(new_content, str):
            return False, "file 缺少 path 或 new_content"
        ok, reason = _is_allowed_path(path)
        if not ok:
            return False, reason
        normalized_path = PurePosixPath(path.replace("\\", "/")).as_posix()
        if normalized_path in seen_paths:
            return False, f"plan 包含重复路径: {normalized_path}"
        seen_paths.add(normalized_path)
        try:
            _target_path(path)
        except ValueError as exc:
            return False, str(exc)
        total_chars += len(new_content)
        if len(new_content) > 80000:
            return False, f"{path} 内容 > 80k 字符, 拒"
        # 简单 Python 语法 check
        if path.endswith(".py"):
            try:
                import ast

                ast.parse(new_content)
            except SyntaxError as e:
                return False, f"{path} 语法错误: {e}"
        elif path.endswith(".json"):
            try:
                json.loads(new_content)
            except json.JSONDecodeError as e:
                return False, f"{path} JSON 语法错误: {e}"
    if total_chars > 200000:
        return False, "plan 总内容 > 200k 字符, 拒"
    return True, ""


def apply_fix(plan: dict, hint: str = "") -> tuple[bool, str]:
    """
    应用 plan: 备份 → 写文件 → 落 maintain_log。
    返回 (success, message)。
    成功后由 maintain_commands 触发 trigger_restart()。
    """
    ok, reason = validate_plan(plan)
    if not ok:
        return False, f"plan 校验失败: {reason}"
    backups: list[str | None] = []
    written: list[str] = []
    batch_id = f"{time.strftime('%Y%m%d_%H%M%S')}-{time.time_ns() % 1_000_000_000:09d}"
    manifest_path = BACKUP_DIR / f"batch-{batch_id}.json"
    try:
        for fitem in plan["files"]:
            rel = fitem["path"].lstrip("/")
            full = _target_path(rel)
            bak = _backup_file(rel, batch_id)
            backups.append(str(bak.relative_to(BACKUP_DIR)) if bak else None)
            written.append(rel)
            full.parent.mkdir(parents=True, exist_ok=True)
            temporary = full.with_name(f".{full.name}.maintain-{batch_id}.tmp")
            temporary.write_text(fitem["new_content"], encoding="utf-8")
            os.replace(temporary, full)
        _ensure_backup_dir()
        manifest = {
            "batch_id": batch_id,
            "ts": time.time(),
            "files": written,
            "backups": backups,
            "summary": plan.get("summary", ""),
        }
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        # 双 flag 设计:
        # - PENDING_FLAG: bot 重启后读取，通知管理员后由 bot 删除
        # - APPLY_LOG_FLAG: host-side watchdog 读 → git commit / 90s 无回应自动 revert
        # 两个 flag 内容相同, 但 lifecycle 不同, 避免 race condition
        meta = json.dumps(
            {
                "ts": time.time(),
                "hint": hint,
                "files": written,
                "backups": backups,
                "batch_manifest": manifest_path.name,
                "summary": plan.get("summary", ""),
                "risk": plan.get("risk", ""),
            },
            ensure_ascii=False,
        )
        PENDING_FLAG.parent.mkdir(parents=True, exist_ok=True)
        PENDING_FLAG.write_text(meta)
        APPLY_LOG_FLAG.write_text(meta)
    except Exception as e:
        logger.exception("apply_fix 写文件失败")
        # 尝试回滚已写的
        _rollback_from_backups(written, backups)
        if PLUGIN_DIR.exists():
            for temporary in PLUGIN_DIR.rglob(f".*.maintain-{batch_id}.tmp"):
                temporary.unlink(missing_ok=True)
        manifest_path.unlink(missing_ok=True)
        PENDING_FLAG.unlink(missing_ok=True)
        APPLY_LOG_FLAG.unlink(missing_ok=True)
        return False, f"写入失败: {type(e).__name__}: {e}; 已尝试回滚"
    asyncio.create_task(
        db.maintain_log(
            kind="apply_fix",
            hint=hint[:200],
            verdict="written",
            cost_usd=0,
            details=json.dumps({"files": written, "summary": plan.get("summary")}, ensure_ascii=False)[:800],
        )
    )
    return True, f"已写入 {len(written)} 个文件, 立即重启"


def _rollback_from_backups(written: list[str], backups: list[str | None]) -> list[str]:
    """Restore existing files and remove files that were newly created by an apply batch."""
    restored: list[str] = []
    if len(written) != len(backups):
        logger.error("回滚元数据长度不一致，拒绝猜测备份映射")
        return restored
    backup_root = BACKUP_DIR.resolve()
    for written_path, backup_name in zip(written, backups, strict=True):
        try:
            target = _target_path(written_path)
            if backup_name is None:
                target.unlink(missing_ok=True)
            else:
                backup = (BACKUP_DIR / backup_name).resolve(strict=True)
                if not backup.is_relative_to(backup_root):
                    raise ValueError("备份路径越出备份目录")
                shutil.copy2(backup, target)
            restored.append(written_path)
        except Exception as exc:
            logger.error(f"回滚 {written_path} 失败: {exc}")
    return restored


def rollback_latest() -> tuple[bool, str]:
    """
    /回滚 命令调用：按最近一次 apply 的批次清单精确还原。
    """
    if not BACKUP_DIR.exists():
        return False, "没有备份目录, 没法回滚"
    manifests = sorted(BACKUP_DIR.glob("batch-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not manifests:
        return False, "没有批次清单，无法安全判断哪些文件属于同一次修改"
    manifest_path = manifests[0]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        files = manifest.get("files")
        backups = manifest.get("backups")
        if not isinstance(files, list) or not isinstance(backups, list):
            raise ValueError("批次清单缺少 files/backups")
        restored = _rollback_from_backups(files, backups)
    except Exception as exc:
        return False, f"批次清单无效: {exc}"
    if len(restored) != len(files):
        return False, f"只还原了 {len(restored)}/{len(files)} 个文件，请人工检查备份"
    manifest_path.rename(BACKUP_DIR / f"rolled-back-{manifest_path.name}")
    PENDING_FLAG.unlink(missing_ok=True)
    APPLY_LOG_FLAG.unlink(missing_ok=True)
    asyncio.create_task(
        db.maintain_log(
            kind="rollback",
            hint="",
            verdict="restored" if restored else "nothing",
            cost_usd=0,
            details=f"restored={restored}",
        )
    )
    return True, f"已精确还原 {len(restored)} 个文件: {restored}"


# ===== 重启 trigger =====


def trigger_restart(delay_sec: float = 3.0) -> None:
    """
    延迟 delay_sec 后退出，让 Docker 的 restart policy 自动拉起新进程。
    用 asyncio.create_task 提交, 不阻塞当前调用。
    """

    async def _exit_later():
        await asyncio.sleep(delay_sec)
        logger.warning("self_maintain 主动 sys.exit, docker 会自动重启")
        os._exit(0)  # 注意:用 _exit 而非 exit, 避免 atexit 阻塞

    asyncio.create_task(_exit_later())


# ===== 启动后 health-check(maintain_commands 在 on_bot_connect 调) =====


async def post_restart_check_if_pending(bot) -> Optional[str]:
    """
    如果存在 PENDING_FLAG, 说明上次 apply_fix 后重启上来了。
    检查: 1) 加载成功(本函数走到了就 OK) 2) NapCat connected(参数传入说明已连)
    成功 → 删 flag + 返回 "上线了" 消息
    若重启后未连接，由可选的 host watchdog 超时回滚。
    """
    if not PENDING_FLAG.exists():
        return None
    try:
        info = json.loads(PENDING_FLAG.read_text())
    except Exception:
        info = {}
    PENDING_FLAG.unlink()
    asyncio.create_task(
        db.maintain_log(
            kind="post_restart_ok",
            hint=info.get("hint", "")[:200],
            verdict="online",
            cost_usd=0,
            details=json.dumps(
                {"files": info.get("files"), "summary": info.get("summary")}, ensure_ascii=False
            )[:500],
        )
    )
    files_brief = ", ".join((info.get("files") or [])[:4])
    summary = info.get("summary", "")
    return (
        f"✅ 修复已上线\n改动: {files_brief}\n摘要: {summary[:200]}\n可用 /回滚 撤销, 或 /diff 看具体改了啥"
    )


# ===== 巡逻 =====


async def patrol() -> tuple[Optional[str], dict]:
    """
    巡逻一次, 看是否有异常。返回 (issue_report or None, usage)。
    None = 一切正常无需打扰。
    """
    logs = log_ring.recent(500)
    errors = log_ring.recent(200, level_filter="ERROR")
    warns = log_ring.recent(200, level_filter="WARNING")

    # 启发式快速过滤: 没 ERROR 且 WARNING 少 → 直接返 None 省钱
    if len(errors) == 0 and len(warns) < 5:
        return None, {"input": 0, "output": 0, "cost_usd": 0.0, "skipped": True}

    user_content = (
        "[巡逻请求] 检查 bot 最近 30 分钟是否有异常需要管理员关注。\n"
        "无明显异常 → 输出严格字符串 'OK',不要其他文字;\n"
        "有异常 → 输出 ≤200 字简报: 异常类型 / 频率 / 建议管理员是否要 /诊断 或 /修复\n\n"
        + "[最近 ERROR]\n"
        + ("\n".join(errors) if errors else "(空)")
        + "\n\n[最近 WARNING(节选)]\n"
        + ("\n".join(warns[-30:]) if warns else "(空)")
        + "\n\n[最近 INFO(节选)]\n"
        + "\n".join(logs)[-10000:]
    )
    text, usage = await _call_maintenance_model(user_content, use_thinking=False, purpose="patrol")
    if not text or text.strip().upper().startswith("OK"):
        asyncio.create_task(
            db.maintain_log(
                kind="patrol",
                hint="",
                verdict="ok",
                cost_usd=usage.get("cost_usd", 0),
                details="OK",
            )
        )
        return None, usage
    asyncio.create_task(
        db.maintain_log(
            kind="patrol",
            hint="",
            verdict="issue",
            cost_usd=usage.get("cost_usd", 0),
            details=text[:1000],
        )
    )
    return text, usage
