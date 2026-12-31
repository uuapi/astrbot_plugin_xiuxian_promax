# handlers/pet_breed_handlers.py
from astrbot.api.event import AstrMessageEvent

from ..data import DataBase
from ..managers.pet_breed_manager import PetBreedManager
from ..models import Player
from .utils import extract_at_target, player_required

__all__ = ["PetBreedHandlers"]


class PetBreedHandlers:
    """灵兽繁育指令处理器（单指令 /灵兽繁育 多子命令）"""

    USAGE = (
        "🐾 灵兽繁育用法\n"
        "━━━━━━━━━━━━━━━\n"
        "/灵兽繁育（查看资质、次数与待处理请求）\n"
        "/灵兽繁育 @道友（发起繁育请求，双方灵兽需 Lv.10+）\n"
        "/灵兽繁育 接受 <道友> / 拒绝 <道友> / 取消 <道友>（撤回自己发出的请求）\n"
        "💡 接受后由发起者支付 30,000 灵石 + 洗练石x2 + 强化石x1，双方资质各 +1（0~5 阶，每阶全属性 +5%）"
    )

    def __init__(self, db: DataBase, breed_mgr: PetBreedManager):
        self.db = db
        self.breed_mgr = breed_mgr

    @staticmethod
    def _resolve_target(event, text: str) -> str:
        raw = (text or "").strip()
        if not raw:
            return ""
        target = extract_at_target(event, raw)
        if target:
            return target
        return raw.lstrip("@").strip()

    @player_required
    async def handle_breed(self, player: Player, event: AstrMessageEvent, args: str = ""):
        args = (args or "").strip()
        if not args or args in ("查看", "状态", "面板"):
            yield event.plain_result(await self.breed_mgr.get_panel(player))
            return

        parts = args.split(maxsplit=1)
        sub = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub in ("接受", "同意"):
            target = self._resolve_target(event, rest)
            if not target:
                yield event.plain_result("❌ 请指定请求发起者，例如：/灵兽繁育 接受 <道友>")
                return
            _ok, msg = await self.breed_mgr.accept_request(player, target)
            yield event.plain_result(msg)
            return

        if sub in ("拒绝", "回绝"):
            target = self._resolve_target(event, rest)
            if not target:
                yield event.plain_result("❌ 请指定请求发起者，例如：/灵兽繁育 拒绝 <道友>")
                return
            _ok, msg = await self.breed_mgr.reject_request(player, target)
            yield event.plain_result(msg)
            return

        if sub in ("取消", "撤回"):
            target = self._resolve_target(event, rest)
            if not target:
                yield event.plain_result("❌ 请指定请求接收者，例如：/灵兽繁育 取消 <道友>")
                return
            _ok, msg = await self.breed_mgr.cancel_request(player, target)
            yield event.plain_result(msg)
            return

        target = self._resolve_target(event, args)
        if not target:
            yield event.plain_result(self.USAGE)
            return
        _ok, msg = await self.breed_mgr.send_request(player, target)
        yield event.plain_result(msg)
