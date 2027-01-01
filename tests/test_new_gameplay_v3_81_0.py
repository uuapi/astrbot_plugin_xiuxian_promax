# tests/test_new_gameplay_v3_81_0.py
"""v3.81.0 玩法深化与修正（第十九批）：肉鸽秘境/组队秘境/灵茶会/结义副本事务与快照同步"""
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
RoguelikeRiftManager = _imp("managers.roguelike_rift_manager").RoguelikeRiftManager
TeamRiftManager = _imp("managers.team_rift_manager").TeamRiftManager
TeaPartyManager = _imp("managers.tea_party_manager").TeaPartyManager
BrotherhoodRaidManager = _imp("managers.brotherhood_raid_manager").BrotherhoodRaidManager


class NewGameplayV3810Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3810.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.rogue = RoguelikeRiftManager(self.db)
        self.team = TeamRiftManager(self.db, self.cm, self.ring)
        self.tea = TeaPartyManager(self.db)
        self.raid = BrotherhoodRaidManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, level=0, gold=0, exp=0, items=None):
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

    async def _set_run(self, uid, run):
        await self.db.ext.set_system_config(
            f"roguelike_run_{uid}", json.dumps(run, ensure_ascii=False)
        )

    # ===== 1. 肉鸽秘境：结算后调用方快照同步最新余额/修为/储物戒 =====

    async def test_roguelike_clear_syncs_caller_snapshot(self):
        p = await self._mk_player("rg_clear", gold=0, exp=0)
        await self._set_run("rg_clear", {
            "floor": 5, "max_floor": 5, "hp": 50, "max_hp": 100, "score": 40,
            "loot": {"exp": 500, "gold": 300, "items": {"洗练石": 1}},
            "options": [
                {"key": "insight", "name": "古碑参悟", "desc": "安全", "risk": "低"},
                {"key": "spring", "name": "灵泉洗涤", "desc": "安全", "risk": "低"},
                {"key": "chest", "name": "遗宝秘匣", "desc": "中", "risk": "中"},
            ],
            "day": time.strftime("%Y%m%d"), "created": 0,
        })
        p.gold = 0
        p.experience = 0
        p.set_storage_ring_items({})
        ok, msg = await self.rogue.choose(p, 1)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("rg_clear")
        self.assertEqual(fresh.experience, 8500)
        self.assertEqual(fresh.gold, 4050)
        self.assertEqual(p.gold, fresh.gold, "通关结算后应同步调用方最新灵石")
        self.assertEqual(p.experience, fresh.experience, "通关结算后应同步调用方最新修为")
        self.assertEqual(p.get_storage_ring_items(), fresh.get_storage_ring_items(),
                         "通关结算后应同步调用方储物戒")

    async def test_roguelike_abandon_syncs_caller_snapshot(self):
        p = await self._mk_player("rg_ab", gold=0, exp=0)
        await self._set_run("rg_ab", {
            "floor": 2, "max_floor": 5, "hp": 80, "max_hp": 100, "score": 10,
            "loot": {"exp": 100, "gold": 50, "items": {"强化石": 1}},
            "options": [
                {"key": "insight", "name": "古碑参悟", "desc": "低", "risk": "低"},
                {"key": "spring", "name": "灵泉洗涤", "desc": "低", "risk": "低"},
                {"key": "chest", "name": "遗宝秘匣", "desc": "中", "risk": "中"},
            ],
            "day": time.strftime("%Y%m%d"), "created": 0,
        })
        p.gold = 0
        p.experience = 0
        p.set_storage_ring_items({})
        ok, msg = await self.rogue.abandon(p)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("rg_ab")
        self.assertEqual(fresh.experience, 1100)
        self.assertEqual(fresh.gold, 550)
        self.assertEqual(p.gold, 550, "放弃结算后应同步调用方最新灵石")
        self.assertEqual(p.experience, 1100, "放弃结算后应同步调用方最新修为")
        self.assertEqual(p.get_storage_ring_items(), {"强化石": 1})

    async def test_roguelike_stale_cross_day_run_rejected_and_cleared(self):
        p = await self._mk_player("rg_old", gold=0, exp=0)
        stale_run = {
            "floor": 3, "max_floor": 5, "hp": 40, "max_hp": 100, "score": 30,
            "loot": {"exp": 100, "gold": 50, "items": {"强化石": 1}},
            "options": [
                {"key": "insight", "name": "古碑参悟", "desc": "安全", "risk": "低"},
                {"key": "spring", "name": "灵泉洗涤", "desc": "安全", "risk": "低"},
                {"key": "chest", "name": "遗宝秘匣", "desc": "中", "risk": "中"},
            ],
            "day": "20000101", "created": 0,
        }
        await self._set_run("rg_old", stale_run)
        ok, msg = await self.rogue.choose(p, 1)
        self.assertFalse(ok)
        self.assertIn("过期", msg)
        self.assertIsNone(await self.rogue.get_run("rg_old"))
        self.assertEqual((await self._fresh("rg_old")).gold, 0, "过期秘境不得发放奖励")

        await self._set_run("rg_old", stale_run)
        ok, msg = await self.rogue.abandon(p)
        self.assertFalse(ok)
        self.assertIn("过期", msg)
        self.assertIsNone(await self.rogue.get_run("rg_old"))
        self.assertEqual((await self._fresh("rg_old")).gold, 0)

        # 跨日清理不消耗今日次数，可重新开始
        ok, msg = await self.rogue.start_run(p)
        self.assertTrue(ok, msg)
        self.assertEqual((await self.rogue.get_run("rg_old"))["day"], time.strftime("%Y%m%d"))

    # ===== 2. 灵茶会：开席后举办者调用方快照同步最终余额/修为/储物戒 =====

    async def test_tea_party_start_syncs_host_snapshot(self):
        host = await self._mk_player("tp_host", gold=10000)
        guest = await self._mk_player("tp_guest", gold=0)
        ok, msg = await self.tea.host("g_sync", host, "灵芽茶")
        self.assertTrue(ok, msg)
        ok, msg = await self.tea.join("g_sync", guest)
        self.assertTrue(ok, msg)
        host.gold = 0
        host.experience = 0
        host.set_storage_ring_items({})
        ok, msg = await self.tea.start("g_sync", host)
        self.assertTrue(ok, msg)
        fresh_host = await self._fresh("tp_host")
        fresh_guest = await self._fresh("tp_guest")
        # 2 人灵芽茶：灵石 (500+200*2)*1.5=1350；修为 (1000+400*2)*1.5=2700
        self.assertEqual(fresh_host.gold, 10000 - 4000 + 1350)
        self.assertEqual(fresh_host.experience, 2700)
        self.assertEqual(host.gold, fresh_host.gold, "开席后应同步举办者最新灵石")
        self.assertEqual(host.experience, fresh_host.experience, "开席后应同步举办者最新修为")
        self.assertEqual(host.get_storage_ring_items(), fresh_host.get_storage_ring_items())
        self.assertEqual(fresh_guest.gold, 1350)
        self.assertEqual(fresh_guest.experience, 2700)

    # ===== 3. 组队秘境：移除过期境界预检，通关后同步队长快照 =====

    async def test_team_rift_uses_db_level_and_syncs_leader_snapshot(self):
        high = await self._mk_player("tr_hi", level=5)
        high.level_index = 0  # 过期快照不应拦截 DB 已满足境界的创建
        ok, msg = await self.team.create_team(high, 2)
        self.assertTrue(ok, msg)
        tid = await self.db.ext.get_system_config("team_rift_of_tr_hi")
        self.assertTrue(tid)

        low = await self._mk_player("tr_lo", level=0)
        low.level_index = 5  # 过期快照虚高不得放行
        ok, msg = await self.team.create_team(low, 2)
        self.assertFalse(ok)
        self.assertIn("境界不足", msg)

        p2 = await self._mk_player("tr_p2", level=5)
        ok, msg = await self.team.join_team(p2, tid)
        self.assertTrue(ok, msg)
        high.gold = 0
        high.experience = 0
        high.set_storage_ring_items({})
        high.set_pills_inventory({})
        with patch.object(TeamRiftManager, "_roll_pill", return_value=("聚灵丹", 1)), \
                patch.object(TeamRiftManager, "_roll_drop", return_value=("强化石", 2)):
            ok, msg = await self.team.start_team(high)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("tr_hi")
        self.assertGreater(fresh.gold, 0)
        self.assertGreater(fresh.experience, 0)
        self.assertEqual(high.gold, fresh.gold, "通关后应同步队长最新灵石")
        self.assertEqual(high.experience, fresh.experience, "通关后应同步队长最新修为")
        self.assertEqual(high.get_storage_ring_items(), fresh.get_storage_ring_items())
        self.assertEqual(high.get_pills_inventory(), fresh.get_pills_inventory())

    # ===== 4. 结义副本：领奖/兑换后按 DB 最新值同步调用方 =====

    async def test_brotherhood_raid_claim_and_exchange_sync_caller(self):
        p = await self._mk_player("br_r1", gold=0, exp=0)
        await self._mk_player("br_r2", gold=0, exp=0)
        await self.db.ext.set_system_config("brotherhood_of_br_r1", "bh1")
        await self.db.ext.set_system_config(
            "brotherhood_data_bh1",
            json.dumps({
                "name": "桃源义盟",
                "members": {"br_r1": {"name": "br_r1"}, "br_r2": {"name": "br_r2"}},
                "yixi": 0,
            }, ensure_ascii=False),
        )
        raid_state = {
            "week": time.strftime("%Y-W%W"),
            "boss_name": "义盟妖王·Lv.1",
            "level": 1,
            "max_hp": 10000,
            "hp": 0,
            "participants": {"br_r1": {"name": "br_r1", "damage": 500, "attacks": 1}},
            "claimed": {},
            "status": "defeated",
            "created": 0,
            "defeated_at": 0,
        }
        await self.db.ext.set_system_config(
            "brotherhood_raid_bh1", json.dumps(raid_state, ensure_ascii=False)
        )
        p.gold = 0
        p.experience = 0
        p.set_storage_ring_items({})
        ok, msg = await self.raid.claim(p)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("br_r1")
        self.assertEqual(fresh.gold, 5000)
        self.assertEqual(fresh.experience, 8000)
        self.assertEqual(p.gold, fresh.gold, "领奖后应同步调用方最新灵石")
        self.assertEqual(p.experience, fresh.experience, "领奖后应同步调用方最新修为")
        self.assertEqual(p.get_storage_ring_items(), fresh.get_storage_ring_items())

        await self.db.ext.set_system_config("brotherhood_raid_token_br_r1", "6")
        p.set_storage_ring_items({})
        ok, msg = await self.raid.exchange(p, "洗练石")
        self.assertTrue(ok, msg)
        fresh2 = await self._fresh("br_r1")
        self.assertEqual(fresh2.get_storage_ring_items().get("洗练石"), 2)
        self.assertEqual(p.get_storage_ring_items(), fresh2.get_storage_ring_items(),
                         "兑换后应同步调用方储物戒")
        self.assertEqual(await self.db.ext.get_system_config("brotherhood_raid_token_br_r1"), "0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
