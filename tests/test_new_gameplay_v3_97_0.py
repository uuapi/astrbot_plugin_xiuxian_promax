# tests/test_new_gameplay_v3_97_0.py
"""v3.97.0 玩法深化与修正（第三十五批）：统一战斗属性快照/灵兽协战接入 · 世界Boss击杀结算原子化"""
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
PKG = ROOT.name

_astrbot = types.ModuleType("astrbot")
_api = types.ModuleType("astrbot.api")
_api.logger = types.SimpleNamespace(
    info=lambda *a: None, warning=lambda *a: None,
    error=lambda *a: None, exception=lambda *a: None,
)
_api.AstrBotConfig = dict
_event = types.ModuleType("astrbot.api.event")
_event.AstrMessageEvent = object
_api.event = _event
_all = types.ModuleType("astrbot.api.all")
_all.At = object
_all.Plain = object
_api.all = _all
sys.modules["astrbot"] = _astrbot
sys.modules["astrbot.api"] = _api
sys.modules["astrbot.api.event"] = _event
sys.modules["astrbot.api.all"] = _all


def _imp(mod):
    return __import__(f"{PKG}.{mod}", fromlist=["x"])


Player = _imp("models").Player
DataBase = _imp("data.data_manager").DataBase
MigrationManager = _imp("data.migration").MigrationManager
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
CombatManager = _imp("managers.combat_manager").CombatManager
BossManager = _imp("managers.boss_manager").BossManager
RiftManager = _imp("managers.rift_manager").RiftManager
TowerManager = _imp("managers.tower_manager").TowerManager
HuntManager = _imp("managers.hunt_manager").HuntManager
SectRaidManager = _imp("managers.sect_raid_manager").SectRaidManager
NestDefenseManager = _imp("managers.nest_defense_manager").NestDefenseManager
SocialManager = _imp("managers.social_manager").SocialManager
TournamentManager = _imp("managers.tournament_manager").TournamentManager
WorldBossManager = _imp("managers.world_boss_manager").WorldBossManager


