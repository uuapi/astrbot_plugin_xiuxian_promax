# managers/daily_task_manager.py
import time
import json
from typing import Tuple
from astrbot.api import logger
from ..data import DataBase
from ..models import Player

__all__ = ["DailyTaskManager"]

class DailyTaskManager:
    """日常任务管理器"""
    
    LEVEL_LIMITS = {
        "黄": {"max": 5, "base_exp": 500, "base_gold": 200},
        "玄": {"max": 3, "base_exp": 2000, "base_gold": 1000},
        "地": {"max": 2, "base_exp": 8000, "base_gold": 4000},
        "天": {"max": 1, "base_exp": 30000, "base_gold": 15000}
    }

    TASK_POOL = {
        # 黄阶（入门，境界0+，全部日常可完成）
        "黄": [
            {"title": "晨钟暮鼓", "type": "check_in", "count": 1, "desc": "完成一次每日签到"},
            {"title": "吐纳调息", "type": "cultivate", "count": 1, "desc": "完成一次闭关并出关"},
            {"title": "山门信步", "type": "adventure", "count": 1, "desc": "完成一次历练（任意路线）"},
            {"title": "田间劳作", "type": "harvest", "count": 1, "desc": "收获1次灵田作物"},
        ],
        # 玄阶（进阶，境界3+解锁押镖/秘境后全可做）
        "玄": [
            {"title": "吐纳调息", "type": "cultivate", "count": 2, "desc": "闭关出关 2 次"},
            {"title": "历练闯荡", "type": "adventure", "count": 2, "desc": "完成 2 次历练"},
            {"title": "秘境探幽", "type": "explore_rift", "count": 1, "desc": "完成 1 次秘境探索"},
            {"title": "灵田丰茂", "type": "harvest", "count": 3, "desc": "收获 3 次灵田作物"},
            {"title": "镖行义从", "type": "escort", "count": 1, "desc": "完成 1 次押镖"},
        ],
        # 地阶（高手，境界7+社交/炼丹玩法成熟）
        "地": [
            {"title": "切磋问道", "type": "spar", "count": 2, "desc": "与同道切磋 2 场"},
            {"title": "丹道精进", "type": "craft_pill", "count": 2, "desc": "成功炼制 2 枚丹药"},
            {"title": "秘境深行", "type": "explore_rift", "count": 2, "desc": "完成 2 次秘境探索"},
            {"title": "镖路艰辛", "type": "escort", "count": 2, "desc": "完成 2 次押镖"},
            {"title": "历练老手", "type": "adventure", "count": 3, "desc": "完成 3 次历练"},
        ],
        # 天阶（巅峰，境界10+，全服务性目标，需要Boss/玩家活跃）
        "天": [
            {"title": "弑神之战", "type": "boss_damage", "count": 1, "desc": "对世界Boss造成 1 次伤害"},
            {"title": "越级挑战", "type": "win_pvp", "count": 1, "desc": "在决斗中击败一名玩家"},
            {"title": "斗法名家", "type": "spar", "count": 3, "desc": "切磋 3 场"},
            {"title": "丹成九转", "type": "craft_pill", "count": 3, "desc": "成功炼制 3 枚丹药"},
        ],
    }

    # 各品阶推荐境界（接取提示用；不强制——但任务内容按境界可完成性设计）
    LEVEL_MIN_LEVEL = {"黄": 0, "玄": 3, "地": 7, "天": 10}

    def __init__(self, db: DataBase):
        self.db = db

    # ===== v6.17 每日随机任务池：每人当日可接任务不同 =====
    def _daily_seed(self, user_id: str) -> int:
        """每人每日独立种子（日期+用户ID）"""
        import hashlib
        day = time.strftime("%Y%m%d")
        return int(hashlib.md5(f"{day}_{user_id}".encode()).hexdigest()[:8], 16)

    def get_daily_pool(self, user_id: str, level: str, picks: int = 3):
        """该玩家今日该品阶可接的随机任务（每日固定，不会因查看变化）
        v3.25.5：改用稳定哈希——原 hash(level) 受 PYTHONHASHSEED 随机化，
        进程重启后当日任务池会漂移"""
        import random as _random
        import zlib
        pool = self.TASK_POOL.get(level, [])
        if not pool:
            return []
        rng = _random.Random(self._daily_seed(user_id) + zlib.crc32(level.encode("utf-8")) % 10000)
        idx = rng.sample(range(len(pool)), min(picks, len(pool)))
        return [(i, pool[i]) for i in idx]

    async def show_board(self, player: Player) -> str:
        """任务榜 v2：今日可接任务（随机池）+ 已接任务进度"""
        active_tasks = await self.db.ext.get_user_active_tasks(player.user_id)

        msg = ["📋 天道任务榜", "━━━━━━━━━━━━━━━"]

        # 已接任务
        if active_tasks:
            msg.append("【进行中】")
            for t in active_tasks:
                status_str = "✅ 已完成待领取" if t["status"] == 2 else f"进度：{t['current_progress']}/{t['target_count']}"
                msg.append(f"[{t['task_level']}阶] {t['title']} - {status_str}")
        else:
            msg.append("【进行中】暂无。")

        # v3.57.1 修复：已完成待领取任务单独展示（get_user_active_tasks 只查 status=1）
        async with self.db.conn.execute(
            "SELECT * FROM daily_tasks WHERE user_id = ? AND status = 2 AND expire_time > ?",
            (player.user_id, int(time.time())),
        ) as cursor:
            completed_tasks = [dict(r) for r in await cursor.fetchall()]
        if completed_tasks:
            msg.append("【已完成待领取】")
            for t in completed_tasks:
                msg.append(f"[{t['task_level']}阶] {t['title']} - ✅ 已完成待领取")

        # 今日可接（每品阶随机 3 个）
        msg.append("")
        msg.append("【今日可接】（每人每日随机，明早刷新）")
        date = time.strftime("%Y%m%d")
        for level in self.LEVEL_LIMITS:
            max_limit = self.LEVEL_LIMITS[level]["max"]
            used_today = await self.db.ext.syscfg_get_number(
                f"task_accept_{player.user_id}_{level}_{date}"
            )
            if used_today >= max_limit:
                msg.append(f"  [{level}阶] 今日该品阶名额已满（{max_limit}）")
                continue
            pool = self.get_daily_pool(player.user_id, level)
            if pool:
                names = " / ".join(t["title"] for _, t in pool)
                msg.append(f"  [{level}阶] {names}")
        msg.append("")
        msg.append("💡 /接取任务 <黄/玄/地/天> 从今日随机任务中抽一个接取")
        msg.append("💡 /领取任务奖励 结算已完成任务")
        return "\n".join(msg)

    def _scale_reward(self, player: Player, level: str) -> dict:
        """根据玩家境界动态缩放奖励，并附加防膨胀材料"""
        config = self.LEVEL_LIMITS[level]
        level_bonus = 1 + (player.level_index * 0.15) 
        
        exp = int(config["base_exp"] * level_bonus)
        gold = int(config["base_gold"] * level_bonus)
        
        materials = []
        if level == "黄": materials = [{"name": "灵草", "count": 3}]
        elif level == "玄": materials = [{"name": "玄铁", "count": 2}]
        elif level == "地": materials = [{"name": "洗练石", "count": 1}]
        elif level == "天": materials = [{"name": "空间石", "count": 1}]

        return {"exp": exp, "gold": gold, "materials": materials}

    async def get_task_board(self, player: Player) -> str:
        """查看今日任务面板（v6.17 代理到新版任务榜）"""
        return await self.show_board(player)

    async def generate_task(self, player: Player, level: str) -> Tuple[bool, str]:
        """接取任务（v3.91.0：事务内重读玩家、原子占用名额并写入任务，失败整体回滚）"""
        if level not in self.LEVEL_LIMITS:
            return False, "❌ 无效的任务品阶，请选择 黄/玄/地/天。"

        uid = player.user_id
        rec_level = self.LEVEL_MIN_LEVEL.get(level, 0)
        max_limit = self.LEVEL_LIMITS[level]["max"]
        date = time.strftime("%Y%m%d")
        limit_key = f"task_accept_{uid}_{level}_{date}"

        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 未找到你的修仙档案，无法接取任务。"
            fresh_level = int(getattr(fresh, "level_index", 0) or 0)
            if fresh_level < rec_level:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 【{level}阶】任务推荐境界 {rec_level}（你当前 {fresh_level}）。\n"
                    f"💡 低品阶任务同样有不错收益，且保证可以完成；先接 黄/玄 阶练手吧。"
                )

            now = int(time.time())
            await self.db.conn.execute(
                "UPDATE daily_tasks SET status = 3 WHERE user_id = ? AND status = 1 AND expire_time < ?",
                (uid, now),
            )
            async with self.db.conn.execute(
                "SELECT * FROM daily_tasks WHERE user_id = ? AND status = 1 AND expire_time > ? "
                "ORDER BY task_level DESC",
                (uid, now),
            ) as cursor:
                active_tasks = [dict(r) for r in await cursor.fetchall()]

            current_level_count = sum(1 for t in active_tasks if t["task_level"] == level)
            if current_level_count >= max_limit:
                await self.db.conn.rollback()
                return False, f"❌ 你今日的【{level}阶】任务接取次数已用尽（上限 {max_limit} 次）。"

            daily_pool = self.get_daily_pool(uid, level)
            doing_titles = {t["title"] for t in active_tasks}
            candidates = [(i, tpl) for i, tpl in daily_pool if tpl["title"] not in doing_titles]
            if not candidates:
                await self.db.conn.rollback()
                return False, f"❌ 今日【{level}阶】的随机任务你都已接取/在进行中，明日再来。"

            await self.db.conn.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, '0', ?) "
                "ON CONFLICT(key) DO NOTHING",
                (limit_key, now),
            )
            slot_cur = await self.db.conn.execute(
                "UPDATE system_config SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT), updated_at = ? "
                "WHERE key = ? AND CAST(value AS INTEGER) < ?",
                (now, limit_key, max_limit),
            )
            if slot_cur.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 你今日的【{level}阶】任务接取次数已用尽（上限 {max_limit} 次）。"

            import random as _random
            _, template = _random.choice(candidates)
            rewards = self._scale_reward(fresh, level)
            rewards_json = json.dumps(rewards, ensure_ascii=False)
            today_end = int(time.mktime(time.localtime(now)[:3] + (23, 59, 59, 0, 0, 0)))
            await self.db.conn.execute(
                "INSERT INTO daily_tasks (user_id, task_level, title, target_type, target_count, "
                "rewards_json, expire_time) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    uid, level, template["title"], template["type"],
                    template["count"], rewards_json, today_end,
                ),
            )
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[日常任务] 接取异常: {e}")
            return False, "❌ 接取任务失败，名额与任务未变更，请稍后再试。"

        return True, f"✅ 已接取【{level}阶】任务：{template['title']}\n目标：{template['desc']}"

    async def claim_rewards(self, player: Player) -> Tuple[bool, str, list]:
        """结算所有已完成的任务（加入事务防并发卡双倍奖励）"""
        # 开启事务锁
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            # 事务内重新查询任务状态，确保是最新的；过期任务不可领取
            async with self.db.conn.execute(
                "SELECT * FROM daily_tasks WHERE user_id = ? AND status = 2 AND expire_time > ?",
                (player.user_id, now)
            ) as cursor:
                completed_tasks = [dict(r) for r in await cursor.fetchall()]
            
            if not completed_tasks:
                await self.db.conn.rollback()
                return False, "❌ 当前没有已完成待领取的任务。", []
                
            total_exp = 0
            total_gold = 0
            total_items = []
            
            for task in completed_tasks:
                # 更新任务状态，并校验是否真的更新成功（防止其他协程抢先修改）
                cursor_update = await self.db.conn.execute(
                    "UPDATE daily_tasks SET status = 3 WHERE id = ? AND status = 2 AND expire_time > ?",
                    (task["id"], now)
                )
                if cursor_update.rowcount == 0:
                    # 如果受影响行数为0，说明在事务期间状态被改了（极端并发情况）
                    await self.db.conn.rollback()
                    return False, "❌ 领取失败，任务状态已变更，请重试。", []
                    
                rewards = json.loads(task["rewards_json"])
                total_exp += rewards.get("exp", 0)
                total_gold += rewards.get("gold", 0)
                total_items.extend(rewards.get("materials", []))
                
            # 事务内重新获取玩家数据，防止并发覆盖
            fresh_player = await self.db.get_player_by_id(player.user_id)
            if not fresh_player:
                await self.db.conn.rollback()
                return False, "❌ 玩家不存在。", []

            # 发放基础奖励（原子增减，防并发覆盖）
            await self.db.add_player_exp(player.user_id, total_exp, commit=False)
            await self.db.add_player_gold(player.user_id, total_gold, commit=False)
            
            await self.db.conn.commit()

            latest = await self.db.get_player_by_id(player.user_id)
            if latest:
                player.gold = latest.gold
                player.experience = latest.experience
            msg = [
                "🎁 任务奖励结算成功！",
                f"获得修为：+{total_exp:,}",
                f"获得灵石：+{total_gold:,}"
            ]
            if total_items:
                msg.append(f"获得材料：{total_items}")
                
            return True, "\n".join(msg), total_items
            
        except Exception:
            await self.db.conn.rollback()
            raise