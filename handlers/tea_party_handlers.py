# handlers/tea_party_handlers.py
from astrbot.api.event import AstrMessageEvent

from ..data import DataBase
from ..managers.tea_party_manager import TeaPartyManager
from ..models import Player
from .utils import player_required

__all__ = ["TeaPartyHandlers"]


class TeaPartyHandlers:
    """灵茶会指令处理器（单指令 /灵茶会 多子命令）"""

    USAGE = (
        "🍵 灵茶会用法\n"
        "━━━━━━━━━━━━━━━\n"
        "/灵茶会（查看本群茶会状态与茶品）\n"
        "/灵茶会 举办 <茶名>（默认清心茶，10 分钟内可加入）\n"
        "/灵茶会 加入（赴会，每人每日 3 次）\n"
        "/灵茶会 开始（举办者开席，至少 2 人，每日 1 次）\n"
        "/灵茶会 离开（成员离席；举办者取消茶会）\n"
        "💡 可选茶品：清心茶 / 灵芽茶 / 悟道茶"
    )

    def __init__(self, db: DataBase, tea_mgr: TeaPartyManager):
        self.db = db
        self.tea_mgr = tea_mgr

    @player_required
    async def handle_tea(self, player: Player, event: AstrMessageEvent, args: str = ""):
        group_id = ""
        try:
            gid = event.get_group_id()
            group_id = str(gid) if gid else ""
        except Exception:
            group_id = ""
        if not group_id:
            yield event.plain_result("❌ 灵茶会仅在群聊中开放。")
            return

        args = (args or "").strip()
        if not args or args in ("查看", "状态", "面板"):
            yield event.plain_result(await self.tea_mgr.get_panel(group_id, player))
            return

        parts = args.split(maxsplit=1)
        sub = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub in ("举办", "开茶会"):
            _ok, msg = await self.tea_mgr.host(group_id, player, rest)
            yield event.plain_result(msg)
            return
        if sub in ("加入", "赴会"):
            _ok, msg = await self.tea_mgr.join(group_id, player)
            yield event.plain_result(msg)
            return
        if sub in ("开始", "开席"):
            _ok, msg = await self.tea_mgr.start(group_id, player)
            yield event.plain_result(msg)
            return
        if sub in ("离开", "取消", "散会"):
            _ok, msg = await self.tea_mgr.leave(group_id, player)
            yield event.plain_result(msg)
            return
        yield event.plain_result(self.USAGE)
