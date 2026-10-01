"""Guarded deployment presets expose staged community rollouts."""

from __future__ import annotations

import importlib.util
from pathlib import Path


def _load_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "feature_presets.py"
    spec = importlib.util.spec_from_file_location("feature_presets_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_complete_community_presets_are_safe_by_default():
    module = _load_module()
    assert module.PRESETS["community-core"] == {
        "FEATURE_COMMUNITY": "true",
        "FEATURE_COMMUNITY_PRIVACY": "true",
    }
    release1 = module.PRESETS["community-release1"]
    assert release1["REPORT_AUTO_PUBLISH"] == "false"
    assert release1["HIGHLIGHT_MEDIA_ARCHIVE"] == "false"
    complete = module.PRESETS["community-complete"]
    assert complete["FEATURE_POLLS"] == "true"
    assert complete["FEATURE_GROUP_PET"] == "true"
    assert complete["FEATURE_MEME_WORKSHOP"] == "false"
    assert complete["FEATURE_VOICE_PERSONA"] == "false"
    assert complete["TIME_CAPSULE_MEDIA_ARCHIVE"] == "false"
