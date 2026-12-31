# handlers/brotherhood_raid_handlers.py
from astrbot.api.event import AstrMessageEvent

from ..data import DataBase
from ..managers.brotherhood_raid_manager import BrotherhoodRaidManager
from ..models import Player
from .utils import player_required

__all__ = ["BrotherhoodRaidHandlers"]


class BrotherhoodRaidHandlers:
    """结义副本指令处理器（单指令 /结义副本 多子命令）"""

    USAGE = (
        "⚔️ 结义副本用法\n"
        "━━━━━━━━━━━━━━━\n"
        "/结义副本（查看本周妖王状态与伤害榜）\n"
        "/结义副本 挑战（每人每日 2 次，按境界造成伤害）\n"
        "/结义副本 领取（妖王伏诛后参与者领取奖励，每人 1 次）\n"
        "/结义副本 兑换 [物品名]（每次挑战得妖王令，可换强化石/洗练石/空间石）\n"
        "💡 每周妖王自动重置，结义成员协力讨伐。"
    )

    def __init__(self, db: DataBase, raid_mgr: BrotherhoodRaidManager):
        self.db = db
        self.raid_mgr = raid_mgr

    @player_required
    async def handle_raid(self, player: Player, event: AstrMessageEvent, args: str = ""):
        args = (args or "").strip()
        if not args or args in ("查看", "状态", "面板"):
            yield event.plain_result(await self.raid_mgr.get_panel(player))
            return

        parts = args.split(maxsplit=1)
        sub = parts[0]
        if sub in ("挑战", "进攻", "讨伐"):
            _ok, msg = await self.raid_mgr.challenge(player)
            yield event.plain_result(msg)
            return
        if sub in ("领取", "领奖"):
            _ok, msg = await self.raid_mgr.claim(player)
            yield event.plain_result(msg)
            return
        if sub in ("兑换", "商店", "兑换商店"):
            rest = parts[1].strip() if len(parts) > 1 else ""
            if not rest or rest in ("查看", "列表"):
                yield event.plain_result(await self.raid_mgr.get_exchange_text(player))
                return
            _ok, msg = await self.raid_mgr.exchange(player, rest)
            yield event.plain_result(msg)
            return
        yield event.plain_result(self.USAGE)
