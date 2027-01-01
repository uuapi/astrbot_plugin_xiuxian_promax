# tests/test_new_gameplay_v3_90_0.py
"""v3.90.0 玩法深化与修正（第二十八批）：结义同心同步/押镖劫镖事务/灵兽繁育清理CAS"""
import asyncio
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
UserStatus = _imp("models_extended").UserStatus
DataBase = _imp("data.data_manager").DataBase
MigrationManager = _imp("data.migration").MigrationManager
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
BrotherhoodManager = _imp("managers.brotherhood_manager").BrotherhoodManager
EscortManager = _imp("managers.escort_manager").EscortManager
PetManager = _imp("managers.pet_manager").PetManager
PetBreedManager = _imp("managers.pet_breed_manager").PetBreedManager


class StubCombat:
    def __init__(self, winner):
        self.winner = winner

    @staticmethod
    def get_element_from_name(_name):
        return ""

    def calculate_hp_mp(self, _exp):
        return 1000, 100

    def calculate_atk(self, *_args):
        return 100

    def player_vs_player(self, _p1, _p2, combat_type=1):
        return {"winner": self.winner, "combat_log": ["战斗日志"]}


class NewGameplayV3900Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3900.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.bh = BrotherhoodManager(self.db)
        self.pets = PetManager(self.db, self.ring)
        self.breed = PetBreedManager(self.db, self.pets, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=5, items=None, karma=0):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000, karma=karma,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        p.permanent_bonus = "{}"
        await self.db.create_player(p)
        await self.db.update_player_fields(
            uid, level_index=level, gold=gold, experience=exp,
            karma=karma, permanent_bonus="{}",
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

    async def _set_escort(self, uid, escort_gold=5000):
        await self.db.ext.set_user_busy(
            uid, UserStatus.DELIVERING, int(time.time()) + 1800,
            {"escort_gold": escort_gold, "escort_exp": 1000},
        )
        return await self.db.ext.get_user_cd(uid)

    # ===== 1. 结义同心：奖励落库后同步调用方，失败回滚不占日限/不涨义气 =====

    async def test_brotherhood_contribute_syncs_caller_with_levelup(self):
        await self._mk_player("bh1", gold=10000, exp=0)
        await self._mk_player("bh2", gold=0, exp=0)
        ok, msg = await self.bh.create_brotherhood(await self._fresh("bh1"), "桃源五友")
        self.assertTrue(ok, msg)
        ok, msg = await self.bh.join_brotherhood(await self._fresh("bh2"), "桃源五友")
        self.assertTrue(ok, msg)
        bh_id = await self.db.ext.get_system_config("brotherhood_of_bh1")
        bh_key = f"brotherhood_data_{bh_id}"
        data = json.loads(await self.db.ext.get_system_config(bh_key))
        data["yixi"] = 80
        await self.db.ext.set_system_config(bh_key, json.dumps(data, ensure_ascii=False))
        stale = await self._fresh("bh1")
        stale.gold = 0
        stale.experience = 0
        ok, msg = await self.bh.contribute(stale)
        self.assertTrue(ok, msg)
        self.assertIn("升至 Lv.2", msg)
        fresh1 = await self._fresh("bh1")
        fresh2 = await self._fresh("bh2")
        # 创建扣 2000 后余额 8000；Lv.1 日常奖励 900/2300 + 升级礼 2000/5000
        self.assertEqual(fresh1.gold, 8000 + 900 + 2000)
        self.assertEqual(fresh1.experience, 2300 + 5000)
        self.assertEqual(fresh2.gold, 2000)
        self.assertEqual(fresh2.experience, 5000)
        self.assertEqual(stale.gold, fresh1.gold, "同心奖励后应同步调用方灵石")
        self.assertEqual(stale.experience, fresh1.experience, "同心奖励后应同步调用方修为")
        self.assertEqual(json.loads(await self.db.ext.get_system_config(bh_key))["yixi"], 100)

    async def test_brotherhood_contribute_rolls_back_on_reward_failure(self):
        await self._mk_player("bh_rb", gold=10000, exp=0)
        ok, msg = await self.bh.create_brotherhood(await self._fresh("bh_rb"), "回滚义盟")
        self.assertTrue(ok, msg)
        bh_id = await self.db.ext.get_system_config("brotherhood_of_bh_rb")
        bh_key = f"brotherhood_data_{bh_id}"
        date = time.strftime("%Y%m%d")
        with patch.object(self.db, "add_player_exp",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            ok, msg = await self.bh.contribute(await self._fresh("bh_rb"))
        self.assertFalse(ok)
        self.assertIn("同心失败", msg)
        self.assertEqual(json.loads(await self.db.ext.get_system_config(bh_key))["yixi"], 0,
                         "发奖失败不得增加义气值")
        self.assertIsNone(await self.db.ext.get_system_config(f"brotherhood_daily_bh_rb_{date}"),
                          "发奖失败不得占用每日同心次数")
        self.assertIsNone(await self.db.ext.get_system_config(f"brotherhood_tx_{bh_id}_{date}_bh_rb"))
        fresh = await self._fresh("bh_rb")
        self.assertEqual(fresh.gold, 8000, "发奖失败不得发放灵石")
        self.assertEqual(fresh.experience, 0, "发奖失败不得发放修为")

    # ===== 2. 押镖/劫镖：放弃与劫镖道具/冷却/结算单事务，并发唯一，快照同步 =====

    async def test_quit_escort_transactional_and_rollback(self):
        await self._mk_player("eq1", level=5)
        await self._set_escort("eq1")
        player = await self._fresh("eq1")
        with patch.object(self.db.ext, "set_system_config",
                          new=AsyncMock(side_effect=RuntimeError("cooldown boom"))):
            with self.assertRaises(RuntimeError):
                await self.escort_quit(player)
        cd = await self.db.ext.get_user_cd("eq1")
        self.assertEqual(cd.type, UserStatus.DELIVERING,
                         "写冷却失败必须回滚状态清空，保留押镖状态可重试")
        self.assertIsNone(await self.db.ext.get_system_config("escort_cd_eq1"))
        ok, msg = await self.escort_quit(player)
        self.assertTrue(ok, msg)
        cd2 = await self.db.ext.get_user_cd("eq1")
        self.assertEqual(cd2.type, UserStatus.IDLE)
        cd_val = await self.db.ext.get_system_config("escort_cd_eq1")
        self.assertTrue(cd_val and int(cd_val) > int(time.time()))

    async def escort_quit(self, player):
        mgr = EscortManager(self.db, StubCombat("eq1"), self.ring)
        return await mgr.quit_escort(player)

    async def test_rob_escort_concurrent_only_one_and_item_once(self):
        await self._mk_player("rt1", gold=1000, level=5)
        await self._mk_player("ra1", gold=0, level=5, items={"迷神香": 2})
        await self._set_escort("rt1", 5000)
        p1 = await self._fresh("ra1")
        p2 = await self._fresh("ra1")
        mgr = EscortManager(self.db, StubCombat("ra1"), self.ring)
        results = await asyncio.gather(
            mgr.rob_escort(p1, "rt1"), mgr.rob_escort(p2, "rt1")
        )
        successes = [i for i, r in enumerate(results) if r[0]]
        self.assertEqual(len(successes), 1, "并发劫镖只能成功一次")
        failed_msgs = [r[1] for r in results if not r[0]]
        self.assertTrue(all("调息" in m for m in failed_msgs), failed_msgs)
        fresh = await self._fresh("ra1")
        self.assertEqual(fresh.gold, 1500, "劫镖奖励不得重复发放")
        self.assertEqual(fresh.karma, -1)
        self.assertEqual(fresh.get_storage_ring_items().get("迷神香"), 1,
                         "并发劫镖只能消耗一枚迷神香")
        winner_obj = p1 if successes[0] == 0 else p2
        self.assertEqual(winner_obj.get_storage_ring_items().get("迷神香"), 1,
                         "劫镖成功应同步调用方储物戒")
        cd = await self.db.ext.get_user_cd("rt1")
        self.assertEqual(cd.get_extra_data()["escort_gold"], 3500, "镖银不得重复被劫")
        self.assertTrue(await self.db.ext.get_system_config("escort_rob_cd_ra1"))

    async def test_rob_escort_rolls_back_item_and_cooldown_on_failure(self):
        await self._mk_player("rt2", gold=1000, level=5)
        await self._mk_player("rb1", gold=1000, level=5, items={"迷神香": 2})
        await self._set_escort("rt2", 5000)
        attacker = await self._fresh("rb1")
        mgr = EscortManager(self.db, StubCombat("rb1"), self.ring)
        with patch.object(self.ring, "retrieve_item",
                          new=AsyncMock(side_effect=RuntimeError("ring boom"))):
            with self.assertRaises(RuntimeError):
                await mgr.rob_escort(attacker, "rt2")
        self.assertIsNone(await self.db.ext.get_system_config("escort_rob_cd_rb1"),
                          "扣道具失败不得占用劫镖冷却")
        fresh = await self._fresh("rb1")
        self.assertEqual(fresh.get_storage_ring_items().get("迷神香"), 2,
                         "扣道具失败不得消耗迷神香")
        self.assertEqual(fresh.gold, 1000)
        cd = await self.db.ext.get_user_cd("rt2")
        self.assertEqual(cd.get_extra_data()["escort_gold"], 5000)

    async def test_rob_escort_target_finished_consumes_item_and_cooldown(self):
        await self._mk_player("rt3", gold=1000, level=5)
        await self._mk_player("rc1", gold=0, level=5, items={"迷神香": 1})
        target_cd = await self._set_escort("rt3", 5000)
        attacker = await self._fresh("rc1")
        mgr = EscortManager(self.db, StubCombat("rc1"), self.ring)
        with patch.object(self.db.ext, "get_user_cd",
                          new=AsyncMock(side_effect=[target_cd, None])):
            ok, msg = await mgr.rob_escort(attacker, "rt3")
        self.assertFalse(ok)
        self.assertIn("落空", msg)
        fresh = await self._fresh("rc1")
        self.assertEqual(fresh.get_storage_ring_items().get("迷神香", 0), 0,
                         "对方已结束时迷神香已消耗")
        self.assertEqual(fresh.gold, 0, "落空不得发放劫镖奖励")
        self.assertTrue(await self.db.ext.get_system_config("escort_rob_cd_rc1"),
                        "落空也应进入劫镖冷却")
        cd = await self.db.ext.get_user_cd("rt3")
        self.assertEqual(cd.get_extra_data()["escort_gold"], 5000)

    # ===== 3. 灵兽繁育：过期清理 CAS 重试，不覆盖并发新到的请求 =====

    async def test_pet_breed_cleanup_cas_preserves_concurrent_request(self):
        await self._mk_player("pb1", gold=100000, items={"洗练石": 2, "强化石": 1})
        await self._mk_player("pb2", gold=0)
        await self._mk_pet("pb1")
        await self._mk_pet("pb2")
        now = int(time.time())
        key = "pet_breed_reqs_pb2"
        await self.db.ext.set_system_config(
            key,
            json.dumps({"old": {
                "from": "old", "from_name": "old", "pet_name": "旧兽",
                "expires": now - 10,
            }}, ensure_ascii=False),
        )
        orig_cas = self.db.ext.syscfg_cas
        injected = False

        async def race_cas(cfg_key, new_value, expect_old):
            nonlocal injected
            if not injected and cfg_key == key:
                injected = True
                new_req = {
                    "pb1": {
                        "from": "pb1", "from_name": "pb1", "target_name": "pb2",
                        "pet_name": "火灵狐", "target_pet": "冰晶兽",
                        "created": now, "expires": now + 600,
                    }
                }
                await self.db.ext.set_system_config(
                    cfg_key, json.dumps(new_req, ensure_ascii=False)
                )
            return await orig_cas(cfg_key, new_value, expect_old)

        with patch.object(self.db.ext, "syscfg_cas", new=race_cas):
            reqs = await self.breed._load_requests_clean("pb2")
        self.assertTrue(injected)
        self.assertIn("pb1", reqs, "过期清理不得覆盖并发新到的繁育请求")
        raw = json.loads(await self.db.ext.get_system_config(key))
        self.assertIn("pb1", raw)
        self.assertNotIn("old", raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
