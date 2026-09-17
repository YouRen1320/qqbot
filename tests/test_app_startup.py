"""Subprocess checks for the real strict startup boundary."""

import os
import subprocess
import sys


def _clean_env(tmp_path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("FEATURE_")
        and not key.startswith("AI_")
        and key
        not in {
            "ALLOW_MEMBER_GROUP_TOOLS",
            "QQBOT_PROFILE_DIR",
        }
    }
    env.update(
        {
            "ENABLED_GROUPS": "10001",
            "AI_PRIMARY_API_KEY": "startup-test-key",
            "AI_PRIMARY_BASE_URL": "https://api.example.test/v1",
            "AI_PRIMARY_MODEL": "test-model",
            "AI_PROVIDER_PREFIX": "openai",
            "AI_PRIMARY_BREAKER_THRESHOLD": "0",
            "SEARCH_PROVIDER": "tavily",
            "ONEBOT_ACCESS_TOKEN": "startup-onebot-token",
            "QQBOT_DB_PATH": str(tmp_path / "data" / "startup.db"),
            "QQBOT_STRICT_CONFIG": "true",
        }
    )
    return env


def test_strict_startup_loads_only_safe_default_handlers(tmp_path):
    code = """
import sys
from qqbot_app.app import create_app
create_app()
assert 'qqbot_app.plugin.group_events' not in sys.modules
assert 'qqbot_app.plugin.maintain_commands' not in sys.modules
assert 'qqbot_app.plugin.agent_tools' not in sys.modules
assert 'qqbot_app.plugin.image_gen' not in sys.modules
assert 'qqbot_app.plugin.image_moderation' not in sys.modules
assert 'qqbot_app.plugin.video_parse' not in sys.modules
assert 'qqbot_app.plugin.vision' not in sys.modules
assert 'qqbot_app.plugin.blacklist' not in sys.modules
assert 'qqbot_app.plugin.loomy_remote' not in sys.modules
print('startup-ok')
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=_clean_env(tmp_path),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "startup-ok" in result.stdout


def test_strict_startup_rejects_missing_onebot_token(tmp_path):
    env = _clean_env(tmp_path)
    env.pop("ONEBOT_ACCESS_TOKEN")
    result = subprocess.run(
        [sys.executable, "-c", "from qqbot_app.app import create_app; create_app()"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "ONEBOT_ACCESS_TOKEN" in result.stderr


def test_startup_rejects_invalid_boolean_instead_of_disabling_strict_mode(tmp_path):
    env = _clean_env(tmp_path)
    env["QQBOT_STRICT_CONFIG"] = "maybe"
    result = subprocess.run(
        [sys.executable, "-c", "from qqbot_app.app import create_app; create_app()"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "QQBOT_STRICT_CONFIG must be one of" in result.stderr


def test_blank_capability_models_reuse_primary_model(tmp_path):
    env = _clean_env(tmp_path)
    env.update(
        {
            "AI_PRIMARY_MODEL_PRO": "",
            "AI_MODEL_OMNI": "",
            "AI_AGENT_MODEL": "",
        }
    )
    code = """
from qqbot_app.app import create_app
create_app()
from qqbot_app.plugin.ai_client import _PROFILES
assert _PROFILES['pro']['model'] == 'test-model'
assert _PROFILES['omni']['model'] == 'test-model'
assert _PROFILES['agent']['model'] == 'test-model'
print('fallback-ok')
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "fallback-ok" in result.stdout


