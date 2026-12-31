# handlers/roguelike_rift_handlers.py
from astrbot.api.event import AstrMessageEvent

from ..data import DataBase
from ..managers.roguelike_rift_manager import RoguelikeRiftManager
from ..models import Player
from .utils import player_required

__all__ = ["RoguelikeRiftHandlers"]


class RoguelikeRiftHandlers:
    """肉鸽秘境指令处理器（单指令 /肉鸽秘境 多子命令）"""

    USAGE = (
        "🌀 肉鸽秘境用法\n"
        "━━━━━━━━━━━━━━━\n"
        "/肉鸽秘境（查看当前进度与规则）\n"
        "/肉鸽秘境 开始（每日 1 次，5 层随机抉择）\n"
        "/肉鸽秘境 选择 <1-3>（选择当前层事件）\n"
        "/肉鸽秘境 放弃（提前结算已积攒奖励）\n"
        "💡 气血归零提前结束；通关第 5 层有额外奖励。"
    )

    def __init__(self, db: DataBase, roguelike_mgr: RoguelikeRiftManager):
        self.db = db
        self.roguelike_mgr = roguelike_mgr

    @player_required
    async def handle_roguelike(self, player: Player, event: AstrMessageEvent, args: str = ""):
        args = (args or "").strip()
        if not args or args in ("查看", "状态", "面板"):
            yield event.plain_result(await self.roguelike_mgr.get_status_text(player))
            return

        parts = args.split(maxsplit=1)
        sub = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub == "开始":
            _ok, msg = await self.roguelike_mgr.start_run(player)
            yield event.plain_result(msg)
            return

        if sub == "选择":
            if not rest or not rest.isdigit():
                yield event.plain_result("❌ 请指定事件编号，例如：/肉鸽秘境 选择 1")
                return
            _ok, msg = await self.roguelike_mgr.choose(player, int(rest))
            yield event.plain_result(msg)
            return

        if sub in ("放弃", "退出"):
            _ok, msg = await self.roguelike_mgr.abandon(player)
            yield event.plain_result(msg)
            return

        yield event.plain_result(self.USAGE)
