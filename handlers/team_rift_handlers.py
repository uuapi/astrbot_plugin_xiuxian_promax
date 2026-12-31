# handlers/team_rift_handlers.py
from astrbot.api.event import AstrMessageEvent

from ..data import DataBase
from ..managers.team_rift_manager import TeamRiftManager
from ..models import Player
from .utils import player_required

__all__ = ["TeamRiftHandlers"]


class TeamRiftHandlers:
    """组队秘境指令处理器（单指令 /组队秘境 多子命令）"""

    USAGE = (
        "🌀 组队秘境用法\n"
        "━━━━━━━━━━━━━━━\n"
        "/组队秘境（查看招募队伍与秘境）\n"
        "/组队秘境 创建 <秘境ID>\n"
        "/组队秘境 加入 <队伍ID>\n"
        "/组队秘境 开始（仅队长，至少 2 人）\n"
        "/组队秘境 离开 / 组队秘境 解散（队长）\n"
        "💡 2~3 人组队，每人每日 1 次，掉落均为真实物品。"
    )

    def __init__(self, db: DataBase, team_rift_mgr: TeamRiftManager):
        self.db = db
        self.team_rift_mgr = team_rift_mgr

    @player_required
    async def handle_team_rift(self, player: Player, event: AstrMessageEvent, args: str = ""):
        args = (args or "").strip()
        parts = args.split(maxsplit=1)
        sub = parts[0] if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub in ("", "查看", "状态", "列表"):
            yield event.plain_result(await self.team_rift_mgr.get_board_text(player))
            return

        if sub == "创建":
            if not rest or not rest.lstrip("-").isdigit():
                yield event.plain_result("❌ 请指定秘境ID，例如：/组队秘境 创建 1\n💡 /组队秘境 查看可创建秘境。")
                return
            _ok, msg = await self.team_rift_mgr.create_team(player, int(rest))
            yield event.plain_result(msg)
            return

        if sub == "加入":
            if not rest:
                yield event.plain_result("❌ 请指定队伍ID，例如：/组队秘境 加入 12345")
                return
            _ok, msg = await self.team_rift_mgr.join_team(player, rest)
            yield event.plain_result(msg)
            return

        if sub == "开始":
            _ok, msg = await self.team_rift_mgr.start_team(player)
            yield event.plain_result(msg)
            return

        if sub == "离开":
            _ok, msg = await self.team_rift_mgr.leave_team(player)
            yield event.plain_result(msg)
            return

        if sub == "解散":
            _ok, msg = await self.team_rift_mgr.disband_team(player)
            yield event.plain_result(msg)
            return

        yield event.plain_result(self.USAGE)
