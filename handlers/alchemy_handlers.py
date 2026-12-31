# handlers/alchemy_handlers.py
from astrbot.api.event import AstrMessageEvent
from ..managers.alchemy_manager import AlchemyManager
from ..data.data_manager import DataBase
from ..models_extended import UserStatus

class AlchemyHandlers:
    def __init__(self, db: DataBase, alchemy_mgr: AlchemyManager):
        self.db = db
        self.alchemy_mgr = alchemy_mgr
        # 按 user_id 记录炼制结果，防止并发炼丹互相覆盖
        self.last_craft_success = {}
        self.last_perfect = {}

    async def handle_recipes(self, event: AstrMessageEvent):
        """丹药配方"""
        user_id = event.get_sender_id()
        success, msg = await self.alchemy_mgr.get_available_recipes(user_id)
        yield event.plain_result(msg)

    async def handle_craft(self, event: AstrMessageEvent, pill_id: str):
        """炼丹"""
        user_id = event.get_sender_id()
        
        # 检查玩家是否存在
        player = await self.db.get_player_by_id(user_id)
        if not player:
            yield event.plain_result("❌ 你还未踏入修仙之路！")
            return
        
        # 检查玩家状态
        user_cd = await self.db.ext.get_user_cd(user_id)
        if user_cd and user_cd.type != UserStatus.IDLE:
            current_status = UserStatus.get_name(user_cd.type)
            yield event.plain_result(f"❌ 你当前正{current_status}，无法炼丹！")
            return
        
        if not pill_id:
            yield event.plain_result("❌ 请输入丹药配方ID")
            return
        
        # 尝试将pill_id转换为整数
        try:
            pill_id_int = int(pill_id)
        except ValueError:
            yield event.plain_result("❌ 请输入有效的丹药配方ID")
            return

        # v3.57.2 修复：火候两段式流程——首次投料进入火候选择，/火候 后再发同一 ID 开炉
        fire_state = await self.alchemy_mgr.peek_fire_state(user_id)
        if not (fire_state and int(fire_state.get("pill_id", -1)) == pill_id_int):
            ok_pre, pre_msg = await self.alchemy_mgr.precheck_craft(user_id, pill_id_int)
            if not ok_pre:
                yield event.plain_result(pre_msg)
                return
            ok_start, start_msg = await self.alchemy_mgr.start_fire_control(user_id, pill_id_int, pre_msg)
            if ok_start:
                yield event.plain_result(start_msg)
                self.last_craft_success[user_id] = False
                self.last_perfect[user_id] = False
                return

        success, msg, result_data = await self.alchemy_mgr.craft_pill(user_id, pill_id_int)
        # 记录本次是否真正炼成（丹劫毁丹/失败不算），供任务进度判定
        self.last_craft_success[user_id] = bool(result_data and result_data.get("success"))
        self.last_perfect[user_id] = bool(result_data and result_data.get("perfect"))
        yield event.plain_result(msg)
