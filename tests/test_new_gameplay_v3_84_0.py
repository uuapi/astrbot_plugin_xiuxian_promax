# tests/test_new_gameplay_v3_84_0.py
"""v3.84.0 玩法深化与修正（第二十二批）：功德善堂/天梯/灵石红包单事务与快照同步"""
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
DataBase = _imp("data.data_manager").DataBase
MigrationManager = _imp("data.migration").MigrationManager
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
MeritManager = _imp("managers.merit_manager").MeritManager
LadderManager = _imp("managers.ladder_manager").LadderManager
RedPacketManager = _imp("managers.redpacket_manager").RedPacketManager


class NewGameplayV3840Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3840.db"))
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

    async def _mk_player(self, uid, gold=0, exp=0, karma=0):
        p = Player(
            user_id=uid, user_name=uid, level_index=1, gold=gold,
            experience=exp, hp=1000,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        p.permanent_bonus = "{}"
        await self.db.create_player(p)
        await self.db.update_player_fields(
            uid, gold=gold, experience=exp, karma=karma, permanent_bonus="{}"
        )
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    @staticmethod
    def _titles(player):
        try:
            data = json.loads(player.permanent_bonus or "{}")
        except (TypeError, ValueError):
            return {}
        owned = data.get("titles", {}) if isinstance(data, dict) else {}
        return owned if isinstance(owned, dict) else {}

    # ===== 1. 功德善堂：事务内重读最新功德，发奖/入库/庇佑/称号同事务 =====

    async def test_merit_redeem_uses_fresh_karma_and_syncs_caller(self):
        mgr = MeritManager(self.db, self.ring)
        await self._mk_player("m_item", karma=10)
        stale = await self._fresh("m_item")
        stale.karma = 0  # 过期低功德快照：旧实现会扣成负值并写回调用方
        ok, msg = await mgr.redeem(stale, 1)  # 引雷符 3 功德
        self.assertTrue(ok, msg)
        fresh = await self._fresh("m_item")
        self.assertEqual(fresh.karma, 7)
        self.assertEqual(stale.karma, 7, "兑换后应同步调用方功德")
        self.assertEqual(fresh.get_storage_ring_items().get("引雷符"), 1)
        self.assertEqual(stale.get_storage_ring_items().get("引雷符"), 1,
                         "兑换后应同步调用方储物戒")

    async def test_merit_title_require_and_grant_transactional(self):
        mgr = MeritManager(self.db, self.ring)
        await self._mk_player("m_title", karma=5)
        stale = await self._fresh("m_title")
        stale.karma = 20  # 旧实现按过期高功德预检通过，错误提示"功德不足"
        ok, msg = await mgr.redeem(stale, 4)
        self.assertFalse(ok)
        self.assertIn("≥ 10", msg)
        self.assertEqual((await self._fresh("m_title")).karma, 5)

        await self.db.update_player_fields("m_title", karma=10)
        p = await self._fresh("m_title")
        ok, msg = await mgr.redeem(p, 4)
        self.assertTrue(ok, msg)
        self.assertIn("济世善人", msg)
        fresh = await self._fresh("m_title")
        self.assertEqual(fresh.karma, 0)
        self.assertEqual(p.karma, 0, "称号兑换后应同步调用方功德")
        self.assertIn("济世善人", self._titles(fresh))
        self.assertIn("济世善人", self._titles(p), "称号授予后应同步调用方图鉴")

        await self.db.update_player_fields("m_title", karma=20)
        owned = await self._fresh("m_title")
        ok, msg = await mgr.redeem(owned, 4)
        self.assertFalse(ok)
        self.assertIn("已拥有", msg)
        self.assertEqual((await self._fresh("m_title")).karma, 20,
                         "已拥有称号不得重复扣功德")

    async def test_merit_bless_rolls_back_karma_on_write_failure(self):
        mgr = MeritManager(self.db, self.ring)
        p = await self._mk_player("m_bless", karma=10)
        with patch.object(self.db.ext, "set_system_config",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            ok, msg = await mgr.redeem(p, 3)
        self.assertFalse(ok)
        self.assertIn("退还", msg)
        fresh = await self._fresh("m_bless")
        self.assertEqual(fresh.karma, 10, "庇佑写入失败必须整体回滚功德")
        self.assertEqual(p.karma, 10)
        self.assertIsNone(await self.db.ext.get_system_config("tide_bless_m_bless"))

    # ===== 2. 天梯：积分与胜场同事务，晋升提示并发下只触发一次 =====

    async def test_ladder_record_concurrent_promotion_once_and_sync_title(self):
        await self._mk_player("ld_tx")
        await self.db.ext.set_system_config("ladder_pts_ld_tx", "27")
        mgr = LadderManager(self.db)
        results = await asyncio.gather(*[
            mgr.record("ld_tx", "win", True) for _ in range(3)
        ])
        self.assertEqual(await mgr.get_points("ld_tx"), 36)
        self.assertEqual(await mgr.get_wins("ld_tx"), 3)
        promos = [r for r in results if "天梯晋升" in r]
        self.assertEqual(len(promos), 1, f"跨段位并发只应提示一次晋升: {results}")
        self.assertIn("初入天梯", promos[0])
        fresh = await self._fresh("ld_tx")
        self.assertIn("初入天梯", self._titles(fresh))

    async def test_ladder_record_rolls_back_points_when_win_write_fails(self):
        await self._mk_player("ld_rb")
        orig = self.db.ext.get_system_config

        async def flaky(key):
            if key == "ladder_win_ld_rb":
                raise RuntimeError("boom")
            return await orig(key)

        mgr = LadderManager(self.db)
        with patch.object(self.db.ext, "get_system_config", side_effect=flaky):
            with self.assertRaises(RuntimeError):
                await mgr.record("ld_rb", "win", True)
        self.assertEqual(await mgr.get_points("ld_rb"), 0,
                         "胜场写入失败时积分不得单独提交")
        self.assertEqual(await mgr.get_wins("ld_rb"), 0)

    # ===== 3. 灵石红包：最新余额提示、调用方同步、过期详情刷新、原子抢包 =====

    async def test_redpacket_send_uses_fresh_balance_and_syncs_caller(self):
        mgr = RedPacketManager(self.db)
        await self._mk_player("rp_s_tx", gold=1000)
        stale = await self._fresh("rp_s_tx")
        stale.gold = 0
        ok, msg = await mgr.send(stale, 600, 2)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("rp_s_tx")).gold, 400)
        self.assertEqual(stale.gold, 400, "发红包后应同步调用方余额")

        await self._mk_player("rp_poor", gold=100)
        poor = await self._fresh("rp_poor")
        poor.gold = 5000
        ok, msg = await mgr.send(poor, 600, 2)
        self.assertFalse(ok)
        self.assertIn("你持有 100", msg, "余额不足提示应使用数据库最新余额")
        self.assertEqual((await self._fresh("rp_poor")).gold, 100)

    async def test_redpacket_grab_rolls_back_slot_and_syncs_caller(self):
        mgr = RedPacketManager(self.db)
        sender = await self._mk_player("rp_g_s", gold=1000)
        ok, msg = await mgr.send(sender, 600, 2)
        self.assertTrue(ok, msg)
        pid = msg.split("红包编号：")[1].split("\n")[0].strip()

        await self._mk_player("rp_g", gold=5)
        stale = await self._fresh("rp_g")
        stale.gold = 0
        with patch.object(self.db, "add_player_gold",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            with self.assertRaises(RuntimeError):
                await mgr.grab(stale, pid)
        state = await mgr._load(pid)
        self.assertEqual(state.get("claimed"), {}, "发奖失败不得记已领取")
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM system_config WHERE key LIKE ?", (f"rp_{pid}_%",)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 0, "回滚不得残留份额占坑键")
        self.assertEqual((await self._fresh("rp_g")).gold, 5)

        ok, msg = await mgr.grab(stale, pid)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("rp_g")
        self.assertGreater(fresh.gold, 5)
        self.assertEqual(stale.gold, fresh.gold, "抢红包后应同步调用方余额")
        self.assertEqual(len((await mgr._load(pid)).get("claimed") or {}), 1)

    async def test_redpacket_expired_info_refreshes_state_and_hides_grab_prompt(self):
        mgr = RedPacketManager(self.db)
        sender = await self._mk_player("rp_info", gold=1000)
        ok, msg = await mgr.send(sender, 600, 2)
        self.assertTrue(ok, msg)
        pid = msg.split("红包编号：")[1].split("\n")[0].strip()
        state = await mgr._load(pid)
        state["expire_ts"] = int(time.time()) - 5
        await self.db.ext.set_system_config(
            mgr._key(pid), json.dumps(state, ensure_ascii=False)
        )
        info = await mgr.get_info(pid)
        self.assertIn("退回", info)
        self.assertIn("已过期", info)
        self.assertIn("剩余 0 份", info)
        self.assertNotIn("/抢红包", info, "过期红包详情不应继续引导抢红包")
        self.assertEqual((await self._fresh("rp_info")).gold, 1000)
        self.assertTrue((await mgr._load(pid)).get("expired"))

    async def test_redpacket_grab_missing_player_does_not_burn_share(self):
        mgr = RedPacketManager(self.db)
        sender = await self._mk_player("rp_ghost_s", gold=1000)
        ok, msg = await mgr.send(sender, 600, 2)
        self.assertTrue(ok, msg)
        pid = msg.split("红包编号：")[1].split("\n")[0].strip()
        ghost = Player(user_id="rp_ghost", user_name="ghost", gold=0, hp=1000)
        ok, msg = await mgr.grab(ghost, pid)
        self.assertFalse(ok)
        self.assertIn("未找到", msg)
        state = await mgr._load(pid)
        self.assertEqual(state.get("claimed"), {})
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM system_config WHERE key LIKE ?", (f"rp_{pid}_%",)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
