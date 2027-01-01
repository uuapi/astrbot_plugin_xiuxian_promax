# tests/test_new_gameplay_v3_72_0.py
"""v3.72.0 玩法深化与修正（第十批）：炼丹/炼器/丹药合成/生活职业事务与快照同步"""
import json
import os
import sys
import tempfile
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
AlchemyManager = _imp("managers.alchemy_manager").AlchemyManager
ForgeManager = _imp("managers.forge_manager").ForgeManager
PillSynthManager = _imp("managers.pill_synth_manager").PillSynthManager
LifeSkillManager = _imp("managers.life_skill_manager").LifeSkillManager


class NewGameplayV3720Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3720.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.alchemy = AlchemyManager(self.db, self.cm, self.ring)
        self.forge = ForgeManager(self.db, self.cm, self.ring)
        self.synth = PillSynthManager(self.db, None)
        self.life = LifeSkillManager(self.db, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, hp=1000, level=5, items=None,
                         pills=None, life_skill=""):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=hp, life_skill=life_skill,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory(pills or {})
        await self.db.create_player(p)
        if life_skill:
            await self.db.update_player_fields(uid, life_skill=life_skill)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 丹炉升级：过期低余额不误拒/余额不足不扣款，并同步调用方 =====

    async def test_upgrade_furnace_syncs_caller_gold(self):
        await self._mk_player("a1", gold=50000)
        stale = await self._fresh("a1")
        stale.gold = 0
        ok, msg = await self.alchemy.upgrade_furnace(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("a1")
        self.assertEqual(fresh.gold, 30000)
        self.assertEqual(stale.gold, 30000, "升级丹炉后应同步调用方最新余额")
        self.assertEqual(json.loads(stale.permanent_bonus).get("alchemy_furnace"), 1)
        self.assertEqual(self.alchemy.get_furnace_level(fresh), 1)

        await self._mk_player("a2", gold=100)
        stale2 = await self._fresh("a2")
        stale2.gold = 999999
        ok2, msg2 = await self.alchemy.upgrade_furnace(stale2)
        self.assertFalse(ok2)
        self.assertIn("灵石不足", msg2)
        self.assertEqual((await self._fresh("a2")).gold, 100, "余额不足不得扣款")

    # ===== 2. 炼丹火候：材料不足回滚保留火候，开炉成功后才消费 =====

    async def test_craft_pill_preserves_fire_state_on_insufficient_then_consumes(self):
        await self._mk_player("a3", gold=0, level=0)
        ok, msg = await self.alchemy.start_fire_control("a3", 1, "炼气丹")
        self.assertTrue(ok, msg)
        ok_choice, msg_choice = await self.alchemy.set_fire_choice("a3", "1")
        self.assertTrue(ok_choice, msg_choice)

        ok2, msg2, data2 = await self.alchemy.craft_pill("a3", 1)
        self.assertFalse(ok2)
        self.assertIn("材料不足", msg2)
        self.assertIsNone(data2)
        state = await self.alchemy.peek_fire_state("a3")
        self.assertIsNotNone(state, "材料不足导致炼制回滚时不得吞掉火候状态")
        self.assertEqual(state.get("choice"), "1")

        await self.db.update_player_fields("a3", gold=1000)
        with patch(f"{PKG}.managers.alchemy_manager.random.randint", return_value=1):
            ok3, msg3, data3 = await self.alchemy.craft_pill("a3", 1)
        self.assertTrue(ok3, msg3)
        self.assertTrue(data3 and data3.get("success"))
        fresh = await self._fresh("a3")
        self.assertEqual(fresh.gold, 900)
        self.assertGreaterEqual(fresh.get_pills_inventory().get("炼气丹", 0), 3)
        self.assertIsNone(await self.alchemy.peek_fire_state("a3"), "开炉后火候状态应被消费")

    # ===== 3. 炼器强化：按最新余额扣款并同步调用方灵石/储物戒/永久加成 =====

    async def test_forge_enhance_syncs_caller_snapshot(self):
        await self._mk_player("f1", gold=20000, items={"强化石": 100})
        stale = await self._fresh("f1")
        stale.gold = 0
        with patch(f"{PKG}.managers.forge_manager.random.random", return_value=0.0):
            ok, msg = await self.forge.enhance_equipment(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("f1")
        self.assertEqual(fresh.gold, 10000)
        self.assertEqual(stale.gold, 10000, "强化后应同步调用方最新余额")
        self.assertEqual(json.loads(stale.permanent_bonus).get("forge_level"), 1)
        self.assertEqual(json.loads(fresh.storage_ring_items).get("强化石"), 90)
        self.assertEqual(json.loads(stale.storage_ring_items).get("强化石"), 90, "强化后应同步调用方储物戒")

        await self._mk_player("f2", gold=100, items={"强化石": 100})
        stale2 = await self._fresh("f2")
        stale2.gold = 999999
        ok2, msg2 = await self.forge.enhance_equipment(stale2)
        self.assertFalse(ok2)
        self.assertIn("灵石不足", msg2)
        self.assertEqual((await self._fresh("f2")).gold, 100, "余额不足不得扣款")

    # ===== 4. 丹药合成：同步调用方最新余额与丹药背包 =====

    async def test_pill_synth_syncs_caller_gold_and_inventory(self):
        await self._mk_player("s1", gold=5000, pills={"炼气丹": 3})
        stale = await self._fresh("s1")
        stale.gold = 0
        stale.set_pills_inventory({})
        ok, msg = await self.synth.synth(stale, "聚灵丹")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("s1")
        self.assertEqual(fresh.gold, 4000)
        self.assertEqual(stale.gold, 4000, "合成后应同步调用方最新余额")
        self.assertEqual(stale.get_pills_inventory().get("聚灵丹"), 1)
        self.assertNotIn("炼气丹", stale.get_pills_inventory())

    # ===== 5. 生活职业：选择/改换同步最新余额，按 DB 最新职业校验制符 =====

    async def test_life_skill_choose_syncs_caller_gold(self):
        await self._mk_player("l1", gold=15000)
        stale = await self._fresh("l1")
        stale.gold = 0
        ok, msg = await self.life.choose_skill(stale, "炼器师")
        self.assertTrue(ok, msg)
        self.assertEqual(stale.gold, 15000, "免费选择职业后应同步调用方余额")
        self.assertEqual(stale.life_skill, "炼器师")

        stale.gold = 0
        ok2, msg2 = await self.life.choose_skill(stale, "符箓师")
        self.assertTrue(ok2, msg2)
        fresh = await self._fresh("l1")
        self.assertEqual(fresh.gold, 5000)
        self.assertEqual(stale.gold, 5000, "改换职业后应同步调用方最新余额")
        self.assertEqual(stale.life_skill, "符箓师")

        await self._mk_player("l2", gold=100, life_skill="炼器师")
        stale2 = await self._fresh("l2")
        stale2.gold = 999999
        ok3, msg3 = await self.life.choose_skill(stale2, "符箓师")
        self.assertFalse(ok3)
        self.assertIn("改换职业需要", msg3)
        self.assertEqual((await self._fresh("l2")).gold, 100, "余额不足不得扣款")
        self.assertEqual((await self._fresh("l2")).life_skill, "炼器师")

    async def test_daily_talisman_transactional_and_uses_fresh_skill(self):
        await self._mk_player("l3", life_skill="符箓师")
        stale = await self._fresh("l3")
        stale.life_skill = ""
        ok, msg = await self.life.daily_talisman(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("l3")
        self.assertEqual(json.loads(fresh.storage_ring_items).get("引雷符"), 1)
        self.assertEqual(json.loads(stale.storage_ring_items).get("引雷符"), 1, "制符后应同步调用方储物戒")
        ok2, msg2 = await self.life.daily_talisman(stale)
        self.assertFalse(ok2)
        self.assertIn("今日", msg2)
        self.assertEqual(json.loads((await self._fresh("l3")).storage_ring_items).get("引雷符"), 1)

        await self._mk_player("l4", life_skill="炼器师")
        stale2 = await self._fresh("l4")
        stale2.life_skill = "符箓师"
        ok3, msg3 = await self.life.daily_talisman(stale2)
        self.assertFalse(ok3)
        self.assertIn("符箓师", msg3)
        self.assertEqual((await self._fresh("l4")).get_storage_ring_items(), {}, "非符箓师不得获得引雷符")


if __name__ == "__main__":
    unittest.main()
