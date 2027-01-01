# managers/tutorial_manager.py
from ..data import DataBase
from ..models import Player

__all__ = ["TutorialManager"]

class TutorialManager:
    def __init__(self, db: DataBase):
        self.db = db

    async def check_and_advance(self, player: Player, action_type: str) -> str:
        """检查是否可以推进新手引导，返回提示信息（v3.77.0：事务内重读步数并原子发奖）"""
        msg = ""
        exp_gain, gold_gain = 0, 0
        new_step = None
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if fresh is None:
                await self.db.conn.rollback()
                return ""
            step = fresh.tutorial_step
            if step == 0 and action_type == "create":
                new_step = 1
                gold_gain = 1000
                msg = "\n\n🎓【新手引导】成功创建角色！奖励1000灵石。\n👉 下一步：发送 `/闭关` 体验修炼。"
            elif step == 1 and action_type == "cultivate":
                new_step = 2
                exp_gain = 5000
                msg = "\n\n🎓【新手引导】完成闭关！奖励5000修为。\n👉 下一步：发送 `/开始历练 巡山问道` 体验冒险。"
            elif step == 2 and action_type == "adventure":
                new_step = 3
                gold_gain = 5000
                msg = "\n\n🎓【新手引导】历练归来！奖励5000灵石。\n👉 下一步：发送 `/突破` 突破境界。"
            elif step == 3 and action_type == "breakthrough":
                new_step = 4
                # 赠送一些基础装备或丹药（这里给修为）
                exp_gain = 10000
                msg = "\n\n🎓【新手引导】恭喜突破！奖励10000修为。\n🎉 你已完成全部新手引导，浩瀚仙途正式开启！"

            if not msg:
                await self.db.conn.rollback()
                return ""

            await self.db.update_player_fields(
                player.user_id, tutorial_step=new_step, commit=False
            )
            if exp_gain:
                await self.db.add_player_exp(player.user_id, exp_gain, commit=False)
            if gold_gain:
                await self.db.add_player_gold(player.user_id, gold_gain, commit=False)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        latest = await self.db.get_player_by_id(player.user_id)
        if latest:
            player.tutorial_step = latest.tutorial_step
            player.gold = latest.gold
            player.experience = latest.experience
        return msg