# tests/test_new_gameplay_v3_79_0.py
"""v3.79.0 玩法深化与修正（第十七批）：灵兽吞噬/放生/喂养/觉醒、成就与日常任务事务与快照同步"""
import asyncio
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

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
PetManager = _imp("managers.pet_manager").PetManager
AchievementManager = _imp("managers.achievement_manager").AchievementManager
DailyTaskManager = _imp("managers.daily_task_manager").DailyTaskManager


class NewGameplayV3790Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3790.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=0):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _mk_pet(self, uid, pet_name="火灵狐", pet_type="火灵狐", level=1, exp=0):
        await self.db.conn.execute(
            "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) VALUES (?, ?, ?, ?, ?)",
            (uid, pet_name, pet_type, level, exp),
        )
        await self.db.conn.commit()

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 灵兽吞噬：删除/清理状态/返还奖励单事务，并发仅一次，同步调用方 =====

    async def test_pet_devour_atomic_and_sync(self):
        mgr = PetManager(self.db)
        await self._mk_player("pd1", gold=100, exp=0)
        await self._mk_pet("pd1", level=3)
        await self.db.ext.set_system_config("battle_pet_pd1", "火灵狐")
        await self.db.ext.set_system_config("pet_awaken_pd1", "2")
        await self.db.ext.set_system_config("pet_breed_pd1", "1")
        stale = await self._fresh("pd1")
        stale.gold = 100
        stale.experience = 0
        r1, r2 = await asyncio.gather(mgr.devour_pet(stale), mgr.devour_pet(stale))
        self.assertEqual(sum(1 for r in (r1, r2) if r[0]), 1, "并发吞噬只应成功一次")
        fresh = await self._fresh("pd1")
        self.assertIsNone(await mgr.get_pet("pd1"))
        self.assertEqual(fresh.gold, 100 + 3 * 500)
        self.assertEqual(fresh.experience, 3 * 250)
        self.assertEqual(stale.gold, fresh.gold, "吞噬返还后应同步调用方灵石")
        self.assertEqual(stale.experience, fresh.experience, "吞噬返还后应同步调用方修为")
        self.assertIsNone(await self.db.ext.get_system_config("battle_pet_pd1"))
        self.assertIsNone(await self.db.ext.get_system_config("pet_awaken_pd1"))
        self.assertIsNone(await self.db.ext.get_system_config("pet_breed_pd1"))

    # ===== 2. 灵兽放生：删除与状态键清理单事务 =====

    async def test_pet_release_atomic_clears_keys(self):
        mgr = PetManager(self.db)
        await self._mk_player("pr1")
        await self._mk_pet("pr1", level=2)
        await self.db.ext.set_system_config("battle_pet_pr1", "火灵狐")
        await self.db.ext.set_system_config("pet_awaken_pr1", "1")
        await self.db.ext.set_system_config("pet_breed_pr1", "2")
        ok, msg = await mgr.release_pet(await self._fresh("pr1"))
        self.assertTrue(ok, msg)
        self.assertIsNone(await mgr.get_pet("pr1"))
        self.assertIsNone(await self.db.ext.get_system_config("battle_pet_pr1"))
        self.assertIsNone(await self.db.ext.get_system_config("pet_awaken_pr1"))
        self.assertIsNone(await self.db.ext.get_system_config("pet_breed_pr1"))
        ok2, _ = await mgr.release_pet(await self._fresh("pr1"))
        self.assertFalse(ok2)

    # ===== 3. 灵兽喂养：扣款后同步最新灵石/修为 =====

    async def test_pet_feed_syncs_latest(self):
        mgr = PetManager(self.db)
        await self._mk_player("pf1", gold=10000, exp=10000)
        await self._mk_pet("pf1", level=1)
        stale = await self._fresh("pf1")
        stale.gold = 0
        stale.experience = 0
        ok, msg = await mgr.feed_pet(stale, 1.0)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("pf1")
        self.assertEqual(fresh.gold, 9000)
        self.assertEqual(fresh.experience, 9500)
        self.assertEqual(stale.gold, 9000, "喂养后应同步调用方灵石")
        self.assertEqual(stale.experience, 9500, "喂养后应同步调用方修为")

    # ===== 4. 成就领取：按 DB 最新玩家判定，发奖后同步调用方 =====

    async def test_achievement_claim_uses_fresh_player_and_syncs(self):
        mgr = AchievementManager(self.db)
        await self._mk_player("ac1", gold=100000, exp=0, level=0)
        stale = await self._fresh("ac1")
        stale.gold = 0  # 过期快照不应误判财富成就未达成
        stale.level_index = 0
        ok, msg = await mgr.claim(stale, "c01")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("ac1")
        self.assertEqual(fresh.gold, 100000 + 5000)
        self.assertEqual(fresh.experience, 20000)
        self.assertEqual(stale.gold, 105000, "成就发奖后应同步调用方灵石")
        self.assertEqual(stale.experience, 20000, "成就发奖后应同步调用方修为")
        ok2, _ = await mgr.claim(stale, "c01")
        self.assertFalse(ok2, "成就不可重复领取")

    # ===== 5. 日常任务领奖：结算后同步调用方灵石/修为 =====

    async def test_daily_task_claim_syncs_caller(self):
        mgr = DailyTaskManager(self.db)
        await self._mk_player("dt1", gold=0, exp=0)
        rewards = json.dumps({"exp": 1000, "gold": 500, "materials": []})
        await self.db.conn.execute(
            "INSERT INTO daily_tasks (user_id, task_level, title, target_type, target_count, "
            "current_progress, rewards_json, status, expire_time) VALUES (?, ?, ?, ?, ?, ?, ?, 2, ?)",
            ("dt1", "黄", "晨钟暮鼓", "check_in", 1, 1, rewards, int(time.time()) + 3600),
        )
        await self.db.conn.commit()
        stale = await self._fresh("dt1")
        stale.gold = 0
        stale.experience = 0
        ok, msg, items = await mgr.claim_rewards(stale)
        self.assertTrue(ok, msg)
        self.assertEqual(items, [])
        fresh = await self._fresh("dt1")
        self.assertEqual(fresh.gold, 500)
        self.assertEqual(fresh.experience, 1000)
        self.assertEqual(stale.gold, 500, "日常任务领奖后应同步调用方灵石")
        self.assertEqual(stale.experience, 1000, "日常任务领奖后应同步调用方修为")


if __name__ == "__main__":
    unittest.main(verbosity=2)
