"""
启动期健康检查 —— bot 连上后做几件事
- 拉群列表，对比 ENABLED_GROUPS：不在群里的告警；意外多出的群也告警
- 初始化 SQLite，加载历史
- 记录启动时间（用于 /status）
- 把启动信息打到日志
"""

import time

import nonebot
from nonebot.adapters.onebot.v11 import Bot
from nonebot.log import logger

from ..config import get_settings
from . import db, runtime_health
from .safety import ENABLED_GROUPS

_SETTINGS = get_settings()

# 启动时间 —— 给 /status 用
START_TIME = time.time()


def install() -> None:
    driver = nonebot.get_driver()
    started = {"v": False}

    @driver.on_shutdown
    async def _on_shutdown():
        from .ai_client import close_shared_client
        from .ai_news import shutdown as shutdown_news

        # Stop the collector before closing the shared database/provider clients.
        await shutdown_news()
        from .knowledge_agent import shutdown as shutdown_knowledge

        await shutdown_knowledge()
        if _SETTINGS.community.features.enabled:
            from .. import community

            await community.shutdown()
        await close_shared_client()
        await runtime_health.shutdown()
        await db.close()

    @driver.on_bot_disconnect
    async def _on_disconnect(bot):
        if isinstance(bot, Bot):
            await runtime_health.disconnect(bot)

    @driver.on_bot_connect
    async def _on_connect(bot):
        if not isinstance(bot, Bot):
            return
        # Reconnects must replace the QQ probe even though database startup is one-shot.
        await runtime_health.connect(bot)
        if started["v"]:
            return
        started["v"] = True

        # 1) 初始化 SQLite + 回灌历史
        try:
            await db.init()
            runtime_health.set_database_ready(True)
            if _SETTINGS.community.features.enabled:
                from .. import community

                await community.initialize()
                from .knowledge_agent import register_privacy_hooks

                register_privacy_hooks()
                await community.get_scheduler().start(bot)
                await community.start_quiz_pacer(bot)
            await db.warm_load_into_memory()
            logger.info("SQLite 历史已回灌内存")
        except Exception as e:
            runtime_health.set_database_ready(False, error_type=type(e).__name__)
            logger.warning(f"SQLite 初始化失败（继续运行）: {e}")

        # The optional graph has its own lifecycle; failure must not disable QQ chat.
        try:
            from .knowledge_agent import initialize as initialize_knowledge

            await initialize_knowledge()
        except Exception as exc:
            logger.warning(f"knowledge_initialize error={type(exc).__name__}")

        # 2) 检查群成员关系
        # 三集合：wanted（配置白名单）∩ joined（实际在的）= effective（生效中）
        # missing = wanted - joined：配置了但 bot 不在 → 告警（白名单失效）
        # unauthorized = joined - wanted：bot 在但没配置 → 告警（可能被人乱拉群 / 安全信号）
        try:
            group_list = await bot.get_group_list()
            joined = {str(g["group_id"]) for g in group_list}
            wanted = set(ENABLED_GROUPS)
            effective = joined & wanted
            missing = wanted - joined
            unauthorized = joined - wanted
            if missing:
                logger.warning(f"⚠️ 配置在白名单但 bot 不在的群: {sorted(missing)}")
            if unauthorized:
                logger.warning(
                    f"⚠️ bot 在但未列入白名单的群（如非预期，建议手动退群或加白）: {sorted(unauthorized)}"
                )
            logger.info(f"白名单生效群: {sorted(effective)}（共 {len(effective)} 个）")
            if _SETTINGS.features.group_tools:
                from . import management_permissions

                # Preflight is advisory for process health but authoritative for actions:
                # any unknown/member role remains fail-closed at the command boundary.
                await management_permissions.refresh_all(bot)
        except Exception as e:
            logger.warning(f"拉群列表失败: {e}")