def test_reasoning_effort_only_applies_when_thinking_is_enabled(tmp_path):
    env = _clean_env(tmp_path)
    env["AI_REASONING_EFFORT"] = "high"
    code = """
from qqbot_app.app import create_app
create_app()
from qqbot_app.plugin.ai_client import _provider_request_kwargs
cfg = {'model': 'deepseek-v4-flash', 'api_base': 'https://api.deepseek.com'}
disabled = _provider_request_kwargs(
    cfg=cfg, thinking='disabled', reasoning_effort=None, temperature=1.2
)
enabled = _provider_request_kwargs(
    cfg=cfg, thinking='enabled', reasoning_effort=None, temperature=None
)
assert disabled == {
    'temperature': 1.2,
    'extra_body': {'thinking': {'type': 'disabled'}},
}
assert enabled == {
    'extra_body': {
        'thinking': {'type': 'enabled'},
        'reasoning_effort': 'high',
    },
}
print('reasoning-effort-ok')
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "reasoning-effort-ok" in result.stdout


def test_all_optional_modules_can_be_enabled_together(tmp_path):
    env = _clean_env(tmp_path)
    env.update(
        {
            "ADMIN_QQ": "99999",
            "AI_MODEL_OMNI": "omni-model",
            "AI_IMAGE_REVIEW_API_KEY": "review-key",
            "AI_IMAGE_REVIEW_BASE_URL": "https://review.example.test/v1",
            "AI_IMAGE_REVIEW_MODEL": "independent-review-model",
            "IMAGE_GEN_API_KEY": "image-key",
            "IMAGE_GEN_BASE_URL": "https://images.example.test",
            "IMAGE_GEN_MODEL": "image-model",
            "ANTHROPIC_API_KEY": "maintenance-key",
            "ANTHROPIC_MODEL": "maintenance-model",
            "FILE_RELAY_BASE_URL": "http://127.0.0.1:8080/file/",
            "FEATURE_PASSIVE_CHAT": "true",
            "FEATURE_MESSAGE_REACTIONS": "true",
            "FEATURE_PERSISTENT_HISTORY": "true",
            "FEATURE_TEXT_MODERATION": "true",
            "FEATURE_IMAGE_MODERATION": "true",
            "FEATURE_GROUP_TOOLS": "true",
            "GROUP_TOOL_ACTIONS": "mute,kick,recall",
            "FEATURE_TITLE_REQUESTS": "true",
            "FEATURE_GROUP_EVENTS": "true",
            "FEATURE_SELF_MAINTAIN": "true",
            "FEATURE_IMAGE_GENERATION": "true",
            "IMAGE_GEN_DAILY_PER_GROUP": "5",
            "FEATURE_VISION": "true",
            "FEATURE_VIDEO": "true",
            "FEATURE_AUDIO_INPUT": "true",
            "FEATURE_SCHEDULER": "true",
            "FEATURE_DAILY_TOPIC": "true",
            "FEATURE_MEMORY": "true",
            "FEATURE_GROUP_MEMORY": "true",
            "FEATURE_TTS": "true",
            "TTS_PROVIDER": "openai",
            "TTS_API_KEY": "tts-key",
            "FEATURE_GUN_CODES": "true",
            "FEATURE_LOOMY_REMOTE": "true",
            "LOOMY_API_BASE_URL": "https://loomy.example.test/v1",
            "LOOMY_API_KEY": "l" * 32,
            "LOOMY_TIMEOUT_SECONDS": "180",
            "FEATURE_COMMUNITY": "true",
            "FEATURE_COMMUNITY_PRIVACY": "true",
            "FEATURE_HIGHLIGHTS": "true",
            "FEATURE_GROUP_REPORTS": "true",
            "FEATURE_EVENT_CENTER": "true",
            "FEATURE_POLLS": "true",
            "FEATURE_ACHIEVEMENTS": "true",
            "FEATURE_GROUP_PET": "true",
            "FEATURE_KNOWLEDGE_BASE": "true",
            "FEATURE_TIME_CAPSULES": "true",
            "FEATURE_MINI_GAMES": "true",
            "FEATURE_MEME_WORKSHOP": "true",
            "FEATURE_VOICE_PERSONA": "true",
            "HIGHLIGHT_MEDIA_ARCHIVE": "true",
            "HIGHLIGHT_SYNC_ESSENCE": "true",
            "REPORT_AUTO_PUBLISH": "true",
            "TIME_CAPSULE_MEDIA_ARCHIVE": "true",
        }
    )
    code = """
import sys
from qqbot_app.app import create_app
create_app()
for name in (
    'qqbot_app.plugin.agent_tools',
    'qqbot_app.plugin.group_events',
    'qqbot_app.plugin.image_gen',
    'qqbot_app.plugin.image_moderation',
    'qqbot_app.plugin.maintain_commands',
    'qqbot_app.plugin.video_parse',
    'qqbot_app.plugin.audio_input',
    'qqbot_app.plugin.vision',
    'qqbot_app.plugin.loomy_remote',
    'qqbot_app.plugin.member_memory',
    'qqbot_app.plugin.daily_topic',
    'qqbot_app.plugin.voice_output',
    'qqbot_app.plugin.community_plugin',
    'qqbot_app.plugin.community_extended_plugin',
):
    assert name in sys.modules, name
print('all-features-import-ok')
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "all-features-import-ok" in result.stdout
