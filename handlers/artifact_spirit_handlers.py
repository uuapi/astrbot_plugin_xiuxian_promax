# handlers/artifact_spirit_handlers.py
from astrbot.api.event import AstrMessageEvent

from ..data import DataBase
from ..managers.artifact_spirit_manager import ArtifactSpiritManager
from ..models import Player
from .utils import player_required

__all__ = ["ArtifactSpiritHandlers"]


class ArtifactSpiritHandlers:
    """器灵指令处理器（单指令 /器灵 多子命令）"""

    USAGE = (
        "🗡️ 器灵用法\n"
        "━━━━━━━━━━━━━━━\n"
        "/器灵（查看器灵等级与加成）\n"
        "/器灵 觉醒（装备武器后唤醒器灵，消耗 5,000 灵石 + 强化石x2）\n"
        "/器灵 蕴养（消耗灵石与材料提升器灵等级，上限 Lv.10）\n"
        "💡 每级 +1.5% 攻防 / +1% 暴击，永久生效。"
    )

    def __init__(self, db: DataBase, spirit_mgr: ArtifactSpiritManager):
        self.db = db
        self.spirit_mgr = spirit_mgr

    @player_required
    async def handle_spirit(self, player: Player, event: AstrMessageEvent, args: str = ""):
        args = (args or "").strip()
        if not args or args in ("查看", "状态", "面板"):
            yield event.plain_result(await self.spirit_mgr.get_panel(player))
            return

        parts = args.split(maxsplit=1)
        sub = parts[0]
        if sub == "觉醒":
            _ok, msg = await self.spirit_mgr.awaken(player)
            yield event.plain_result(msg)
            return
        if sub in ("蕴养", "升级", "突破"):
            _ok, msg = await self.spirit_mgr.upgrade(player)
            yield event.plain_result(msg)
            return
        yield event.plain_result(self.USAGE)
