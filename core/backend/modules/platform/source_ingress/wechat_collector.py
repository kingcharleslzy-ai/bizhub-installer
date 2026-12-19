"""微信消息采集调度 — 仅触发待解析文字消息处理（消息由企业微信会话存档进来；小电脑解密导入 11-10 退役）."""

import asyncio
import logging
from datetime import datetime

from backend.database import async_session
from .message_parser import parse_pending_text_messages

logger = logging.getLogger(__name__)

# 工作时间窗口：只在上班时间轮询（避免微信检测异常活动踢下线）
WORK_HOUR_START = 6   # 早6点
WORK_HOUR_END = 19    # 晚7点


def _is_work_hours() -> bool:
    """判断当前是否在工作时间内"""
    now = datetime.now()
    return WORK_HOUR_START <= now.hour < WORK_HOUR_END


async def collect_and_parse_once():
    """执行一轮：仅解析待处理文字消息。

    poll 不再向数据库写入任何消息，数据库真相源统一为 decrypt。
    图片消息不再由 collector 自动碰，统一交给定时图片主链。
    """
    async with async_session() as db:
        parsed = await parse_pending_text_messages(db)
        if parsed:
            logger.info("Parsed %d text messages", parsed)

    return 0, parsed


async def collector_loop(interval_seconds: int = 120):
    """后台循环：每隔 N 秒触发一次待解析消息处理.

    默认 120 秒（2分钟）轮询一次，降低频率避免微信检测。
    非工作时间（18:00-08:00）自动休眠，不轮询。
    图片消息暂不自动解析（需要视觉模型，成本较高），
    可通过 API 手动触发。
    """
    # 启动延迟：让 API 先就绪，避免 collector 抢占资源
    await asyncio.sleep(10)
    logger.info("Collector loop started, interval=%ds, groups=%s, work_hours=%d:00-%d:00",
                interval_seconds, ", ".join(_get_groups()),
                WORK_HOUR_START, WORK_HOUR_END)
    while True:
        if not _is_work_hours():
            logger.debug("Non-work hours, sleeping 10min...")
            await asyncio.sleep(600)  # 非工作时间每10分钟检查一次是否到上班时间
            continue
        try:
            await collect_and_parse_once()
        except Exception as e:
            logger.error("Collector loop error: %s", e)
        await asyncio.sleep(interval_seconds)


def _get_groups() -> list[str]:
    from backend.config import settings
    return settings.group_list
