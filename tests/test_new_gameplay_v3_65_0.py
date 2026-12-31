# tests/test_new_gameplay_v3_65_0.py
"""v3.65.0 玩法深化与修正（第三批）：旧玩法快照修复与云游商人真实物品"""
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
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
SectManager = _imp("managers.sect_manager").SectManager
SectIndustryManager = _imp("managers.sect_industry_manager").SectIndustryManager
RootGradeManager = _imp("managers.root_grade_manager").RootGradeManager
PetManager = _imp("managers.pet_manager").PetManager
MarriageManager = _imp("managers.marriage_manager").MarriageManager
BlessedLandManager = _imp("managers.blessed_land_manager").BlessedLandManager
AscensionProjectManager = _imp("managers.ascension_project_manager").AscensionProjectManager
SpiritEyeManager = _imp("managers.spirit_eye_manager").SpiritEyeManager
StrongholdManager = _imp("managers.stronghold_manager").StrongholdManager
WanderMerchantManager = _imp("managers.wander_merchant_manager").WanderMerchantManager


class NewGameplayV3650Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3650.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        await self.db.ensure_performance_indexes()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.sect_mgr = SectManager(self.db)
        self.industry = SectIndustryManager(self.db)
        self.root = RootGradeManager(self.db)
        self.pets = PetManager(self.db, self.ring)
        self.marriage = MarriageManager(self.db, self.ring)
        self.blessed = BlessedLandManager(self.db)
        self.ascension = AscensionProjectManager(self.db)
        self.eyes = SpiritEyeManager(self.db)
        self.stronghold = StrongholdManager(self.db)
        self.merchant = WanderMerchantManager(self.db, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, items=None, sect_id=0, sect_position=4, level=0):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000, sect_id=sect_id, sect_position=sect_position,
        )
        p.atk = 100
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_sect(self, name, owner, funds=5000):
        cur = await self.db.conn.execute(
            "INSERT INTO sects (sect_name, sect_owner, sect_scale, sect_used_stone, "
            "sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level, buildings) "
            "VALUES (?, ?, 100, ?, 0, 100, '0', '0', 0, '{}')",
            (name, owner, funds),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    async def _mk_pet(self, uid, pet_name="火灵狐", pet_type="火灵狐", level=10):
        await self.db.conn.execute(
            "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) VALUES (?, ?, ?, ?, 0)",
            (uid, pet_name, pet_type, level),
        )
        await self.db.conn.commit()

    # ===== 1. 宗门捐献 / 宗门产业投资快照 =====

    async def test_sect_donate_and_industry_invest_snapshots(self):
        sid = await self._mk_sect("青云宗", "sd1")
        p = await self._mk_player("sd1", gold=3000, sect_id=sid, sect_position=0)
        await self.db.update_player_fields("sd1", gold=10000)
        ok, msg = await self.sect_mgr.donate_to_sect("sd1", 2000)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("sd1")
        self.assertEqual(fresh.gold, 8000)
        self.assertEqual(fresh.sect_contribution, 2000)
        self.assertIn("2000", msg)

        await self.db.update_player_fields("sd1", gold=50000)
        stale = p  # 内存 gold 仍为 3000
        ok, msg = await self.industry.invest(stale, "灵矿场", 10000)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("sd1")).gold, 40000)
        self.assertEqual(stale.gold, 40000, "产业投资快照应使用事务内最新余额")
        raw = await self.db.ext.get_system_config(f"sect_industry_{sid}")
        self.assertEqual(json.loads(raw).get("灵矿场"), 1)

    # ===== 2. 灵根洗髓 / 灵兽喂养 / 解除结契快照 =====

    async def test_root_pet_feed_and_divorce_snapshots(self):
        await self._mk_player("rg1", gold=60000)
        await self.db.update_player_fields("rg1", gold=100000)
        stale_root = await self._fresh("rg1")
        # 让内存对象回到旧值（60000），DB 保持 100000
        stale_root.gold = 60000
        ok, msg = await self.root.upgrade(stale_root)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("rg1")).gold, 50000)
        self.assertEqual(stale_root.gold, 50000, "洗髓快照应使用事务内最新余额")

        await self._mk_player("pf1", gold=20000, exp=10000)
        await self._mk_pet("pf1", level=10)
        stale_pet = await self._fresh("pf1")
        await self.db.update_player_fields("pf1", gold=50000, experience=30000)
        ok, msg = await self.pets.feed_pet(stale_pet)
        self.assertTrue(ok, msg)
        fresh_pet = await self._fresh("pf1")
        self.assertEqual(fresh_pet.gold, 40000)
        self.assertEqual(fresh_pet.experience, 25000)
        self.assertEqual(stale_pet.gold, 40000, "喂养快照应使用事务内最新余额")
        self.assertEqual(stale_pet.experience, 25000, "喂养快照应使用事务内最新修为")

        await self._mk_player("dv1", gold=20000)
        await self._mk_player("dv2", gold=0)
        now = int(time.time())
        for uid, partner in (("dv1", "dv2"), ("dv2", "dv1")):
            await self.db.ext.set_system_config(
                f"marriage_{uid}",
                json.dumps({"partner_id": partner, "since": now, "bond": 10}, ensure_ascii=False),
            )
        stale_m = await self._fresh("dv1")
        await self.db.update_player_fields("dv1", gold=50000)
        ok, msg = await self.marriage.divorce(stale_m)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("dv1")).gold, 40000)
        self.assertEqual(stale_m.gold, 40000, "解除结契快照应使用事务内最新余额")
        self.assertIsNone(await self.db.ext.get_system_config("marriage_dv2"))

    # ===== 3. 洞天 / 登仙台快照 =====

    async def test_blessed_land_and_ascension_snapshots(self):
        await self._mk_player("bl1", gold=20000)
        stale = await self._fresh("bl1")
        await self.db.update_player_fields("bl1", gold=50000)
        ok, msg = await self.blessed.purchase_blessed_land(stale, 1)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("bl1")).gold, 40000)
        self.assertEqual(stale.gold, 40000, "购买洞天快照应使用事务内最新余额")

        await self.db.update_player_fields("bl1", gold=100000)
        stale.gold = 40000  # 内存仍为旧值
        ok, msg = await self.blessed.buy_furniture(stale, "聚灵蒲团")
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("bl1")).gold, 80000)
        self.assertEqual(stale.gold, 80000, "装修快照应使用事务内最新余额")

        await self.db.conn.execute("UPDATE blessed_lands SET level = 5 WHERE user_id = 'bl1'")
        await self.db.update_player_fields("bl1", gold=40000)
        stale.gold = 50000  # 内存旧值高于 DB，旧实现会按 50000 扣出错误结果
        ok, msg = await self.blessed.advance_blessed_land(stale, 2)
        self.assertTrue(ok, msg)
        fresh_bl = await self._fresh("bl1")
        self.assertEqual(fresh_bl.gold, 31000)  # 40000 - 30000*0.3
        self.assertEqual(stale.gold, fresh_bl.gold, "洞天进阶快照应使用事务内最新余额")

        await self._mk_player("as1", gold=10000)
        stale_as = await self._fresh("as1")
        await self.db.update_player_fields("as1", gold=50000)
        ok, msg = await self.ascension.donate(stale_as, 1000)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("as1")).gold, 49000)
        self.assertEqual(stale_as.gold, 49000, "登仙台捐献快照应使用事务内最新余额")
        self.assertEqual(await self.db.ext.syscfg_get_number("ascension_funds"), 1000)

        # 余额不足分支也应返回最新余额
        await self.db.update_player_fields("as1", gold=100)
        stale_as.gold = 50000
        ok, msg = await self.ascension.donate(stale_as, 1000)
        self.assertFalse(ok)
        self.assertIn("100", msg)

    # ===== 4. 灵眼 / 灵脉战快照 =====

    async def test_spirit_eye_and_stronghold_snapshots(self):
        await self._mk_player("se1", exp=0)
        ok, _ = await self.eyes.spawn_spirit_eye()
        self.assertTrue(ok)
        async with self.db.conn.execute(
            "SELECT eye_id, exp_per_hour FROM spirit_eyes LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        eye_id, hourly = int(row[0]), int(row[1])
        ok, msg = await self.eyes.claim_spirit_eye(await self._fresh("se1"), eye_id)
        self.assertTrue(ok, msg)
        await self.db.conn.execute(
            "UPDATE spirit_eyes SET last_collect_time = ? WHERE eye_id = ?",
            (int(time.time()) - 7200, eye_id),
        )
        await self.db.update_player_fields("se1", experience=10000)
        stale_eye = await self._fresh("se1")
        stale_eye.experience = 0
        ok, msg = await self.eyes.collect_spirit_eye(stale_eye)
        self.assertTrue(ok, msg)
        fresh_eye = await self._fresh("se1")
        self.assertEqual(fresh_eye.experience, 10000 + hourly * 2)
        self.assertEqual(stale_eye.experience, fresh_eye.experience, "灵眼收取快照应使用最新修为")

        sid = await self._mk_sect("天剑门", "st1")
        await self._mk_player("st1", gold=50000, sect_id=sid, sect_position=0)
        stale_sh = await self._fresh("st1")
        await self.db.update_player_fields("st1", gold=100000)
        ok, msg = await self.stronghold.attack(stale_sh, 1, 10000)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("st1")).gold, 90000)
        self.assertEqual(stale_sh.gold, 90000, "灵脉战快照应使用事务内最新余额")

    # ===== 5. 云游商人真实物品池与快照 =====

    async def test_wander_merchant_real_pool_and_snapshot(self):
        real_names = set()
        for attr in ("items_data", "weapons_data", "techniques_data",
                     "pills_data", "exp_pills_data", "utility_pills_data"):
            data = getattr(self.cm, attr, None)
            if isinstance(data, dict):
                real_names.update(data.keys())
        for name, _base, _kind in WanderMerchantManager.POOL:
            self.assertIn(name, real_names, f"云游商人货品 {name} 必须是真实配置物品")
        pool_names = {n for n, _b, _k in WanderMerchantManager.POOL}
        self.assertNotIn("灵草", pool_names)
        self.assertNotIn("血灵草", pool_names)

        await self._mk_player("wm1", gold=5000)
        stale = await self._fresh("wm1")
        await self.db.update_player_fields("wm1", gold=10000)
        goods = [{
            "idx": 1, "name": "护体符", "type": "item", "base": 8000,
            "price": 1000, "discount": 0.5,
        }]
        with patch.object(WanderMerchantManager, "_goods", return_value=goods):
            ok, msg = await self.merchant.buy(stale, 1)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("wm1")).gold, 9000)
        self.assertEqual(stale.gold, 9000, "云游购买快照应使用最新余额")
        self.assertEqual((await self._fresh("wm1")).get_storage_ring_items(), {"护体符": 1})


if __name__ == "__main__":
    unittest.main()
