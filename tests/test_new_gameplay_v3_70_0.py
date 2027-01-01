# tests/test_new_gameplay_v3_70_0.py
"""v3.70.0 玩法深化与修正（第八批）：天灾/天魔/巢穴/宗门秘境事务化与调用方快照同步"""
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
CalamityManager = _imp("managers.calamity_manager").CalamityManager
DemonInvasionManager = _imp("managers.demon_invasion_manager").DemonInvasionManager
NestDefenseManager = _imp("managers.nest_defense_manager").NestDefenseManager
SectRaidManager = _imp("managers.sect_raid_manager").SectRaidManager


class NewGameplayV3700Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3700.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)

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

    # ===== 1. 魔潮开启：并发只成功一次，事务原子写入活动键 =====

    async def test_calamity_start_concurrent_single_activation(self):
        for i in range(4):
            await self._mk_player(f"c{i}", gold=0)
        mgr = CalamityManager(self.db)
        r1, r2 = await asyncio.gather(mgr.start_tide(), mgr.start_tide())
        self.assertEqual(sum(1 for ok, _ in (r1, r2) if ok), 1, "并发开启魔潮只能成功一次")
        self.assertEqual(await self.db.ext.get_system_config(mgr.KEY_ACTIVE), "1")
        self.assertEqual(await self.db.ext.get_system_config(mgr.KEY_PROGRESS), "0")
        self.assertGreater(int(await self.db.ext.get_system_config(mgr.KEY_TARGET)), 0)
        self.assertGreater(int(await self.db.ext.get_system_config(mgr.KEY_END)), int(time.time()))

    # ===== 2. 抵御魔潮：过期低余额快照不误拒，扣款/进度/贡献原子并同步调用方 =====

    async def test_calamity_resist_transactional_and_sync(self):
        await self._mk_player("cl1", gold=20000)
        mgr = CalamityManager(self.db)
        await self.db.ext.set_system_config(mgr.KEY_ACTIVE, "1")
        await self.db.ext.set_system_config(mgr.KEY_TARGET, "50000")
        await self.db.ext.set_system_config(mgr.KEY_PROGRESS, "0")
        await self.db.ext.set_system_config(mgr.KEY_END, str(int(time.time()) + 3600))

        stale = await self._fresh("cl1")
        stale.gold = 0
        ok, msg = await mgr.resist(stale, 5000)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("cl1")
        self.assertEqual(fresh.gold, 15000)
        self.assertEqual(stale.gold, 15000, "抵御魔潮后应同步调用方余额")
        self.assertEqual(await self.db.ext.get_system_config(mgr.KEY_PROGRESS), "5000")
        self.assertEqual(await self.db.ext.get_system_config("tide_contrib_cl1"), "5000")

        ok2, msg2 = await mgr.resist(stale, 50000)
        self.assertFalse(ok2)
        self.assertIn("灵石不足", msg2)
        self.assertEqual((await self._fresh("cl1")).gold, 15000, "余额不足不得扣款")
        self.assertEqual(await self.db.ext.get_system_config(mgr.KEY_PROGRESS), "5000")

    async def test_calamity_resist_requires_active(self):
        await self._mk_player("cl2", gold=10000)
        mgr = CalamityManager(self.db)
        ok, msg = await mgr.resist(await self._fresh("cl2"), 1000)
        self.assertFalse(ok)
        self.assertIn("没有魔潮", msg)
        self.assertEqual((await self._fresh("cl2")).gold, 10000)

    # ===== 3. 天魔入侵开启：并发只成功一次，事务原子写入 =====

    async def test_demon_start_invasion_concurrent_single(self):
        for i in range(10):
            await self._mk_player(f"d{i}", gold=0)
        mgr = DemonInvasionManager(self.db)
        r1, r2 = await asyncio.gather(mgr.start_invasion(), mgr.start_invasion())
        self.assertEqual(sum(1 for ok, _ in (r1, r2) if ok), 1, "并发开启天魔入侵只能成功一次")
        self.assertEqual(await self.db.ext.get_system_config("demon_invasion_active"), "1")
        raw_list = await self.db.ext.get_system_config("demon_invasion_list")
        self.assertEqual(len(json.loads(raw_list)), 1)
        self.assertGreater(int(await self.db.ext.get_system_config("demon_invasion_end_time")), int(time.time()))

    # ===== 4. 查验天魔成功：奖励/扣除落库后同步调用方灵石与储物戒 =====

    async def test_demon_catch_success_syncs_caller(self):
        await self._mk_player("hunter", gold=1000, exp=10000, hp=1000, items={"照妖镜": 1})
        await self._mk_player("demon", gold=0, exp=10000, hp=1000)
        await self.db.ext.set_system_config("demon_invasion_active", "1")
        await self.db.ext.set_system_config("demon_invasion_list", json.dumps(["demon"]))
        mgr = DemonInvasionManager(self.db)
        stale = await self._fresh("hunter")
        stale.gold = 0
        ok, msg = await mgr.catch_demon(stale, "demon", self.ring)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("hunter")
        self.assertEqual(fresh.gold, 31000)
        self.assertEqual(stale.gold, 31000, "捉拿天魔后应同步调用方余额")
        self.assertNotIn("照妖镜", json.loads(fresh.storage_ring_items))
        self.assertNotIn("照妖镜", json.loads(stale.storage_ring_items), "照妖镜消耗后应同步调用方储物戒")
        demon = await self._fresh("demon")
        self.assertEqual(demon.experience, 8000)
        self.assertEqual(await self.db.ext.get_system_config("demon_invasion_active"), "0")
        self.assertEqual(await self.db.ext.get_system_config("demon_invasion_list"), "[]")

    # ===== 5. 查验天魔失败：按 DB 最新气血减半并同步调用方气血/储物戒 =====

    async def test_demon_catch_wrong_target_syncs_hp_and_ring(self):
        await self._mk_player("hunter2", gold=500, exp=0, hp=1000, items={"照妖镜": 2})
        await self.db.ext.set_system_config("demon_invasion_active", "1")
        await self.db.ext.set_system_config("demon_invasion_list", json.dumps(["someone"]))
        mgr = DemonInvasionManager(self.db)
        stale = await self._fresh("hunter2")
        stale.hp = 50
        stale.gold = 0
        ok, msg = await mgr.catch_demon(stale, "innocent", self.ring)
        self.assertFalse(ok)
        self.assertIn("反噬", msg)
        fresh = await self._fresh("hunter2")
        self.assertEqual(fresh.hp, 500)
        self.assertEqual(stale.hp, 500, "反噬扣血后应同步调用方气血")
        self.assertEqual(stale.gold, 500, "反噬失败不得改动灵石并应同步余额")
        self.assertEqual(json.loads(stale.storage_ring_items).get("照妖镜"), 1)
        self.assertEqual(await self.db.ext.get_system_config("demon_invasion_active"), "1")
        self.assertEqual(json.loads(await self.db.ext.get_system_config("demon_invasion_list")), ["someone"])

    # ===== 6. 巢穴入侵开启：覆盖已结算终态并重置进度 =====

    async def test_nest_start_overwrites_closed_state_and_resets_progress(self):
        mgr = NestDefenseManager(self.db, None, self.ring)
        ok, _ = await mgr.start()
        self.assertTrue(ok)
        state = await mgr.get_state()
        state["open"] = False
        await self.db.ext.set_system_config(mgr.STATE_KEY, json.dumps(state, ensure_ascii=False))
        await self.db.ext.set_system_config(mgr.PROGRESS_KEY, "999")
        ok2, msg2 = await mgr.start()
        self.assertTrue(ok2, msg2)
        fresh_state = await mgr.get_state()
        self.assertNotEqual(fresh_state.get("open"), False)
        self.assertEqual(await self.db.ext.get_system_config(mgr.PROGRESS_KEY), "0")
        ok3, msg3 = await mgr.start()
        self.assertFalse(ok3)
        self.assertIn("已在进行", msg3)

    # ===== 7. 驰援巢穴达标：原子结算并同步调用方灵石/修为/储物戒 =====

    async def test_nest_contribute_victory_settles_atomic_and_sync(self):
        mgr = NestDefenseManager(self.db, None, self.ring)
        ok, _ = await mgr.start()
        self.assertTrue(ok)
        raw = await self.db.ext.get_system_config(mgr.STATE_KEY)
        state = json.loads(raw)
        state["target"] = 200
        await self.db.ext.set_system_config(mgr.STATE_KEY, json.dumps(state, ensure_ascii=False))
        await self._mk_player("ns1", gold=1000, exp=0, level=30)
        stale = await self._fresh("ns1")
        stale.gold = 0
        stale.experience = 0
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
                   lambda self, a, b: {"winner": "ns1", "rounds": 2, "damage_to_boss": 500}):
            ok, msg = await mgr.contribute(stale)
        self.assertTrue(ok, msg)
        self.assertIn("平定", msg)
        fresh = await self._fresh("ns1")
        self.assertEqual(fresh.gold, 1000 + 5000)
        self.assertEqual(fresh.experience, 8000)
        self.assertEqual(stale.gold, fresh.gold, "巢穴胜利后应同步调用方灵石")
        self.assertEqual(stale.experience, fresh.experience, "巢穴胜利后应同步调用方修为")
        self.assertEqual(json.loads(stale.storage_ring_items).get("洗练石"), 2, "Top1 洗练石应同步调用方储物戒")
        final_state = await mgr.get_state()
        self.assertFalse(final_state.get("open", True))
        self.assertIsNone(await self.db.ext.get_system_config(mgr.PROGRESS_KEY))

    # ===== 8. 宗门秘境召唤：真实宗门行资材条件扣除与状态/血量原子提交 =====

    async def test_sect_raid_summon_deducts_materials_atomic(self):
        await self.db.conn.execute(
            "INSERT INTO sects (sect_id, sect_name, sect_owner, sect_materials) VALUES (1, '青云宗', 'owner', 5000)"
        )
        await self.db.conn.commit()
        await self._mk_player("sr1")
        mgr = SectRaidManager(self.db, None, self.ring)
        sect = types.SimpleNamespace(sect_id=1, sect_materials=5000)
        ok, msg = await mgr.summon(await self._fresh("sr1"), sect)
        self.assertTrue(ok, msg)
        self.assertEqual(sect.sect_materials, 3000, "召唤后应同步调用方宗门资材")
        async with self.db.conn.execute("SELECT sect_materials FROM sects WHERE sect_id = 1") as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 3000)
        self.assertIsNotNone(await self.db.ext.get_system_config(mgr._active_key(1)))
        self.assertGreater(await self.db.ext.syscfg_get_number(mgr._hp_key(1)), 0)

        await self.db.conn.execute(
            "INSERT INTO sects (sect_id, sect_name, sect_owner, sect_materials) VALUES (2, '紫霞宗', 'owner2', 100)"
        )
        await self.db.conn.commit()
        poor = types.SimpleNamespace(sect_id=2, sect_materials=100)
        ok2, msg2 = await mgr.summon(await self._fresh("sr1"), poor)
        self.assertFalse(ok2)
        self.assertIn("资材不足", msg2)
        self.assertIsNone(await self.db.ext.get_system_config(mgr._active_key(2)))

    # ===== 9. 讨伐宗门妖王：扣血/记账/斩杀结算原子并同步调用方 =====

    async def test_sect_raid_challenge_settles_atomic_and_sync(self):
        await self.db.conn.execute(
            "INSERT INTO sects (sect_id, sect_name, sect_owner, sect_materials) VALUES (3, '天剑宗', 'owner3', 5000)"
        )
        await self.db.conn.commit()
        await self._mk_player("sr3", gold=1000, exp=0, level=30)
        await self.db.update_player_fields("sr3", sect_id=3)
        mgr = SectRaidManager(self.db, None, self.ring)
        sect = types.SimpleNamespace(sect_id=3, sect_materials=5000)
        ok, msg = await mgr.summon(await self._fresh("sr3"), sect)
        self.assertTrue(ok, msg)
        raw = await self.db.ext.get_system_config(mgr._active_key(3))
        state = json.loads(raw)
        state["max_hp"] = 200
        await self.db.ext.set_system_config(mgr._active_key(3), json.dumps(state, ensure_ascii=False))
        await self.db.ext.set_system_config(mgr._hp_key(3), "200")
        stale = await self._fresh("sr3")
        stale.gold = 0
        stale.experience = 0
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
                   lambda self, a, b: {"winner": "sr3", "rounds": 1, "damage_to_boss": 500}):
            ok, msg, killed = await mgr.challenge(stale, 3)
        self.assertTrue(ok, msg)
        self.assertTrue(killed)
        fresh = await self._fresh("sr3")
        self.assertEqual(fresh.gold, 1000 + 3000 + 5000)
        self.assertEqual(fresh.experience, 8000)
        self.assertEqual(stale.gold, fresh.gold, "斩杀妖王后应同步调用方灵石")
        self.assertEqual(stale.experience, fresh.experience, "斩杀妖王后应同步调用方修为")
        self.assertEqual(json.loads(stale.storage_ring_items).get("洗练石"), 2)
        self.assertIsNone(await mgr.get_active(3))
        self.assertIsNone(await self.db.ext.get_system_config(mgr._hp_key(3)))
        self.assertEqual(await self.db.ext.syscfg_get_number(mgr._dmg_prefix(3) + "sr3"), 0)
        self.assertEqual(await mgr._settle(3, state, "sr3"), "", "重复结算应被拒绝")
        self.assertEqual((await self._fresh("sr3")).gold, fresh.gold, "重复结算不得重复发奖")


if __name__ == "__main__":
    unittest.main()
