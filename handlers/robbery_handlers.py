# handlers/robbery_handlers.py
from astrbot.api.event import AstrMessageEvent
from astrbot.api.all import At
from ..data import DataBase
from ..managers.robbery_manager import RobberyManager
from ..models import Player
from .utils import player_required, extract_at_target

class RobberyHandlers:
    def __init__(self, db: DataBase, robbery_mgr: RobberyManager):
        self.db = db
        self.robbery_mgr = robbery_mgr

    @player_required
    async def handle_use_shield(self, player: Player, event: AstrMessageEvent):
        success, msg = await self.robbery_mgr.use_shield(player)
        yield event.plain_result(msg)

    @player_required
    async def handle_rob(self, player: Player, event: AstrMessageEvent, target: str = ""):
        # 解析目标（从 At 中提取，跳过机器人与发送者自身）
        target_id = extract_at_target(event, target)

        if not target_id:
            yield event.plain_result("❌ 请使用 @某人 指定你要潜入的洞府对象。")
            return

        success, msg, caught = await self.robbery_mgr.rob_player(player, target_id)
        
        if caught:
            # 被挂树上，全服广播
            player_name = player.user_name or player.user_id[:6]
            broadcast_msg = (
                f"🚨 抓贼啦！🚨\n"
                f"━━━━━━━━━━━━━━━\n"
                f"修士【{player_name}】试图潜入他人洞府行窃，\n"
                f"不幸触发阵法被擒，已被挂在宗门外的大树上示众三天三夜！\n"
                f"━━━━━━━━━━━━━━━\n"
                f"（损失了一个【迷神香】）"
            )
            
            # 这里通过 main.py 的广播接口发，如果没有，就只回复当前群
            yield event.plain_result(broadcast_msg)
        else:
            yield event.plain_result(msg)