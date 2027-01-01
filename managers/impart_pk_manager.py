# managers/impart_pk_manager.py
"""传承PK系统管理器"""
import random
from typing import Tuple
from ..data import DataBase
from ..models import Player
from .combat_manager import CombatManager
from .combat_manager import CombatStats

__all__ = ["ImpartPkManager"]


class ImpartPkManager:
    """传承PK管理器 - 玩家间争夺传承的战斗"""
    
    def __init__(self, db: DataBase, combat_mgr: CombatManager, config_manager=None, storage_ring_mgr=None):
        self.db = db
        self.combat_mgr = combat_mgr
        self.config_manager = config_manager
        self.storage_ring_mgr = storage_ring_mgr

    @staticmethod
    def _effective_defense(stats: CombatStats) -> int:
        effects = stats.effects or {}
        try:
            mult = float(effects.get("defense_multiplier", 1.0) or 1.0)
        except (TypeError, ValueError):
            mult = 1.0
        try:
            bonus = float(effects.get("defense_bonus", 0) or 0)
        except (TypeError, ValueError):
            bonus = 0.0
        return max(0, int((stats.defense or 0) * max(0.0, mult) + bonus))

    @classmethod
    def _strike(cls, attacker: CombatStats, defender: CombatStats) -> Tuple[int, int]:
        """计算一次攻击的 (伤害, 吸血回复量)，计入完整战斗特效。"""
        effects = attacker.effects or {}
        defense = cls._effective_defense(defender)
        base = max(1, int(attacker.atk or 0) - defense // 2)
        try:
            dmg_mult = float(effects.get("damage_multiplier", 1.0) or 1.0)
        except (TypeError, ValueError):
            dmg_mult = 1.0
        base = max(1, int(base * max(0.0, dmg_mult)))
        elem_mult = CombatManager.element_multiplier(attacker.element, defender.element)
        if elem_mult != 1.0:
            base = max(1, int(base * elem_mult))

        try:
            crit_rate = float(attacker.crit_rate or 0) + float(effects.get("crit_rate", 0) or 0)
        except (TypeError, ValueError):
            crit_rate = 0.0
        crit = crit_rate > 0 and random.randint(0, 99) < crit_rate
        damage = int(base * random.uniform(0.8, 1.2))
        if crit:
            try:
                crit_mult = float(effects.get("crit_damage", 1.5) or 1.5)
            except (TypeError, ValueError):
                crit_mult = 1.5
            damage = int(damage * crit_mult)

        pet_damage_mult = effects.get("pet_damage_mult", 0)
        if pet_damage_mult:
            try:
                pet_rate = float(effects.get("pet_coop_rate", 0.2) or 0.2)
                pet_mult = float(pet_damage_mult)
            except (TypeError, ValueError):
                pet_rate, pet_mult = 0.0, 0.0
            if pet_mult > 0 and random.random() < max(0.0, min(1.0, pet_rate)):
                pet_damage = max(1, int(float(attacker.atk or 0) * pet_mult) - defense // 2)
                damage += int(pet_damage * random.uniform(0.8, 1.2))

        try:
            lifesteal = float(effects.get("lifesteal", 0) or 0)
        except (TypeError, ValueError):
            lifesteal = 0.0
        heal = int(damage * lifesteal / 100) if lifesteal > 0 and damage > 0 else 0
        return damage, heal

    @staticmethod
    def _counter_damage(stats: CombatStats, damage: int) -> int:
        effects = stats.effects or {}
        try:
            counter = float(effects.get("counter_damage", 0) or 0)
        except (TypeError, ValueError):
            counter = 0.0
        if counter <= 0 or damage <= 0:
            return 0
        return int(damage * counter / 100)

    async def challenge_impart(self, attacker: Player, defender: Player) -> Tuple[bool, str, dict]:
        """发起传承挑战
        
        Args:
            attacker: 挑战者
            defender: 被挑战者
            
        Returns:
            (attacker_wins, battle_log, rewards)
        """
        # v3.98.0：按调用方快照构建完整战斗属性（装备固定攻防/功法特效/称号/灵兽/五行），
        # 不使用 refresh_player 以保留调用方显式传入的过期快照语义；传承数据在事务内处理。
        from .combat_snapshot import build_player_combat_stats
        atk_stats = await build_player_combat_stats(
            self.db, attacker, self.combat_mgr,
            getattr(self, "config_manager", None),
            storage_ring_mgr=getattr(self, "storage_ring_mgr", None),
            include_impart=False, refresh_player=False,
        )
        def_stats = await build_player_combat_stats(
            self.db, defender, self.combat_mgr,
            getattr(self, "config_manager", None),
            storage_ring_mgr=getattr(self, "storage_ring_mgr", None),
            include_impart=False, refresh_player=False,
        )

        # 战斗模拟
        atk_hp = atk_stats.hp
        def_hp = def_stats.hp
        
        rounds = 0
        max_rounds = 20
        battle_log = []
        
        while atk_hp > 0 and def_hp > 0 and rounds < max_rounds:
            rounds += 1
            
            # 攻击者出手
            damage, heal = self._strike(atk_stats, def_stats)
            def_hp -= damage
            if heal > 0 and atk_hp > 0:
                atk_hp = min(atk_stats.max_hp, atk_hp + heal)
            battle_log.append(f"第{rounds}回合: {attacker.user_name or attacker.user_id} 造成 {damage} 伤害")
            reflect = self._counter_damage(def_stats, damage)
            if reflect > 0:
                atk_hp -= reflect
                battle_log.append(f"第{rounds}回合: {defender.user_name or defender.user_id} 反伤 {reflect}")
            
            if def_hp <= 0 or atk_hp <= 0:
                break
            
            # 防守者反击
            counter_damage, counter_heal = self._strike(def_stats, atk_stats)
            atk_hp -= counter_damage
            if counter_heal > 0 and def_hp > 0:
                def_hp = min(def_stats.max_hp, def_hp + counter_heal)
            battle_log.append(f"第{rounds}回合: {defender.user_name or defender.user_id} 反击 {counter_damage}")
            reflect2 = self._counter_damage(atk_stats, counter_damage)
            if reflect2 > 0:
                def_hp -= reflect2
                battle_log.append(f"第{rounds}回合: {attacker.user_name or attacker.user_id} 反伤 {reflect2}")
        
        # 判定胜负
        attacker_wins = def_hp <= 0 or (atk_hp > 0 and atk_hp >= def_hp)
        
        rewards = {}
        # v3.89.0：传承增减/失败扣修为放入单事务（事务内重读最新传承与修为），
        # 任一步失败整体回滚，避免只改一方或按过期修为扣减
        await self.db.begin_immediate()
        try:
            if attacker_wins:
                attacker_impart = await self.db.ext.get_impart_info(attacker.user_id)
                defender_impart = await self.db.ext.get_impart_info(defender.user_id)
                # v3.98.0：无传承记录者胜利时创建记录并正常获得传承，避免"无传承者白嫖削减对方"
                if attacker_impart is None:
                    await self.db.conn.execute(
                        "INSERT OR IGNORE INTO impart_info (user_id, impart_hp_per, impart_mp_per, "
                        "impart_atk_per, impart_know_per, impart_burst_per) "
                        "VALUES (?, 0.0, 0.0, 0.0, 0.0, 0.0)",
                        (attacker.user_id,),
                    )
                    old_atk_per = 0.0
                else:
                    old_atk_per = float(attacker_impart.impart_atk_per or 0)
                # 胜利奖励：获得传承加成（按实际上限内增量结算，避免满值后虚报收益/继续削减对方）
                impart_gain = random.uniform(0.01, 0.05)  # 1%-5%
                actual_gain = max(0.0, min(impart_gain, 1.0 - old_atk_per))
                rewards["impart_atk_gain"] = actual_gain
                if actual_gain > 0:
                    new_atk_per = old_atk_per + actual_gain
                    await self.db.conn.execute(
                        "UPDATE impart_info SET impart_atk_per = ? WHERE user_id = ?",
                        (new_atk_per, attacker.user_id),
                    )
                    # 失败惩罚
                    if defender_impart and float(defender_impart.impart_atk_per or 0) > 0:
                        loss = min(actual_gain / 2, float(defender_impart.impart_atk_per))
                        new_def_per = float(defender_impart.impart_atk_per) - loss
                        await self.db.conn.execute(
                            "UPDATE impart_info SET impart_atk_per = ? WHERE user_id = ?",
                            (new_def_per, defender.user_id),
                        )
                        rewards["defender_loss"] = loss
            else:
                # 失败惩罚：按事务内最新修为扣减 1%
                fresh_attacker = await self.db.get_player_by_id(attacker.user_id)
                base_exp = fresh_attacker.experience if fresh_attacker else attacker.experience
                exp_loss = int((base_exp or 0) * 0.01)
                await self.db.add_player_exp(attacker.user_id, -exp_loss, commit=False)
                rewards["exp_loss"] = exp_loss
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        if not attacker_wins:
            latest = await self.db.get_player_by_id(attacker.user_id)
            if latest:
                attacker.experience = latest.experience

        return attacker_wins, "\n".join(battle_log[-6:]), rewards  # 只返回最后6条log
    
    async def get_impart_ranking(self, limit: int = 10) -> list:
        """获取传承排行榜"""
        # 查询所有传承数据，按攻击加成排序
        async with self.db.conn.execute(
            """
            SELECT user_id, impart_hp_per, impart_mp_per, impart_atk_per, 
                   impart_know_per, impart_burst_per
            FROM impart_info 
            ORDER BY impart_atk_per DESC 
            LIMIT ?
            """,
            (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
            results = []
            for row in rows:
                user_id = row[0]
                player = await self.db.get_player_by_id(user_id)
                if player:
                    total_per = row[1] + row[2] + row[3] + row[4] + row[5]
                    results.append({
                        "user_id": user_id,
                        "user_name": player.user_name or user_id[:8],
                        "atk_per": row[3],
                        "total_per": total_per
                    })
            return results
