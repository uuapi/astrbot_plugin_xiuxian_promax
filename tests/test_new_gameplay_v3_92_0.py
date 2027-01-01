# tests/test_new_gameplay_v3_92_0.py
"""v3.92.0 玩法深化与修正（第三十批）：潜入掠夺事务内复核/回滚不污染 · 悬赏并发接取 · 世界Boss新鲜快照 · 观礼开池原子化"""
import asyncio
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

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
RobberyManager = _imp("managers.robbery_manager").RobberyManager
BountyManager = _imp("managers.bounty_manager").BountyManager
WorldBossManager = _imp("managers.world_boss_manager").WorldBossManager
TribulationBetManager = _imp("managers.tribulation_bet").TribulationBetManager
CombatManager = _imp("managers.combat_manager").CombatManager


class NewGameplayV3920Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3920.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.robbery = RobberyManager(self.db, self.ring)
        self.bounty = BountyManager(self.db, self.ring)
        self.world_boss = WorldBossManager(self.db, self.cm, self.ring)
        self.tribbet = TribulationBetManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, hp=1000, level=0, items=None):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=hp,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_boss(self, max_hp=1000, current_hp=1000, expire_delta=3600):
        now = int(time.time())
        cur = await self.db.conn.execute(
            "INSERT INTO world_boss (boss_name, boss_level, max_hp, current_hp, atk, defense, spawn_time, expire_time, status) "
            "VALUES (?, 2, ?, ?, 50, 50, ?, ?, 1)",
            ("测试魔龙", max_hp, current_hp, now, now + expire_delta),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    async def _mk_land(self, uid, gold_per_hour, last_collect):
        await self.db.conn.execute(
            "INSERT INTO blessed_lands (user_id, gold_per_hour, last_collect_time) VALUES (?, ?, ?)",
            (uid, gold_per_hour, last_collect),
        )
        await self.db.conn.commit()

    # ===== 1. 潜入掠夺：事务内重读目标护盾，防并发开盾绕过 =====

    async def test_robbery_rechecks_shield_inside_transaction(self):
        await self._mk_player("rb_sh_a", gold=1000, items={"迷神香": 1})
        await self._mk_player("rb_sh_t", gold=0)
        now = int(time.time())
        await self._mk_land("rb_sh_t", 1000, now - 7200)
        attacker = await self._fresh("rb_sh_a")

        orig_ensure = self.db.ext.ensure_system_config_table

        async def ensure_and_activate_shield():
            await orig_ensure()
            await self.db.update_player_fields(
                "rb_sh_t", shield_expire_time=int(time.time()) + 3600
            )

        with patch.object(
            self.db.ext, "ensure_system_config_table", new=ensure_and_activate_shield
        ), patch("random.random", return_value=0.0):
            ok, msg, caught = await self.robbery.rob_player(attacker, "rb_sh_t")
        self.assertFalse(ok, msg)
        self.assertIn("护府大阵", msg)
        self.assertFalse(caught)
        self.assertEqual((await self._fresh("rb_sh_a")).get_storage_ring_items().get("迷神香"), 1)
        self.assertEqual(attacker.get_storage_ring_items().get("迷神香"), 1)
        async with self.db.conn.execute(
            "SELECT last_collect_time FROM blessed_lands WHERE user_id = ?", ("rb_sh_t",)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], now - 7200,
                             "目标护盾生效时不得改动洞天时间戳")

    # ===== 2. 潜入掠夺：成功率按事务内最新双方境界计算 =====

    async def test_robbery_success_rate_uses_fresh_levels(self):
        now = int(time.time())
        await self._mk_player("rb_lv_a", gold=1000, level=10, items={"迷神香": 1})
        await self._mk_player("rb_lv_t", gold=0, level=10)
        await self._mk_land("rb_lv_t", 1000, now - 7200)
        stale = await self._fresh("rb_lv_a")
        stale.level_index = 0  # 过期快照：旧逻辑成功率仅 0.1

        with patch("random.random", return_value=0.5):
            ok, msg, caught = await self.robbery.rob_player(stale, "rb_lv_t")
        self.assertTrue(ok, msg)
        self.assertFalse(caught, "应按事务内最新境界计算成功率（0.6 而非 0.1）")
        fresh = await self._fresh("rb_lv_a")
        self.assertEqual(fresh.gold, 1300)
        self.assertEqual(stale.gold, 1300, "成功后应同步调用方最新余额")
        self.assertIsNone(fresh.get_storage_ring_items().get("迷神香"))
        self.assertIsNone(stale.get_storage_ring_items().get("迷神香"))

    # ===== 3. 潜入掠夺：事务回滚不污染调用方储物戒，且可安全重试 =====

    async def test_robbery_rollback_does_not_pollute_caller_items(self):
        now = int(time.time())
        await self._mk_player("rb_rb_a", gold=1000, items={"迷神香": 1})
        await self._mk_player("rb_rb_t", gold=0)
        await self._mk_land("rb_rb_t", 1000, now - 7200)
        attacker = await self._fresh("rb_rb_a")
        await self.db.conn.execute(
            "CREATE TRIGGER fail_rob_gold BEFORE UPDATE ON players "
            "WHEN NEW.user_id = 'rb_rb_a' AND NEW.gold > OLD.gold "
            "BEGIN SELECT RAISE(ABORT, 'gold boom'); END"
        )
        await self.db.conn.commit()

        with patch("random.random", return_value=0.0):
            with self.assertRaises(Exception):
                await self.robbery.rob_player(attacker, "rb_rb_t")

        self.assertEqual(attacker.get_storage_ring_items().get("迷神香"), 1,
                         "事务回滚不得污染调用方储物戒")
        fresh = await self._fresh("rb_rb_a")
        self.assertEqual(fresh.get_storage_ring_items().get("迷神香"), 1)
        self.assertEqual(fresh.gold, 1000)
        async with self.db.conn.execute(
            "SELECT last_collect_time FROM blessed_lands WHERE user_id = ?", ("rb_rb_t",)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], now - 7200)

        await self.db.conn.execute("DROP TRIGGER fail_rob_gold")
        await self.db.conn.commit()
        with patch("random.random", return_value=0.0):
            ok, msg, caught = await self.robbery.rob_player(attacker, "rb_rb_t")
        self.assertTrue(ok, msg)
        self.assertFalse(caught)
        self.assertEqual((await self._fresh("rb_rb_a")).get_storage_ring_items().get("迷神香"), None)
        self.assertEqual(attacker.gold, 1300)

    # ===== 4. 潜入掠夺：失败分支提交后仍同步调用方储物戒 =====

    async def test_robbery_failed_attempt_syncs_caller_items(self):
        now = int(time.time())
        await self._mk_player("rb_fail_a", gold=1000, items={"迷神香": 2})
        await self._mk_player("rb_fail_t", gold=0)
        await self._mk_land("rb_fail_t", 1000, now - 7200)
        attacker = await self._fresh("rb_fail_a")

        with patch("random.random", return_value=0.99):
            ok, msg, caught = await self.robbery.rob_player(attacker, "rb_fail_t")
        self.assertTrue(ok, msg)
        self.assertTrue(caught)
        fresh = await self._fresh("rb_fail_a")
        self.assertEqual(fresh.get_storage_ring_items().get("迷神香"), 1)
        self.assertEqual(attacker.get_storage_ring_items().get("迷神香"), 1,
                         "潜入失败消耗迷神香后应同步调用方储物戒")
        self.assertEqual(fresh.gold, 1000)

    # ===== 5. 悬赏接取：系统配置表未预热时并发接取仍只成功一次 =====

    async def test_accept_bounty_concurrent_single_active(self):
        await self._mk_player("bt_race", gold=0, level=0)
        player = await self._fresh("bt_race")
        self.db.ext._system_config_ensured = False
        bounties = await self.bounty.get_bounty_list(player)
        self.assertTrue(bounties)
        target = bounties[0]

        r1, r2 = await asyncio.gather(
            self.bounty.accept_bounty(player, target["id"]),
            self.bounty.accept_bounty(player, target["id"]),
        )
        self.assertEqual(sum(1 for ok, _ in (r1, r2) if ok), 1,
                         f"并发接取悬赏只能成功一次: {r1} / {r2}")
        self.assertTrue(any("已有进行中的悬赏" in msg for ok, msg in (r1, r2) if not ok))
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM bounty_tasks WHERE user_id = ? AND status = 1",
            ("bt_race",),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 1)

    # ===== 6. 世界Boss：事务内重读最新境界，拒绝过期高境界快照 =====

    async def test_world_boss_rejects_stale_high_level(self):
        boss_id = await self._mk_boss(max_hp=1000, current_hp=1000)
        await self._mk_player("wb_stale_hi", exp=0, level=0)
        stale = await self._fresh("wb_stale_hi")
        stale.level_index = 5

        ok, msg = await self.world_boss.challenge_boss(stale)
        self.assertFalse(ok, msg)
        self.assertIn("境界不足", msg)
        async with self.db.conn.execute(
            "SELECT current_hp FROM world_boss WHERE boss_id = ?", (boss_id,)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 1000, "门槛校验失败不得扣减Boss血量")
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM world_boss_damage WHERE boss_id = ? AND user_id = ?",
            (boss_id, "wb_stale_hi"),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 0)

    # ===== 7. 世界Boss：过期低境界快照不误拒已达门槛玩家 =====

    async def test_world_boss_accepts_stale_low_level_with_fresh_level(self):
        boss_id = await self._mk_boss(max_hp=1000, current_hp=1000)
        await self._mk_player("wb_stale_lo", exp=10000, level=5)
        stale = await self._fresh("wb_stale_lo")
        stale.level_index = 0

        ok, msg = await self.world_boss.challenge_boss(stale)
        self.assertTrue(ok, msg)
        self.assertIn("伤害", msg)
        async with self.db.conn.execute(
            "SELECT current_hp FROM world_boss WHERE boss_id = ?", (boss_id,)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 750)

    # ===== 8. 世界Boss：伤害按事务内最新玩家属性计算 =====

    async def test_world_boss_damage_uses_fresh_player_stats(self):
        max_hp = 10_000_000
        boss_id = await self._mk_boss(max_hp=max_hp, current_hp=max_hp)
        await self._mk_player("wb_stat", exp=0, level=5)
        await self.db.update_player_fields(
            "wb_stat", experience=100000, atkpractice=10,
            physical_damage=50, magic_damage=30, cultivation_type="剑修",
        )
        stale = await self._fresh("wb_stat")
        stale.experience = 0
        stale.atkpractice = 0
        stale.physical_damage = 0
        stale.magic_damage = 0
        stale.cultivation_type = "灵修"

        ok, msg = await self.world_boss.challenge_boss(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("wb_stat")
        cm = CombatManager()
        atk = cm.calculate_atk(
            fresh.experience, fresh.atkpractice, 0,
            fresh.physical_damage, fresh.magic_damage, fresh.cultivation_type,
        )
        base_damage = int(atk * 100 + fresh.experience * 0.1)
        pct = min(25.0, (base_damage / max_hp) * 100)
        expected = int(max_hp * (pct / 100))
        self.assertGreater(expected, 100, "预期伤害应来自事务内最新属性")
        async with self.db.conn.execute(
            "SELECT current_hp FROM world_boss WHERE boss_id = ?", (boss_id,)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], max_hp - expected)
        async with self.db.conn.execute(
            "SELECT total_damage FROM world_boss_damage WHERE boss_id = ? AND user_id = ?",
            (boss_id, "wb_stat"),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], expected)

    # ===== 9. 渡劫观礼：并发开池单事务原子化，只成功一次 =====

    async def test_tribbet_open_pool_concurrent_single_winner(self):
        await self._mk_player("tb_open", gold=0, level=31)
        target = await self._fresh("tb_open")

        r1, r2 = await asyncio.gather(
            self.tribbet.open_pool(target, 0.5, True),
            self.tribbet.open_pool(target, 0.5, False),
        )
        self.assertEqual(sum(1 for x in (r1, r2) if x), 1,
                         f"并发开池只能成功一次: {r1} / {r2}")
        raw = await self.db.ext.get_system_config("tribbet_tb_open")
        self.assertIsNotNone(raw)
        pool = json.loads(raw)
        self.assertTrue(pool.get("open"))
        self.assertEqual(pool.get("bets"), {})
        self.assertEqual(pool.get("target_name"), "tb_open")


if __name__ == "__main__":
    unittest.main(verbosity=2)
