"""NoneBot application factory and command-line entry point."""

from __future__ import annotations

import logging

import nonebot
from dotenv import load_dotenv
from nonebot.adapters.onebot.v11 import Adapter as OneBotV11Adapter


def create_app() -> None:
    """Initialize NoneBot, validate configuration, and load the plugin package."""
    load_dotenv()
    from .agent_config import get_agent_settings
    from .config import get_settings

    # A library consumer may have inspected settings before calling create_app().
    get_settings.cache_clear()
    get_agent_settings.cache_clear()
    try:
        settings = get_settings()
    except ValueError as exc:
        raise RuntimeError(f"invalid configuration:\n- {exc}") from exc
    errors = settings.startup_errors()
    if errors and settings.strict_config:
        details = "\n- ".join(errors)
        raise RuntimeError(f"invalid configuration:\n- {details}")
    for error in errors:
        logging.getLogger("qqbot.config").warning("configuration warning: %s", error)

    nonebot.init()
    driver = nonebot.get_driver()
    driver.register_adapter(OneBotV11Adapter)
    nonebot.load_plugin("qqbot_app.plugin")


def main() -> None:
    create_app()
    nonebot.run()


if __name__ == "__main__":
    main()
