# managers/tower_manager.py
"""镇妖塔（v3.26.0 新玩法）：逐层爬塔 PVE

设计：
- /镇妖塔 挑战「最高通关层 + 1」（每日 3 次），层数越高妖兽越强
- 通关层数永久记录；扫荡已通关最高层可快速拿奖（每日 2 次，60% 收益）
- 每 5 层额外掉落稀有物品；打破全服记录时返回首通播报文案
- 状态全部存 system_config 数值键（tower_best_* / tower_sweep_* / tower_record），不建新表
- 奖励与层数记录全走原子原语（syscfg_cas / syscfg_adjust_number / add_player_*）
"""

from typing import Tuple, Optional, List

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["TowerManager"]


class TowerManager:
    """镇妖塔：逐层挑战妖兽，冲击更高层数"""

    DAILY_CHALLENGES = 3      # 每日挑战次数
    DAILY_SWEEPS = 2          # 每日扫荡次数
    SWEEP_RATE = 0.6          # 扫荡收益比例（按最高层单层奖励）
    GLOBAL_RECORD_KEY = "tower_record"

    # 妖兽名（按层数段位轮换）
    MONSTER_NAMES = [
        "灰毛妖鼠", "赤目狼妖", "铁甲蜈妖", "噬魂鬼婢", "血煞蛛母",
        "百目蟾妖", "阴风老魅", "枯骨魔将", "九婴残魂", "堕仙傀儡",
        "炎狱魔君", "玄冥妖圣", "噬天凶兽", "上古塔灵",
    ]

    def __init__(self, db: DataBase, config_manager=None, storage_ring_mgr=None, config=None):
        self.db = db
        self.config_manager = config_manager
        self.storage_ring_mgr = storage_ring_mgr
        # v3.57.1：接入 WebUI TOWER_CONFIG（此前配置项从未被读取）
        cfg = config.get("TOWER_CONFIG", {}) if isinstance(config, dict) else {}
        if not isinstance(cfg, dict):
            cfg = {}
        try:
            self.DAILY_CHALLENGES = max(1, int(cfg.get("DAILY_CHALLENGES", self.DAILY_CHALLENGES)))
        except (TypeError, ValueError):
            pass
        try:
            self.DAILY_SWEEPS = max(0, int(cfg.get("DAILY_SWEEPS", self.DAILY_SWEEPS)))
        except (TypeError, ValueError):
            pass
        try:
            rate = float(cfg.get("SWEEP_RATE", self.SWEEP_RATE))
            if 0 < rate <= 1:
                self.SWEEP_RATE = rate
        except (TypeError, ValueError):
            pass

    # ===== 内部工具 =====

    @staticmethod
    def _best_key(uid: str) -> str:
        return f"tower_best_{uid}"

    async def get_best(self, uid: str) -> int:
        """当前最高通关层"""
        return await self.db.ext.syscfg_get_number(self._best_key(uid))

    @staticmethod
    def _sweep_key(uid: str) -> str:
        # v3.57.1 修复：扫荡次数键带日期（原实现无日期，每日 2 次变终身 2 次）
        return f"tower_sweep_{uid}_{__import__('time').strftime('%Y%m%d')}"

    @staticmethod
    def _challenge_key(uid: str) -> str:
        return f"tower_cnt_{uid}_{__import__('time').strftime('%Y%m%d')}"

    def _monster_name(self, floor: int) -> str:
        idx = min((floor - 1) // 3, len(self.MONSTER_NAMES) - 1)
        return self.MONSTER_NAMES[idx]

    @staticmethod
    def _floor_rewards(floor: int) -> Tuple[int, int]:
        """第 floor 层通关奖励（修为, 灵石）：线性 + 平方缓增"""
        exp = 300 * floor + 20 * floor * floor
        gold = 150 * floor + 10 * floor * floor
        return exp, gold

    def _bonus_item(self, floor: int) -> Optional[str]:
        """里程碑层额外掉落"""
        if floor % 10 == 0:
            return "空间石"
        if floor % 5 == 0:
            return "洗练石"
        if floor % 3 == 0:
            return "引雷符"
        return None

    # ===== 公开方法 =====

    async def challenge(self, player: Player) -> Tuple[bool, str, bool]:
        """挑战下一层。返回 (成功, 消息, 是否打破全服记录)
        v3.83.0：次数占用、层数推进、奖励/里程碑/全服记录与战败扣血全部单事务。"""
        uid = player.user_id
        pre_best = await self.db.ext.syscfg_get_number(self._best_key(uid))
        target = pre_best + 1

        # 组装玩家战斗属性（含传承与装备加成，与 Boss 挑战同源）
        try:
            from .combat_manager import CombatManager, CombatStats
            from ..core import EquipmentManager
            cm = CombatManager()
        except Exception as e:
            logger.error(f"[镇妖塔] 加载战斗组件失败: {e}")
            return False, "❌ 镇妖塔暂时关闭，请稍后再试。", False

        await self.db.ext.ensure_system_config_table()
        try:
            await self.db.begin_immediate()
        except Exception as e:
            logger.error(f"[镇妖塔] 开启挑战事务失败: {e}")
            return False, "❌ 镇妖塔暂时无法开启，请稍后再试。", False

        new_record = False
        item_lines = []
        win = False
        target = pre_best + 1
        exp_reward = gold_reward = 0
        lose_exp = 0
        new_hp = 0
        result = {}
        try:
            best_raw = await self.db.ext.get_system_config(self._best_key(uid))
            best = int(best_raw) if best_raw and str(best_raw).lstrip("-").isdigit() else 0
            if best != pre_best:
                await self.db.conn.rollback()
                return False, "⚠️ 层数记录刚刚被推进，请稍后再挑战。", False
            target = best + 1

            cnt_key = self._challenge_key(uid)
            raw_cnt = await self.db.ext.get_system_config(cnt_key)
            used = int(raw_cnt) if raw_cnt and str(raw_cnt).lstrip("-").isdigit() else 0
            if used >= self.DAILY_CHALLENGES:
                await self.db.conn.rollback()
                return False, f"❌ 今日镇妖塔挑战次数已用尽（每日 {self.DAILY_CHALLENGES} 次），明日再战！", False

            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。", False

            # v3.94.0：传承/装备特效/五行/灵兽加成全部按事务内最新玩家快照计算，
            # 避免调用方过期对象导致战斗属性与实际数据不一致。
            impart_hp = impart_mp = impart_atk = impart_crit = 0.0
            try:
                info = await self.db.ext.get_impart_info(uid)
                if info:
                    impart_hp = info.impart_hp_per
                    impart_mp = info.impart_mp_per
                    impart_atk = info.impart_atk_per
                    impart_crit = info.impart_know_per
            except Exception:
                pass

            effects = {}
            try:
                em = EquipmentManager(self.db, self.config_manager)
                effects = em.get_combat_effects(fresh)
            except Exception:
                effects = {}
            element = ""
            try:
                if self.config_manager and hasattr(self.config_manager, "get_item_element"):
                    element = (self.config_manager.get_item_element(fresh.main_technique)
                               or self.config_manager.get_item_element(fresh.weapon) or "")
            except Exception:
                element = ""
            element = element or cm.get_element_from_name(fresh.main_technique) or cm.get_element_from_name(fresh.weapon)

            pet_gold = 0.0
            try:
                from .pet_manager import PetManager
                pet_gold = await PetManager(self.db, self.storage_ring_mgr).get_gold_bonus(uid)
            except Exception:
                pet_gold = 0.0

            hp, mp = cm.calculate_hp_mp(fresh.experience, impart_hp, impart_mp)
            atk = cm.calculate_atk(
                fresh.experience, fresh.atkpractice, impart_atk,
                fresh.physical_damage, fresh.magic_damage, fresh.cultivation_type
            )
            player_stats = CombatStats(
                user_id=uid,
                name=fresh.user_name or f"道友{uid[:6]}",
                hp=hp, max_hp=hp, mp=mp, max_mp=mp,
                atk=atk, crit_rate=int(impart_crit * 100),
                exp=fresh.experience, effects=effects, element=element,
            )

            m_hp = int(900 * (1.17 ** (target - 1)))
            m_atk = int(70 * (1.14 ** (target - 1)))
            m_def = int(8 * target)
            boss_stats = CombatStats(
                user_id=str(target),
                name=f"第{target}层·{self._monster_name(target)}",
                hp=m_hp, max_hp=m_hp, mp=0, max_mp=0,
                atk=m_atk, defense=m_def, crit_rate=10,
            )
            result = cm.player_vs_boss(player_stats, boss_stats)
            win = result.get("winner") == uid
            exp_reward, gold_reward = self._floor_rewards(target)

            await self.db.ext.set_system_config(cnt_key, str(used + 1), commit=False)

            if win:
                if pet_gold > 0:
                    gold_reward = int(gold_reward * (1 + pet_gold))
                await self.db.ext.set_system_config(self._best_key(uid), str(target), commit=False)
                await self.db.add_player_exp(uid, exp_reward, commit=False)
                await self.db.add_player_gold(uid, gold_reward, commit=False)

                bonus = self._bonus_item(target)
                if bonus and self.storage_ring_mgr:
                    ok = False
                    try:
                        ok, _ = await self.storage_ring_mgr.store_item(
                            fresh, bonus, 1, silent=True, external_transaction=True
                        )
                        if ok:
                            await self.db.update_player_fields(
                                uid, storage_ring_items=fresh.storage_ring_items, commit=False
                            )
                    except Exception:
                        ok = False
                    item_lines.append(f"📦 里程碑奖励：【{bonus}】x1" + ("" if ok else "（储物戒已满，丢失）"))

                record_raw = await self.db.ext.get_system_config(self.GLOBAL_RECORD_KEY)
                record = int(record_raw) if record_raw and str(record_raw).lstrip("-").isdigit() else 0
                if target > record:
                    await self.db.ext.set_system_config(self.GLOBAL_RECORD_KEY, str(target), commit=False)
                    new_record = True
                await self.db.conn.commit()
            else:
                lose_exp = int(exp_reward * 0.2)
                await self.db.add_player_exp(uid, lose_exp, commit=False)
                await self.db.conn.execute(
                    "UPDATE players SET hp = MAX(1, CAST(hp / 3 AS INTEGER)) WHERE user_id = ?",
                    (uid,),
                )
                await self.db.conn.commit()
        except Exception as e:
            try:
                await self.db.conn.rollback()
            except Exception:
                pass
            logger.error(f"[镇妖塔] 挑战结算异常: {e}")
            return False, "❌ 镇妖塔挑战失败，已取消本次操作，请稍后再试。", False

        fresh_after = await self.db.get_player_by_id(uid)
        if fresh_after:
            player.gold = fresh_after.gold
            player.experience = fresh_after.experience
            player.hp = fresh_after.hp
            try:
                player.set_storage_ring_items(fresh_after.get_storage_ring_items())
            except Exception:
                pass

        if win:
            lines = [
                f"🗼【镇妖塔】第 {target} 层通关！",
                "━━━━━━━━━━━━━━━",
                f"⚔️ 击败：{self._monster_name(target)}（{result.get('rounds', '?')} 回合）",
                f"📈 修为：+{exp_reward:,}",
                f"💰 灵石：+{gold_reward:,}",
            ]
            lines.extend(item_lines)
            lines.append(f"🧭 当前最高通关：第 {target} 层")
            if new_record:
                lines.append("🏆 你刷新了全服最高纪录！镇妖塔为你震荡三日夜！")
            try:
                await self.db.ext.syscfg_adjust_number(
                    f"weekly_tower_{uid}_{__import__('time').strftime('%G-W%V')}", 1
                )
            except Exception:
                pass
            return True, "\n".join(lines), new_record

        new_hp = fresh_after.hp if fresh_after else max(1, int(getattr(player, "hp", 1) or 1) // 3)
        lines = [
            f"🗼【镇妖塔】第 {target} 层挑战失败",
            "━━━━━━━━━━━━━━━",
            f"💀 {self._monster_name(target)} 太过凶悍，你被迫退出塔外",
            f"📈 淬炼心得：修为 +{lose_exp:,}（保底）",
            f"💔 气血大损（剩余 {new_hp}），休息一下再战",
            f"🧭 当前最高通关：第 {pre_best} 层",
            "💡 提升装备（/强化 /洗练）、服丹、佩戴称号后再来挑战",
        ]
        return True, "\n".join(lines), False

    async def sweep(self, player: Player) -> Tuple[bool, str]:
        """扫荡已通关最高层（每日 2 次，60% 单层收益，不掉落物品）
        v3.83.0：次数占用与奖励发放合并单事务并同步调用方。"""
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        try:
            await self.db.begin_immediate()
        except Exception as e:
            logger.error(f"[镇妖塔] 开启扫荡事务失败: {e}")
            return False, "❌ 镇妖塔扫荡暂时无法开启，请稍后再试。"

        try:
            best_raw = await self.db.ext.get_system_config(self._best_key(uid))
            best = int(best_raw) if best_raw and str(best_raw).lstrip("-").isdigit() else 0
            if best < 1:
                await self.db.conn.rollback()
                return False, "❌ 你还未通关任何一层，先 /镇妖塔 挑战第 1 层吧！"
            sweep_key = self._sweep_key(uid)
            raw_sw = await self.db.ext.get_system_config(sweep_key)
            used = int(raw_sw) if raw_sw and str(raw_sw).lstrip("-").isdigit() else 0
            if used >= self.DAILY_SWEEPS:
                await self.db.conn.rollback()
                return False, f"❌ 今日扫荡次数已用尽（每日 {self.DAILY_SWEEPS} 次），明日再来。"

            exp_reward, gold_reward = self._floor_rewards(best)
            exp_reward = int(exp_reward * self.SWEEP_RATE)
            gold_reward = int(gold_reward * self.SWEEP_RATE)
            try:
                from .pet_manager import PetManager
                pet_gold = await PetManager(self.db, self.storage_ring_mgr).get_gold_bonus(uid)
                if pet_gold > 0:
                    gold_reward = int(gold_reward * (1 + pet_gold))
            except Exception:
                pass
            await self.db.add_player_exp(uid, exp_reward, commit=False)
            await self.db.add_player_gold(uid, gold_reward, commit=False)
            await self.db.ext.set_system_config(sweep_key, str(used + 1), commit=False)
            await self.db.conn.commit()
        except Exception as e:
            try:
                await self.db.conn.rollback()
            except Exception:
                pass
            logger.error(f"[镇妖塔] 扫荡结算异常: {e}")
            return False, "❌ 镇妖塔扫荡失败，请稍后再试。"

        fresh = await self.db.get_player_by_id(uid)
        if fresh:
            player.gold = fresh.gold
            player.experience = fresh.experience
        remain = self.DAILY_SWEEPS - (used + 1)
        return True, (
            f"⚡【镇妖塔·扫荡】第 {best} 层\n"
            f"━━━━━━━━━━━━━━━\n"
            f"你以昔日战绩碾压重演，收获（{int(round(self.SWEEP_RATE * 100))}%收益，无物品掉落）：\n"
            f"📈 修为：+{exp_reward:,}\n"
            f"💰 灵石：+{gold_reward:,}\n"
            f"💡 今日剩余扫荡次数：{max(0, remain)}\n"
            f"🎯 冲击第 {best + 1} 层可获得全额奖励与里程碑掉落"
        )

    async def get_panel(self, player: Player) -> str:
        """镇妖塔面板（进度 + 规则）"""
        uid = player.user_id
        best = await self.db.ext.syscfg_get_number(self._best_key(uid))
        record = await self.db.ext.syscfg_get_number(self.GLOBAL_RECORD_KEY)
        used = await self.db.ext.syscfg_get_number(self._challenge_key(uid))
        exp_reward, gold_reward = self._floor_rewards(best + 1)

        lines = [
            "🗼【镇妖塔】",
            "━━━━━━━━━━━━━━━",
            f"🧭 你的最高通关：第 {best} 层",
            f"🏆 全服纪录：第 {record} 层",
            f"🎫 今日剩余挑战：{max(0, self.DAILY_CHALLENGES - used)}/{self.DAILY_CHALLENGES}",
            "━━━━━━━━━━━━━━━",
            f"⏭️ 下一层：第 {best + 1} 层 · {self._monster_name(best + 1)}",
            f"   通关可得：修为 {exp_reward:,} + 灵石 {gold_reward:,}",
            "   每 3/5/10 层有里程碑物品掉落",
            "━━━━━━━━━━━━━━━",
            f"💡 /镇妖塔 挑战（每日{self.DAILY_CHALLENGES}次）· /镇妖塔扫荡（每日{self.DAILY_SWEEPS}次，{int(round(self.SWEEP_RATE * 100))}%收益）",
            "💡 /镇妖塔榜 查看全服登塔英杰",
        ]
        return "\n".join(lines)

    async def get_ranking(self, limit: int = 10) -> str:
        """全服登塔排行（扫描 tower_best_* 数值键）"""
        async with self.db.conn.execute(
            "SELECT key, value FROM system_config WHERE key LIKE 'tower_best_%'"
        ) as cursor:
            rows = await cursor.fetchall()

        entries: List[Tuple[str, int]] = []
        for key, value in rows:
            uid = key.replace("tower_best_", "")
            try:
                floor = int(value)
            except (TypeError, ValueError):
                continue
            if floor > 0:
                entries.append((uid, floor))
        entries.sort(key=lambda x: -x[1])

        if not entries:
            return "🗼【镇妖塔·登塔榜】\n━━━━━━━━━━━━━━━\n尚无人登塔，发 /镇妖塔 成为第一个破阵者！"

        lines = ["🗼【镇妖塔·登塔榜】", "━━━━━━━━━━━━━━━"]
        medals = ["🥇", "🥈", "🥉"]
        for i, (uid, floor) in enumerate(entries[:limit], 1):
            p = await self.db.get_player_by_id(uid)
            name = (p.user_name if p and p.user_name else uid[:8])
            medal = medals[i - 1] if i <= 3 else f"{i}."
            lines.append(f"{medal} {name} —— 第 {floor} 层")
        record = await self.db.ext.syscfg_get_number(self.GLOBAL_RECORD_KEY)
        lines.append("━━━━━━━━━━━━━━━")
        lines.append(f"🏆 全服纪录：第 {record} 层 · 发 /镇妖塔 挑战！")
        return "\n".join(lines)
