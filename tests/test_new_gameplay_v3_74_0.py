# tests/test_new_gameplay_v3_74_0.py
"""v3.74.0 玩法深化与修正（第十二批）：师徒传功/传承/双修/道侣试炼事务与快照同步"""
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
MentorManager = _imp("managers.mentor_manager").MentorManager
ImpartManager = _imp("managers.impart_manager").ImpartManager
DualCultivationManager = _imp("managers.dual_cultivation_manager").DualCultivationManager
CoupleQuestManager = _imp("managers.couple_quest_manager").CoupleQuestManager


class NewGameplayV3740Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3740.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.mentor = MentorManager()
        self.impart = ImpartManager(self.db)
        self.dual = DualCultivationManager(self.db)
        self.couple = CoupleQuestManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, hp=1000, level=5, karma=0):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=hp, karma=karma,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 仙府传功：按事务内最新境界校验、日限与发奖原子，并同步双方 =====

    async def test_mentor_transfer_transactional_and_sync(self):
        await self._mk_player("m1", level=15, exp=100000, karma=0)
        await self._mk_player("j1", level=5, exp=1000, karma=0)
        stale_m = await self._fresh("m1")
        stale_j = await self._fresh("j1")
        stale_m.level_index = 0  # 过期低境界快照
        stale_j.level_index = 99  # 过期高境界快照
        stale_m.karma = 0
        stale_j.experience = 0
        ok, msg = await self.mentor.transfer(self.db, stale_m, stale_j)
        self.assertTrue(ok, msg)
        fresh_m = await self._fresh("m1")
        fresh_j = await self._fresh("j1")
        self.assertEqual(fresh_j.experience, 1000 + MentorManager.EXP_PER_LEVEL * 15)
        self.assertEqual(fresh_m.karma, 1)
        self.assertEqual(stale_j.experience, fresh_j.experience, "受功者修为应同步调用方")
        self.assertEqual(stale_m.karma, fresh_m.karma, "传功者功德应同步调用方")

        # 受功者每日 1 次：第二次失败且传功者名额应回滚（计数仍为 1）
        ok2, msg2 = await self.mentor.transfer(self.db, stale_m, stale_j)
        self.assertFalse(ok2)
        self.assertIn("今日已受过", msg2)
        mkey = MentorManager._mentor_key("m1")
        self.assertEqual(await self.db.ext.get_system_config(mkey), "1", "受功者限次失败不得消耗传功者名额")
        self.assertEqual((await self._fresh("m1")).karma, 1, "失败不得增加功德")
        self.assertEqual((await self._fresh("j1")).experience, fresh_j.experience, "失败不得增加修为")

    # ===== 2. 传承属性：事务内原子累加并拒绝非法类型 =====

    async def test_impart_update_atomic(self):
        results = await asyncio.gather(
            *[self.impart.update_impart("im1", "hp", 0.1) for _ in range(5)]
        )
        self.assertTrue(all(ok for ok, _ in results))
        info = await self.db.ext.get_impart_info("im1")
        self.assertIsNotNone(info)
        self.assertAlmostEqual(info.impart_hp_per, 0.5, places=6)
        ok_bad, msg_bad = await self.impart.update_impart("im1", "unknown", 0.1)
        self.assertFalse(ok_bad)
        self.assertIn("未知", msg_bad)

    # ===== 3. 双修接受：单事务校验/占位/发奖/删请求并同步调用方修为 =====

    async def test_dual_cultivation_accept_atomic_and_sync(self):
        await self._mk_player("dc_i", exp=10000, level=10)
        await self._mk_player("dc_a", exp=20000, level=10)
        initiator = await self._fresh("dc_i")
        ok_send, msg_send = await self.dual.send_request(initiator, "dc_a")
        self.assertTrue(ok_send, msg_send)
        stale_a = await self._fresh("dc_a")
        stale_a.experience = 0
        ok, msg = await self.dual.accept_request(stale_a)
        self.assertTrue(ok, msg)
        fresh_i = await self._fresh("dc_i")
        fresh_a = await self._fresh("dc_a")
        self.assertEqual(fresh_i.experience, 10000 + int(20000 * 0.1))
        self.assertEqual(fresh_a.experience, 20000 + int(10000 * 0.1))
        self.assertEqual(stale_a.experience, fresh_a.experience, "双修后应同步调用方修为")
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM dual_cultivation_requests WHERE target_id = 'dc_a'"
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 0, "双修成功后请求应删除")
        # 冷却中不能再次接受/发起
        ok_again, msg_again = await self.dual.accept_request(stale_a)
        self.assertFalse(ok_again)
        self.assertIn("没有待处理", msg_again)

    # ===== 4. 道侣试炼：未查看面板也自动建任务并事务累加，领奖同步调用方 =====

    async def test_couple_quest_record_creates_and_claim_syncs(self):
        await self._mk_player("cq1", gold=0, exp=0, level=10)
        await self.db.conn.execute(
            "INSERT INTO npc_partners (user_id, npc_id, bond, daily_time, created_at) VALUES ('cq1', '青璃', 0, 0, ?)",
            (int(time.time()),),
        )
        await self.db.conn.commit()
        task = {"action": "dual", "target": 1, "text": "本周与道侣完成 1 次双修"}
        player = await self._fresh("cq1")
        with patch(f"{PKG}.managers.couple_quest_manager.random.choice", return_value=task):
            await self.couple.record_action(player, "dual")
            await self.couple.record_action(player, "dual")
        raw = await self.db.ext.get_system_config(self.couple._quest_key("cq1"))
        quest = json.loads(raw)
        self.assertEqual(quest.get("progress"), 1, "未查看面板时记录动作也应创建并推进当周任务")
        self.assertEqual(quest.get("target"), 1)

        stale = await self._fresh("cq1")
        stale.gold = 0
        stale.experience = 0
        ok, msg = await self.couple.claim(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("cq1")
        self.assertEqual(fresh.gold, 8000)
        self.assertEqual(fresh.experience, 20000)
        self.assertEqual(stale.gold, 8000, "领取道侣试炼后应同步调用方灵石")
        self.assertEqual(stale.experience, 20000, "领取道侣试炼后应同步调用方修为")
        ok2, msg2 = await self.couple.claim(stale)
        self.assertFalse(ok2)
        self.assertIn("已领取", msg2)
        self.assertEqual((await self._fresh("cq1")).gold, 8000, "重复领取不得重复发奖")


if __name__ == "__main__":
    unittest.main()