class NewGameplayV3970Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3970.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.combat = CombatManager()
        self.boss = BossManager(self.db, self.combat, self.cm, self.ring)
        self.rift = RiftManager(self.db, self.cm, self.ring)
        self.tower = TowerManager(self.db, self.cm, self.ring)
        self.hunt = HuntManager(self.db, self.cm, self.ring)
        self.raid = SectRaidManager(self.db, self.cm, self.ring)
        self.nest = NestDefenseManager(self.db, self.cm, self.ring)
        self.social = SocialManager(self.db, self.ring)
        self.social.config_manager = self.cm
        self.tournament = TournamentManager(self.db)
        self.tournament.config_manager = self.cm
        self.world_boss = WorldBossManager(self.db, self.cm, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, hp=1000, level=5, sect_id=0, items=None):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=hp, sect_id=sect_id,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        p.permanent_bonus = "{}"
        await self.db.create_player(p)
        await self.db.update_player_fields(
            uid, gold=gold, experience=exp, level_index=level, hp=hp,
            sect_id=sect_id, permanent_bonus="{}",
        )
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_pet(self, uid, pet_name="火灵狐", pet_type="火灵狐", level=10):
        await self.db.conn.execute(
            "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) VALUES (?, ?, ?, ?, 0)",
            (uid, pet_name, pet_type, level),
        )
        await self.db.conn.commit()

    @staticmethod
    def _bonus(crit=7, title="仙途新星", forge=None):
        data = {
            "affixes": [{"key": "crit_rate", "value": crit}],
            "titles": {title: 1.0},
        }
        if forge is not None:
            data["forge_level"] = forge
        return json.dumps(data, ensure_ascii=False)

    async def _mk_boss(self, name="测试妖王", hp=100, max_hp=100, reward=500):
        cur = await self.db.conn.execute(
            "INSERT INTO boss (boss_name, boss_level, hp, max_hp, atk, defense, stone_reward, create_time, status) "
            "VALUES (?, '练气', ?, ?, 10, 0, ?, ?, 1)",
            (name, hp, max_hp, reward, int(time.time())),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    async def _mk_world_boss(self, max_hp=10_000_000, current_hp=None):
        now = int(time.time())
        current_hp = max_hp if current_hp is None else current_hp
        cur = await self.db.conn.execute(
            "INSERT INTO world_boss (boss_name, boss_level, max_hp, current_hp, atk, defense, spawn_time, expire_time, status) "
            "VALUES (?, 2, ?, ?, 50, 50, ?, ?, 1)",
            ("测试魔龙", max_hp, current_hp, now, now + 3600),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    async def _start_nest(self, target=999999):
        ok, msg = await self.nest.start()
        self.assertTrue(ok, msg)
        raw = await self.db.ext.get_system_config(self.nest.STATE_KEY)
        state = json.loads(raw)
        state["target"] = target
        state["end_ts"] = int(time.time()) + 3600
        await self.db.ext.set_system_config(
            self.nest.STATE_KEY, json.dumps(state, ensure_ascii=False)
        )
        await self.db.ext.set_system_config(self.nest.PROGRESS_KEY, "0")
        return state

    async def _setup_raid_boss(self, sect_id, max_hp=5000, name="测试妖王"):
        state = {"name": name, "max_hp": max_hp, "end_ts": int(time.time()) + 3600}
        await self.db.ext.set_system_config(
            self.raid._active_key(sect_id), json.dumps(state, ensure_ascii=False)
        )
        await self.db.ext.set_system_config(self.raid._hp_key(sect_id), str(max_hp))
        return state

    def _assert_full_stats(self, stats, exp=200000):
        cm = CombatManager()
        base_atk = cm.calculate_atk(exp, 0, 0, 10, 10, "灵修")
        self.assertEqual(stats.exp, exp)
        self.assertEqual(stats.hp, cm.calculate_hp_mp(exp)[0])
        self.assertEqual(stats.element, "金", "应读取主修功法的配置五行")
        self.assertEqual(stats.atk, base_atk + 40, "称号固定攻击应计入战斗属性")
        self.assertEqual(stats.effects["crit_rate"], 32, "功法15 + 词条7 + 灵兽10")
        self.assertEqual(stats.effects["combo_rate"], 10)
        self.assertEqual(stats.effects["pet_damage_mult"], 0.2)
        self.assertAlmostEqual(stats.effects["pet_coop_rate"], 0.3)

    # ===== 1. 巢穴驰援：事务内最新快照 + 完整特效/灵兽/称号 =====

    async def test_nest_contribute_uses_fresh_snapshot_and_full_effects(self):
        await self._mk_player("nd1", exp=1000, level=30)
        await self._mk_pet("nd1", level=10)
        stale = await self._fresh("nd1")
        await self._start_nest(target=999999)
        bonus = self._bonus(crit=7)
        orig_begin = self.db.begin_immediate

        async def update_then_begin(*args, **kwargs):
            await self.db.conn.execute(
                "UPDATE players SET experience = ?, main_technique = ?, permanent_bonus = ? WHERE user_id = ?",
                (200000, "青锋功", bonus, "nd1"),
            )
            await self.db.conn.commit()
            return await orig_begin(*args, **kwargs)

        captured = {}

        def fake_battle(self_, p_stats, wave):
            captured["stats"] = p_stats
            return {"winner": "nd1", "rounds": 1}

        with patch.object(self.db, "begin_immediate", side_effect=update_then_begin), \
                patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_battle), \
                patch(f"{PKG}.managers.nest_defense_manager.random.uniform", return_value=1.0):
            ok, msg = await self.nest.contribute(stale)
        self.assertTrue(ok, msg)
        self._assert_full_stats(captured["stats"])

    # ===== 2. 出师考：完整战斗特效 + 心魔镜像同源五行/特效（不含灵兽协战） =====

    async def test_social_graduation_trial_uses_full_effects_and_mirrors(self):
        await self._mk_player("gm", exp=100000, level=20)
        await self._mk_player("gd", exp=1000, level=5)
        await self._mk_pet("gd", level=10)
        await self.db.conn.execute(
            "INSERT INTO master_relations (master_id, disciple_id, created_at, graduated) VALUES (?, ?, 0, 0)",
            ("gm", "gd"),
        )
        await self.db.conn.commit()
        await self.db.update_player_fields(
            "gd", experience=200000, main_technique="青锋功",
            permanent_bonus=self._bonus(crit=7),
        )
        stale = await self._fresh("gd")
        stale.experience = 1000  # 调用方过期快照
        captured = {}

        def fake_battle(self_, p_stats, mirror):
            captured["p"] = p_stats
            captured["m"] = mirror
            return {"winner": "gd", "rounds": 2}

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_battle):
            ok, msg = await self.social.graduation_trial(stale)
        self.assertTrue(ok, msg)
        self.assertIn("通过", msg)
        p_stats = captured["p"]
        mirror = captured["m"]
        self._assert_full_stats(p_stats)
        self.assertEqual(mirror.element, "金")
        self.assertEqual(mirror.effects["crit_rate"], 32)
        self.assertEqual(mirror.effects["combo_rate"], 10)
        self.assertNotIn("pet_damage_mult", mirror.effects)
        self.assertNotIn("pet_coop_rate", mirror.effects)
        self.assertEqual(mirror.max_hp, int(p_stats.max_hp * 1.25))
        self.assertEqual(mirror.atk, int(p_stats.atk * 1.15))
        self.assertEqual(mirror.defense, p_stats.defense + 10)

    # ===== 3. 斗法台：战斗属性构建统一接入完整特效 =====

    async def test_tournament_build_stats_uses_full_effects(self):
        await self._mk_player("tn1", exp=1000, level=5)
        await self._mk_pet("tn1", level=10)
        await self.db.update_player_fields(
            "tn1", experience=200000, main_technique="青锋功",
            permanent_bonus=self._bonus(crit=7),
        )
        stats = await self.tournament._build_stats(await self._fresh("tn1"))
        self._assert_full_stats(stats)

    # ===== 4-8. 镇妖塔/除妖/宗门秘境/常规Boss/秘境幽影：统一完整战斗属性 =====

    async def test_tower_challenge_includes_pet_coop_and_title(self):
        await self._mk_player("tw1", exp=1000, level=10)
        await self._mk_pet("tw1", level=10)
        await self.db.update_player_fields(
            "tw1", experience=200000, main_technique="青锋功",
            permanent_bonus=self._bonus(crit=7),
        )
        stale = await self._fresh("tw1")
        captured = {}

        def fake_battle(self_, p_stats, boss_stats):
            captured["stats"] = p_stats
            return {"winner": "tw1", "rounds": 1}

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_battle):
            ok, msg, _ = await self.tower.challenge(stale)
        self.assertTrue(ok, msg)
        self._assert_full_stats(captured["stats"])

    async def test_hunt_includes_pet_coop_and_title(self):
        await self._mk_player("hn1", exp=1000, level=10)
        await self._mk_pet("hn1", level=10)
        await self.db.update_player_fields(
            "hn1", experience=200000, main_technique="青锋功",
            permanent_bonus=self._bonus(crit=7),
        )
        stale = await self._fresh("hn1")
        captured = {}

        def fake_battle(self_, p_stats, monster):
            captured["stats"] = p_stats
            return {"winner": "hn1", "rounds": 1}

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_battle):
            ok, msg, win = await self.hunt.hunt(stale)
        self.assertTrue(ok, msg)
        self.assertTrue(win)
        self._assert_full_stats(captured["stats"])

    async def test_sect_raid_challenge_includes_pet_coop_and_title(self):
        await self._mk_player("sr1", exp=1000, level=30, sect_id=4)
        await self._mk_pet("sr1", level=10)
        await self.db.update_player_fields(
            "sr1", experience=200000, main_technique="青锋功",
            permanent_bonus=self._bonus(crit=7),
        )
        await self._setup_raid_boss(4, max_hp=5000)
        stale = await self._fresh("sr1")
        captured = {}

        def fake_battle(self_, p_stats, boss_stats):
            captured["stats"] = p_stats
            return {"damage_to_boss": 10}

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_battle):
            ok, msg, _killed = await self.raid.challenge(stale, 4)
        self.assertTrue(ok, msg)
        self._assert_full_stats(captured["stats"])

    async def test_boss_challenge_includes_pet_coop_and_title(self):
        await self._mk_boss(hp=100, max_hp=100, reward=500)
        await self._mk_player("bc1", gold=100, exp=1000, level=5)
        await self._mk_pet("bc1", level=10)
        await self.db.update_player_fields(
            "bc1", experience=200000, main_technique="青锋功",
            permanent_bonus=self._bonus(crit=7),
        )
        captured = {}

        def fake_battle(self_, p_stats, boss_stats):
            captured["stats"] = p_stats
            return {
                "winner": "bc1", "reward": 500, "rounds": 2,
                "player_final_hp": 500, "player_final_mp": 200,
                "boss_final_hp": 0, "combat_log": ["你击败了Boss"],
            }

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_battle):
            ok, msg, _result = await self.boss.challenge_boss("bc1")
        self.assertTrue(ok, msg)
        self._assert_full_stats(captured["stats"])

    async def test_rift_shadow_includes_pet_coop_and_title(self):
        await self._mk_player("rf1", exp=1000, level=5)
        await self._mk_pet("rf1", level=10)
        await self.db.update_player_fields(
            "rf1", experience=200000, main_technique="青锋功",
            permanent_bonus=self._bonus(crit=7),
        )
        stale = await self._fresh("rf1")
        captured = {}

        def fake_battle(self_, p_stats, shadow):
            captured["stats"] = p_stats
            return {"winner": "rf1", "rounds": 1}

        with patch("random.random", side_effect=[0.0, 0.5]), \
                patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_battle):
            msg = await self.rift._shadow_encounter("rf1", stale, 1)
        self.assertIn("幽影", msg)
        self._assert_full_stats(captured["stats"])

    # ===== 9. 世界Boss：尾刀击杀与全服奖励结算同事务，失败整体回滚 =====

    async def test_world_boss_kill_settlement_rolls_back_on_failure(self):
        boss_id = await self._mk_world_boss(max_hp=100, current_hp=10)
        await self._mk_player("wb_k", gold=0, exp=10000, level=5)
        killer = await self._fresh("wb_k")
        with patch.object(self.db, "update_player_fields",
                          new=AsyncMock(side_effect=RuntimeError("settle boom"))):
            ok, msg = await self.world_boss.challenge_boss(killer)
        self.assertFalse(ok)
        self.assertIn("战斗异常", msg)
        async with self.db.conn.execute(
            "SELECT status, current_hp FROM world_boss WHERE boss_id = ?", (boss_id,)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 1, "结算失败必须回滚 Boss 击杀状态")
        self.assertEqual(row[1], 10, "结算失败必须回滚 Boss 血量")
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM world_boss_damage WHERE boss_id = ? AND user_id = ?",
            (boss_id, "wb_k"),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 0, "结算失败不得留下本次伤害记录")
        self.assertIsNone(await self.db.ext.get_system_config(f"world_boss_settled_{boss_id}"))
        fresh = await self._fresh("wb_k")
        self.assertEqual(fresh.gold, 0, "结算失败不得发放奖励")

    # ===== 10. 世界Boss：伤害计算应用装备/功法伤害倍率 =====

    async def test_world_boss_damage_applies_equipment_multiplier(self):
        max_hp = 10_000_000
        boss_id = await self._mk_world_boss(max_hp=max_hp, current_hp=max_hp)
        await self._mk_player("wb_eq", gold=0, exp=100000, level=5)
        await self.db.update_player_fields(
            "wb_eq", permanent_bonus=json.dumps({"forge_level": 10}, ensure_ascii=False),
        )
        ok, msg = await self.world_boss.challenge_boss(await self._fresh("wb_eq"))
        self.assertTrue(ok, msg)
        cm = CombatManager()
        atk = cm.calculate_atk(100000, 0, 0, 10, 10, "灵修")
        base_damage = int(atk * 100 + 100000 * 0.1)
        base_damage = int(base_damage * 1.2)  # 炼器 +10 级 => 法伤倍率 1.2
        pct = min(25.0, (base_damage / max_hp) * 100)
        expected = int(max_hp * (pct / 100))
        self.assertGreater(expected, int(atk * 100 + 100000 * 0.1))
        async with self.db.conn.execute(
            "SELECT current_hp FROM world_boss WHERE boss_id = ?", (boss_id,)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], max_hp - expected)
        async with self.db.conn.execute(
            "SELECT total_damage FROM world_boss_damage WHERE boss_id = ? AND user_id = ?",
            (boss_id, "wb_eq"),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], expected)


if __name__ == "__main__":
    unittest.main()
