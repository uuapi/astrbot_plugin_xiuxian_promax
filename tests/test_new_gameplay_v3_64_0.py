# tests/test_new_gameplay_v3_64_0.py
"""v3.64.0 玩法深化与修正（第二批）回归测试"""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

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
BuyOrderManager = _imp("managers.buy_order_manager").BuyOrderManager
PetManager = _imp("managers.pet_manager").PetManager
XinmoManager = _imp("managers.xinmo_manager").XinmoManager
CombatStats = _imp("managers.combat_manager").CombatStats
PillCodexManager = _imp("managers.pill_codex_manager").PillCodexManager


class NewGameplayV3640Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3640.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        await self.db.ensure_performance_indexes()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.orders = BuyOrderManager(self.db, self.ring, self.cm)
        self.pets = PetManager(self.db, self.ring)
        self.xinmo = XinmoManager(self.db)
        self.codex = PillCodexManager(self.db, {}, self.cm)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, items=None, level=0):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.atk = 100
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_pet(self, uid, pet_name="火灵狐", pet_type="火灵狐", level=10):
        await self.db.conn.execute(
            "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) VALUES (?, ?, ?, ?, 0)",
            (uid, pet_name, pet_type, level),
        )
        await self.db.conn.commit()

    # ===== 1. 求购订单簿快照 =====

    async def test_buy_order_snapshots_use_fresh_gold(self):
        buyer = await self._mk_player("bo_buyer", gold=0)
        seller = await self._mk_player("bo_seller", gold=0, items={"洗练石": 5})
        # 模拟玩家对象过期：DB 已增加灵石，内存对象仍为旧值
        await self.db.update_player_fields("bo_buyer", gold=10000)
        ok, msg = await self.orders.create_order(buyer, "洗练石", 2, 1000)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("bo_buyer")).gold, 8000)
        self.assertEqual(buyer.gold, 8000, "发布订单快照应使用事务内最新余额")

        await self.db.update_player_fields("bo_seller", gold=5000)
        ok, msg = await self.orders.fill_order(seller, 1, 2)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("bo_seller")).gold, 6900)
        self.assertEqual(seller.gold, 6900, "接单快照应使用事务内最新余额")
        self.assertEqual(seller.get_storage_ring_items(), {"洗练石": 3})

        # 再下一单并取消：退还剩余托管
        await self.db.update_player_fields("bo_buyer", gold=8000)
        ok, msg = await self.orders.create_order(await self._fresh("bo_buyer"), "洗练石", 3, 1000)
        self.assertTrue(ok, msg)
        stale_buyer = await self._fresh("bo_buyer")  # gold 5000
        await self.db.update_player_fields("bo_buyer", gold=8000)
        ok, msg = await self.orders.cancel_order(stale_buyer, 2)
        self.assertTrue(ok, msg)
        self.assertIn("退还托管灵石：3,000", msg)
        self.assertEqual((await self._fresh("bo_buyer")).gold, 11000)
        self.assertEqual(stale_buyer.gold, 11000, "取消订单快照应使用事务内最新余额")

    # ===== 2. 灵兽觉醒快照与面板 =====

    async def test_pet_awaken_snapshot_and_synergy_panel(self):
        p = await self._mk_player("aw1", gold=0, items={"洗练石": 2})
        await self._mk_pet("aw1")
        stale = p  # 内存中 gold=0
        await self.db.update_player_fields("aw1", gold=100000)
        ok, msg = await self.pets.awaken_pet(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("aw1")
        self.assertEqual(fresh.gold, 80000)
        self.assertEqual(fresh.get_storage_ring_items(), {})
        self.assertEqual(stale.gold, 80000, "觉醒快照应使用事务内最新余额")
        self.assertEqual(await self.pets.get_awaken_level("aw1"), 1)

        await self.db.ext.set_system_config("pet_breed_aw1", "2")
        info = await self.pets.get_awaken_text(await self._fresh("aw1"))
        self.assertIn("1/5", info)
        self.assertIn("40,000", info)
        self.assertIn("繁育资质：2/5 阶", info)
        self.assertIn("全属性 +10%", info)
        self.assertIn("觉醒+繁育合计 +20%", info)

    # ===== 3. 心魔挑战战败惩罚 =====

    async def test_xinmo_penalty_uses_fresh_experience(self):
        await self._mk_player("xm_stale", exp=10000, level=5)
        stale = Player(user_id="xm_stale", user_name="xm_stale", gold=0, experience=100, level_index=5)
        stats = CombatStats(
            user_id="xm_stale", name="xm_stale", hp=5, max_hp=5, mp=100, max_mp=100,
            atk=1, defense=50, crit_rate=0, exp=10000, effects={}, element="水",
        )
        ok, msg = await self.xinmo.challenge(stale, stats)
        self.assertTrue(ok, msg[:80])
        self.assertIn("不敌心魔", msg)
        self.assertIn("-200", msg, "战败惩罚应基于 DB 最新修为 10000×2%")
        fresh = await self._fresh("xm_stale")
        self.assertEqual(fresh.experience, 9800)

    # ===== 4. 丹药图鉴分类完整 =====

    async def test_pill_codex_categories_cover_catalog(self):
        p = await self._mk_player("cx1")
        catalog = set(self.codex.catalog())
        self.assertTrue(catalog)
        data = await self.codex.view_data(p)
        cat_names = []
        for cat in data["categories"]:
            cat_names.extend(cat["names"])
        self.assertEqual(set(cat_names), catalog, "分类并集必须覆盖完整丹药目录")
        self.assertEqual(len(cat_names), len(catalog), "分类之间不应重复计数")
        names = [c["name"] for c in data["categories"]]
        self.assertIn("其他丹药", names)
        other = next(c for c in data["categories"] if c["name"] == "其他丹药")
        self.assertTrue(other["names"])
        text = self.codex.format_view(data)
        self.assertIn("其他丹药", text)
        self.assertIn(f"0/{len(catalog)}", text)

        sample = other["names"][0]
        self.assertTrue(await self.codex.record(p, sample))
        data2 = await self.codex.view_data(p)
        other2 = next(c for c in data2["categories"] if c["name"] == "其他丹药")
        self.assertIn(sample, other2["taken"])
        self.assertGreaterEqual(data2["pct"], 0)
        self.assertEqual(data2["total"], len(catalog))


if __name__ == "__main__":
    unittest.main()
