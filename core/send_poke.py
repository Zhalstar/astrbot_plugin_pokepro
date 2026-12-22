import asyncio
from collections.abc import Sequence

from aiocqhttp import CQHttp

from astrbot.api import logger
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .config import PluginConfig
from .observations import PokeObservations


class PokeSender:
    def __init__(self, config: PluginConfig, observations: PokeObservations):
        self.cfg = config
        self.observations = observations

    # ========= 内部工具 =========

    @staticmethod
    def _normalize_id(value: int | str | None) -> int | None:
        """规范化 ID：
        - None / 空字符串 / 0 → None
        - 非数字 → 抛异常
        """
        if value is None:
            return None

        if isinstance(value, int):
            return value if value != 0 else None

        value = str(value).strip()
        if not value:
            return None

        if not value.isdigit():
            raise ValueError("ID 必须为整数")

        result = int(value)
        return result if result != 0 else None

    # ========= 核心方法 =========

    @classmethod
    async def poke_func(
        cls,
        client: CQHttp,
        user_id: int | str,
        group_id: int | str | None = None,
    ):
        normalized_user_id = cls._normalize_id(user_id)
        if normalized_user_id is None:
            raise ValueError("user_id 不能为空或 0")

        normalized_group_id = cls._normalize_id(group_id)

        if normalized_group_id is not None:
            await client.group_poke(
                group_id=normalized_group_id,
                user_id=normalized_user_id,
            )
        else:
            await client.friend_poke(user_id=normalized_user_id)

    # ========= 事件发送 =========

    async def event_send(
        self,
        event: AiocqhttpMessageEvent,
        *,
        target_ids: Sequence[str | int],
        times: int = 1,
    ):
        """从事件发送戳一戳"""
        await self.client_send(
            event.bot,
            target_ids=target_ids,
            group_id=event.get_group_id(),
            times=times,
            event_bot_id=event.get_self_id(),
        )

    async def client_send(
        self,
        client: CQHttp,
        *,
        target_ids: Sequence[str | int],
        group_id: str | int | None = None,
        times: int = 1,
        event_bot_id: str | int | None = None,
    ) -> int:
        """Send pokes through a OneBot client.

        Args:
            client: Client associated with the target session.
            target_ids: QQ user IDs to poke.
            group_id: QQ group ID, or None for private pokes.
            times: Number of attempts per user.
            event_bot_id: Bot ID for non-tool sends originating from an event.

        Returns:
            Number of successfully sent pokes.
        """
        sent = 0
        for tid in target_ids:
            for _ in range(times):
                try:
                    if event_bot_id is not None and self.cfg.llm.read_sent_pokes:
                        self.observations.background_send(client, event_bot_id, group_id, tid)
                    await self.poke_func(
                        client=client,
                        user_id=tid,
                        group_id=group_id,
                    )
                except Exception as e:
                    logger.warning("Failed to send poke to user %s: %s", tid, e)
                else:
                    sent += 1

                await asyncio.sleep(self.cfg.poke_interval)
        return sent
