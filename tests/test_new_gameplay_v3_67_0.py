# tests/test_new_gameplay_v3_67_0.py
"""v3.67.0 玩法深化与修正（第五批）：灵田/洞天事务快照、产出公式与面板对齐"""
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
SpiritFarmManager = _imp("managers.spirit_farm_manager").SpiritFarmManager
_farm_mod = _imp("managers.spirit_farm_manager")
BlessedLandManager = _imp("managers.blessed_land_manager").BlessedLandManager


class NewGameplayV3670Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3670.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.farm = SpiritFarmManager(self.db, self.ring)
        self.blessed = BlessedLandManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, items=None, level=5):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _set_land(self, uid, exp_bonus=0.05, gold_per_hour=100, level=1,
                        land_type=1, last_collect=None, furniture="[]"):
        now = int(time.time())
        last_collect = now - 3600 if last_collect is None else last_collect
        await self.db.conn.execute(
            "INSERT INTO blessed_lands (user_id, land_type, land_name, level, exp_bonus, "
            "gold_per_hour, last_collect_time, furniture) VALUES (?, ?, '小洞天', ?, ?, ?, ?, ?)",
            (uid, land_type, level, exp_bonus, gold_per_hour, last_collect, furniture),
        )
        await self.db.conn.commit()

    # ===== 1. 灵田：开垦/施肥/升级不再被过期低余额预检误拒，并同步调用方 =====

    async def test_farm_create_fertilize_upgrade_use_latest_gold(self):
        await self._mk_player("f1", gold=50000)
        stale = await self._fresh("f1")
        stale.gold = 0  # 过期低余额快照

        ok, msg = await self.farm.create_farm(stale)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("f1")).gold, 40000)
        self.assertEqual(stale.gold, 40000, "开垦灵田后应同步调用方余额")

        await self.db.conn.execute(
            "UPDATE spirit_farms SET fertility = 50 WHERE user_id = 'f1'"
        )
        await self.db.update_player_fields("f1", gold=50000)
        stale.gold = 0
        ok, msg = await self.farm.fertilize(stale)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("f1")).gold, 48000)
        self.assertEqual(stale.gold, 48000, "施肥后应同步调用方余额")
        async with self.db.conn.execute(
            "SELECT fertility FROM spirit_farms WHERE user_id = 'f1'"
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 80)

        await self.db.update_player_fields("f1", gold=100000)
        stale.gold = 0
        ok, msg = await self.farm.upgrade_farm(stale)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("f1")).gold, 95000)
        self.assertEqual(stale.gold, 95000, "升级灵田后应同步调用方余额")
        async with self.db.conn.execute(
            "SELECT level FROM spirit_farms WHERE user_id = 'f1'"
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 2)

    # ===== 2. 灵田收获：事务内读取最新修为/护盾，并同步调用方 =====

    async def test_farm_harvest_uses_fresh_shield_and_syncs(self):
        await self._mk_player("f2", gold=50000, exp=0)
        stale = await self._fresh("f2")
        ok, msg = await self.farm.create_farm(stale)
        self.assertTrue(ok, msg)
        now = int(time.time())
        crops = json.dumps([
            {"name": "灵草", "planted_time": now - 7200, "mature_time": now - 3600}
        ])
        await self.db.conn.execute(
            "UPDATE spirit_farms SET crops = ? WHERE user_id = 'f2'", (crops,)
        )
        await self.db.update_player_fields(
            "f2", gold=0, experience=10000, shield_expire_time=now + 3600
        )
        await self.db.conn.commit()
        stale.gold = 0
        stale.experience = 999999
        stale.shield_expire_time = 0  # 过期快照：护盾实际已开启

        season_mult = _farm_mod.get_season_yield_mult()
        expected_exp = int(int(500 * season_mult) * 0.8)
        expected_gold = int(int(100 * season_mult) * 0.8)

        ok, msg = await self.farm.harvest(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("f2")
        self.assertEqual(fresh.experience, 10000 + expected_exp)
        self.assertEqual(fresh.gold, expected_gold)
        self.assertEqual(stale.experience, fresh.experience, "收获后应同步调用方修为")
        self.assertEqual(stale.gold, fresh.gold, "收获后应同步调用方灵石")
        self.assertIn("护府大阵", msg, "护盾状态必须读取事务内最新玩家数据")
        self.assertEqual(fresh.get_storage_ring_items().get("灵草"), 1)

    # ===== 3. 灵草杂交：失败补偿同步调用方；成功产物真实入库 =====

    async def test_farm_hybridize_sync_and_real_product(self):
        await self._mk_player("h1", gold=20000, items={"火焰花": 1, "冰心草": 1})
        p = await self._fresh("h1")
        await self.farm.create_farm(p)
        await self.db.update_player_fields("h1", gold=1000)
        stale = await self._fresh("h1")
        stale.gold = 0
        with patch("random.random", return_value=1.0):
            ok, msg = await self.farm.hybridize(stale, "火焰花", "冰心草")
        self.assertFalse(ok)
        self.assertIn("杂交失败", msg)
        self.assertEqual((await self._fresh("h1")).gold, 4000)
        self.assertEqual(stale.gold, 4000, "杂交失败补偿应同步调用方余额")
        self.assertEqual((await self._fresh("h1")).get_storage_ring_items(), {})

        await self._mk_player("h2", gold=20000, items={"火焰花": 1, "冰心草": 1})
        p2 = await self._fresh("h2")
        await self.farm.create_farm(p2)
        stale2 = await self._fresh("h2")
        with patch("random.random", return_value=0.0):
            ok, msg = await self.farm.hybridize(stale2, "火焰花", "冰心草")
        self.assertTrue(ok, msg)
        items = (await self._fresh("h2")).get_storage_ring_items()
        self.assertEqual(items.get("冰火双生花"), 1)
        self.assertNotIn("火焰花", items)
        self.assertNotIn("冰心草", items)

    # ===== 4. 洞天：收取使用事务内最新修为/护盾/家具，并同步调用方 =====

    async def test_blessed_collect_uses_fresh_exp_shield_and_furniture(self):
        await self._mk_player("b1", gold=0, exp=0)
        stale = await self._fresh("b1")
        now = int(time.time())
        await self.db.update_player_fields(
            "b1", experience=100000, shield_expire_time=now + 3600
        )
        await self._set_land(
            "b1", exp_bonus=0.05, gold_per_hour=100,
            last_collect=now - 3600, furniture='["灵泉假山"]',
        )
        stale.gold = 0
        stale.experience = 0
        stale.shield_expire_time = 0

        info = await self.blessed.get_blessed_land_info("b1")
        self.assertIn("待收取", info)
        self.assertIn("88", info)
        self.assertIn("4,000", info)
        self.assertIn("护府大阵", info)
        self.assertIn("灵泉假山", info)

        ok, msg = await self.blessed.collect_income(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("b1")
        self.assertEqual(fresh.gold, 88)  # 100 × 1.10 × 0.8
        self.assertEqual(fresh.experience, 104000)  # 100000×5%×1×0.8
        self.assertEqual(stale.gold, 88, "洞天收取后应同步调用方灵石")
        self.assertEqual(stale.experience, 104000, "洞天收取后应同步调用方修为")
        self.assertIn("护府大阵", msg)

    # ===== 5. 洞天升级：过期低余额不误拒，且同步调用方 =====

    async def test_blessed_upgrade_uses_latest_gold_and_syncs(self):
        await self._mk_player("b2", gold=50000)
        stale = await self._fresh("b2")
        stale.gold = 0
        await self._set_land("b2", level=1)
        ok, msg = await self.blessed.upgrade_blessed_land(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("b2")
        self.assertEqual(fresh.gold, 49000)
        self.assertEqual(stale.gold, 49000, "洞天升级后应同步调用方余额")
        async with self.db.conn.execute(
            "SELECT level, exp_bonus, gold_per_hour FROM blessed_lands WHERE user_id = 'b2'"
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 2)
        self.assertGreater(row[1], 0.05)
        self.assertGreater(row[2], 100)


if __name__ == "__main__":
    unittest.main()
