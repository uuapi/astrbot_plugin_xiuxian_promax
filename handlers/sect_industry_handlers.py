# handlers/sect_industry_handlers.py
from astrbot.api.event import AstrMessageEvent

from ..data import DataBase
from ..managers.sect_industry_manager import SectIndustryManager
from ..models import Player
from .utils import player_required

__all__ = ["SectIndustryHandlers"]


class SectIndustryHandlers:
    """宗门产业指令处理器（单指令 /宗门产业 多子命令）"""

    USAGE = (
        "🏭 宗门产业用法\n"
        "━━━━━━━━━━━━━━━\n"
        "/宗门产业（查看产业等级与今日分红）\n"
        "/宗门产业 投资 <产业名> <灵石>（任一成员可投资升级）\n"
        "/宗门产业 领取（每日 1 次领取分红）\n"
        "💡 可选产业：灵矿场 / 灵药园 / 百宝坊"
    )

    def __init__(self, db: DataBase, industry_mgr: SectIndustryManager):
        self.db = db
        self.industry_mgr = industry_mgr

    @player_required
    async def handle_industry(self, player: Player, event: AstrMessageEvent, args: str = ""):
        args = (args or "").strip()
        if not args or args in ("查看", "状态", "面板"):
            yield event.plain_result(await self.industry_mgr.get_panel(player))
            return

        parts = args.split(maxsplit=1)
        sub = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub == "投资":
            if not rest:
                yield event.plain_result("❌ 用法：/宗门产业 投资 <产业名> <灵石>\n示例：/宗门产业 投资 灵矿场 10000")
                return
            seg = rest.rsplit(None, 1)
            if len(seg) < 2 or not seg[1].isdigit():
                yield event.plain_result("❌ 用法：/宗门产业 投资 <产业名> <灵石>（/宗门产业 查看费用）")
                return
            _ok, msg = await self.industry_mgr.invest(player, seg[0].strip(), int(seg[1]))
            yield event.plain_result(msg)
            return

        if sub in ("领取", "领分红", "分红"):
            _ok, msg = await self.industry_mgr.claim(player)
            yield event.plain_result(msg)
            return

        yield event.plain_result(self.USAGE)
