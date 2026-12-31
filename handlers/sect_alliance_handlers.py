# handlers/sect_alliance_handlers.py
from astrbot.api.event import AstrMessageEvent

from ..data import DataBase
from ..managers.sect_alliance_manager import SectAllianceManager
from ..models import Player
from .utils import player_required

__all__ = ["SectAllianceHandlers"]


class SectAllianceHandlers:
    """宗门联盟指令处理器（单指令 /宗门联盟 多子命令）"""

    USAGE = (
        "🏛️ 宗门联盟用法\n"
        "━━━━━━━━━━━━━━━\n"
        "/宗门联盟（查看本宗联盟状态、等级与福利）\n"
        "/宗门联盟 列表（查看全部联盟排行）\n"
        "/宗门联盟 创建 <名称>（宗主，耗 5,000 宗门资金）\n"
        "/宗门联盟 申请 <联盟名>（宗主，提交入盟申请）\n"
        "/宗门联盟 同意 <宗门名> / 拒绝 <宗门名>（盟主审批）\n"
        "/宗门联盟 捐献 <灵石>（盟内成员捐献，1/10 转为联盟经验）\n"
        "/宗门联盟 建设（盟主消耗联盟资金升级聚灵阵，0~5 级，+5%/级 福利与产业分红）\n"
        "/宗门联盟 领取（每日 1 次联盟福利，按联盟等级与聚灵阵结算）\n"
        "/宗门联盟 退出（宗主退出；盟主退出自动传位）\n"
        "/宗门联盟 解散 确认（盟主解散联盟）"
    )

    def __init__(self, db: DataBase, alliance_mgr: SectAllianceManager):
        self.db = db
        self.alliance_mgr = alliance_mgr

    @player_required
    async def handle_alliance(self, player: Player, event: AstrMessageEvent, args: str = ""):
        args = (args or "").strip()
        if not args or args in ("查看", "状态", "面板", "信息"):
            yield event.plain_result(await self.alliance_mgr.get_panel(player))
            return

        parts = args.split(maxsplit=1)
        sub = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub in ("列表", "排行", "榜", "榜单"):
            yield event.plain_result(await self.alliance_mgr.get_list_text())
            return
        if sub in ("帮助", "用法", "help"):
            yield event.plain_result(self.USAGE)
            return
        if sub in ("创建", "建立"):
            if not rest:
                yield event.plain_result("用法：/宗门联盟 创建 <名称>（2~12 个字符，不含空格）")
                return
            _ok, msg = await self.alliance_mgr.create_alliance(player, rest)
            yield event.plain_result(msg)
            return
        if sub in ("申请", "加入"):
            _ok, msg = await self.alliance_mgr.apply(player, rest)
            yield event.plain_result(msg)
            return
        if sub in ("同意", "批准"):
            _ok, msg = await self.alliance_mgr.approve(player, rest)
            yield event.plain_result(msg)
            return
        if sub in ("拒绝", "驳回"):
            _ok, msg = await self.alliance_mgr.reject(player, rest)
            yield event.plain_result(msg)
            return
        if sub in ("捐献", "捐赠"):
            if not rest.isdigit():
                yield event.plain_result("用法：/宗门联盟 捐献 <灵石>（至少 100 灵石）")
                return
            _ok, msg = await self.alliance_mgr.donate(player, int(rest))
            yield event.plain_result(msg)
            return
        if sub in ("建设", "升级", "聚灵阵"):
            _ok, msg = await self.alliance_mgr.upgrade_building(player)
            yield event.plain_result(msg)
            return
        if sub in ("领取", "福利", "领福利"):
            _ok, msg = await self.alliance_mgr.claim_daily(player)
            yield event.plain_result(msg)
            return
        if sub in ("退出", "离开"):
            _ok, msg = await self.alliance_mgr.leave_alliance(player)
            yield event.plain_result(msg)
            return
        if sub == "解散":
            _ok, msg = await self.alliance_mgr.disband_alliance(player, "确认" in rest)
            yield event.plain_result(msg)
            return
        yield event.plain_result(self.USAGE)
