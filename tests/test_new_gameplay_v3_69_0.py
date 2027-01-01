# tests/test_new_gameplay_v3_69_0.py
"""v3.69.0 玩法深化与修正（第七批）：灵兽契约/喂养/探险事务化，除妖/镇妖塔快照同步"""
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
PetManager = _imp("managers.pet_manager").PetManager
HuntManager = _imp("managers.hunt_manager").HuntManager
TowerManager = _imp("managers.tower_manager").TowerManager


class NewGameplayV3690Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3690.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.pets = PetManager(self.db, self.ring)
        self.hunt = HuntManager(self.db, self.cm, self.ring)
        self.tower = TowerManager(self.db, self.cm, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, hp=1000, level=5, items=None):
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

    async def _mk_pet(self, uid, pet_name="火灵狐", level=5, exp=0):
        await self.db.conn.execute(
            "INSERT OR REPLACE INTO player_pets (user_id, pet_name, pet_type, level, exp) "
            "VALUES (?, ?, ?, ?, ?)",
            (uid, pet_name, pet_name, level, exp),
        )
        await self.db.conn.commit()

    # ===== 1. 灵兽契约：事务化占坑+扣款，过期低余额不误拒，同步调用方 =====

    async def test_adopt_pet_transactional_and_sync(self):
        await self._mk_player("p1", gold=150000)
        stale = await self._fresh("p1")
        stale.gold = 0
        ok, msg = await self.pets.adopt_pet(stale, "火灵狐")
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("p1")).gold, 50000)
        self.assertEqual(stale.gold, 50000, "契约灵兽后应同步调用方余额")
        self.assertIsNotNone(await self.pets.get_pet("p1"))

        ok2, msg2 = await self.pets.adopt_pet(stale, "冰晶兽")
        self.assertFalse(ok2)
        self.assertIn("已经契约", msg2)
        self.assertEqual((await self._fresh("p1")).gold, 50000, "重复契约不得扣款")

        # 余额不足：不应留下无主灵兽
        await self._mk_player("p2", gold=100)
        ok3, _ = await self.pets.adopt_pet(await self._fresh("p2"), "冰晶兽")
        self.assertFalse(ok3)
        self.assertIsNone(await self.pets.get_pet("p2"))
        self.assertEqual((await self._fresh("p2")).gold, 100)

    # ===== 2. 灵兽喂养：过期低余额/低修为不误拒 =====

    async def test_feed_pet_uses_latest_gold_and_exp(self):
        await self._mk_player("f1", gold=20000, exp=10000)
        await self._mk_pet("f1", level=10)
        stale = await self._fresh("f1")
        stale.gold = 0
        stale.experience = 0
        ok, msg = await self.pets.feed_pet(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("f1")
        self.assertEqual(fresh.gold, 10000)
        self.assertEqual(fresh.experience, 5000)
        self.assertEqual(stale.gold, 10000, "喂养后应同步调用方余额")
        self.assertEqual(stale.experience, 5000)

    # ===== 3. 灵兽探险：事务内消费状态并同步调用方；并发只发一次 =====

    async def test_expedition_atomic_collect_and_sync(self):
        await self._mk_player("e1", gold=1000, exp=0)
        await self._mk_pet("e1", level=5, exp=100)
        stale = await self._fresh("e1")
        stale.gold = 0
        stale.experience = 0
        ok, msg = await self.pets.start_expedition(stale, "灵矿深处")
        self.assertTrue(ok, msg)
        ok2, _ = await self.pets.start_expedition(stale, "灵矿深处")
        self.assertFalse(ok2)

        raw = await self.db.ext.get_system_config(self.pets._exp_key("e1"))
        state = json.loads(raw)
        state["end_ts"] = int(time.time()) - 1
        await self.db.ext.set_system_config(self.pets._exp_key("e1"), json.dumps(state))

        r1, r2 = await asyncio.gather(
            self.pets.collect_expedition(stale),
            self.pets.collect_expedition(stale),
        )
        ok_count = sum(1 for ok, _ in (r1, r2) if ok)
        self.assertEqual(ok_count, 1, "并发收取探险成果只能成功一次")
        fresh = await self._fresh("e1")
        self.assertGreater(fresh.gold, 1000)
        self.assertGreater(fresh.experience, 0)
        self.assertEqual(stale.gold, fresh.gold, "收取探险后应同步调用方灵石")
        self.assertEqual(stale.experience, fresh.experience, "收取探险后应同步调用方修为")
        self.assertIsNone(await self.pets.get_expedition("e1"))
        pet = await self.pets.get_pet("e1")
        self.assertGreater(pet["exp"], 0)
        ok3, _ = await self.pets.collect_expedition(stale)
        self.assertFalse(ok3)

    # ===== 4. 除妖图鉴奖励：事务认领+发奖并同步 =====

    async def test_hunt_bestiary_claim_atomic_and_sync(self):
        await self._mk_player("h1", gold=1000)
        stale = await self._fresh("h1")
        stale.gold = 0
        await self.db.ext.set_system_config(
            f"bestiary_h1", json.dumps(list(HuntManager.BODIES), ensure_ascii=False)
        )
        msg = await self.hunt.maybe_claim_bestiary(stale)
        self.assertIn("图鉴集齐", msg)
        fresh = await self._fresh("h1")
        self.assertEqual(fresh.gold, 1000 + HuntManager.BESTIARY_REWARD)
        self.assertEqual(stale.gold, fresh.gold, "图鉴奖励领取后应同步调用方余额")
        msg2 = await self.hunt.maybe_claim_bestiary(stale)
        self.assertIn("已领取", msg2)
        self.assertEqual((await self._fresh("h1")).gold, fresh.gold, "图鉴奖励不可重复领取")

    # ===== 5. 除妖战败：按 DB 最新气血扣减，不被过期气血快照放大伤害 =====

    async def test_hunt_loss_uses_fresh_hp_and_syncs(self):
        await self._mk_player("h2", gold=0, exp=100000, hp=900, level=10)
        stale = await self._fresh("h2")
        stale.hp = 30  # 过期低气血快照
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
                   lambda self, a, b: {"winner": "hunt", "rounds": 1, "damage_to_boss": 0}):
            ok, msg, win = await self.hunt.hunt(stale)
        self.assertTrue(ok)
        self.assertFalse(win)
        fresh = await self._fresh("h2")
        self.assertEqual(fresh.hp, 300, "战败应按 DB 最新气血 900/3 扣减")
        self.assertEqual(stale.hp, 300, "战败后应同步调用方气血")
        self.assertIn("300", msg)
        self.assertEqual(stale.experience, fresh.experience)

    # ===== 6. 镇妖塔扫荡：同步调用方灵石/修为 =====

    async def test_tower_sweep_syncs_caller(self):
        await self._mk_player("t1", gold=0, exp=0)
        stale = await self._fresh("t1")
        stale.gold = 0
        stale.experience = 0
        await self.db.ext.set_system_config("tower_best_t1", "1")
        ok, msg = await self.tower.sweep(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("t1")
        self.assertEqual(fresh.gold, 96)   # (150+10)*0.6
        self.assertEqual(fresh.experience, 192)  # (300+20)*0.6
        self.assertEqual(stale.gold, 96, "扫荡后应同步调用方灵石")
        self.assertEqual(stale.experience, 192, "扫荡后应同步调用方修为")


if __name__ == "__main__":
    unittest.main()
