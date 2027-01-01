# tests/test_new_gameplay_v3_76_0.py
"""v3.76.0 玩法深化与修正（第十四批）：探索/藏宝图/寻宝/奇遇/悬赏事务与快照同步"""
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
UserStatus = _imp("models_extended").UserStatus
TreasureMapManager = _imp("managers.treasure_map_manager").TreasureMapManager
TreasureHuntManager = _imp("managers.treasure_hunt_manager").TreasureHuntManager
PlayerBountyManager = _imp("managers.player_bounty_manager").PlayerBountyManager
BountyManager = _imp("managers.bounty_manager").BountyManager
EncounterManager = _imp("managers.encounter_manager").EncounterManager
RiftManager = _imp("managers.rift_manager").RiftManager


class NewGameplayV3760Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3760.db"))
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

    # ===== 1. 藏宝图：灵石/物品分支同步调用方与真实储物戒入库 =====

    async def test_treasure_map_explore_syncs_gold_and_ring(self):
        mgr = TreasureMapManager(self.db, self.ring)
        p = await self._mk_player("tm1", gold=1000)
        await self.db.ext.set_system_config(mgr._map_key("tm1"), "1")
        with patch("random.randint", return_value=1):
            ok, msg = await mgr.explore(p)
        self.assertTrue(ok, msg)
        self.assertEqual(await mgr.get_maps("tm1"), 0)
        self.assertEqual(p.gold, 1000 + 15000, "灵石分支应同步调用方余额")
        self.assertEqual((await self._fresh("tm1")).gold, 16000)

        p2 = await self._mk_player("tm2", gold=1000)
        await self.db.ext.set_system_config(mgr._map_key("tm2"), "1")
        with patch("random.randint", return_value=55):  # 命中 空间石 x1
            ok2, msg2 = await mgr.explore(p2)
        self.assertTrue(ok2, msg2)
        fresh2 = await self._fresh("tm2")
        self.assertEqual(fresh2.get_storage_ring_items().get("空间石"), 1)
        self.assertEqual(p2.get_storage_ring_items().get("空间石"), 1, "物品入库后应同步调用方储物戒")
        self.assertEqual(p2.gold, 1000)

    # ===== 2. 天材地宝：抢占与发奖单事务、并发仅一人得宝并同步调用方 =====

    async def test_treasure_hunt_grab_transaction_and_concurrent_single_winner(self):
        mgr = TreasureHuntManager(self.db)
        p1 = await self._mk_player("th1", gold=0, exp=0)
        p2 = await self._mk_player("th2", gold=0, exp=0)
        active = {
            "name": "千年灵芝", "desc": "测试宝物", "exp": 30000, "gold": 5000,
            "spawn_ts": int(time.time()), "expire_ts": int(time.time()) + 3600,
            "claimed": False,
        }
        await self.db.ext.set_system_config("treasure_active", json.dumps(active, ensure_ascii=False))
        r1, r2 = await asyncio.gather(mgr.grab(p1), mgr.grab(p2))
        winners = [r for r in (r1, r2) if r[0]]
        self.assertEqual(len(winners), 1, "同一份天材地宝只能有一人夺得")
        fresh1 = await self._fresh("th1")
        fresh2 = await self._fresh("th2")
        self.assertEqual(fresh1.gold + fresh2.gold, 5000)
        self.assertEqual(fresh1.experience + fresh2.experience, 30000)
        winner = p1 if r1[0] else p2
        self.assertEqual(winner.gold, 5000, "夺宝成功后应同步调用方灵石")
        self.assertEqual(winner.experience, 30000, "夺宝成功后应同步调用方修为")
        state = json.loads(await self.db.ext.get_system_config("treasure_active"))
        self.assertTrue(state["claimed"])
        ok3, _ = await mgr.grab(p1 if r2[0] else p2)
        self.assertFalse(ok3)

    # ===== 3. 玩家悬赏：过期快照不误拒、接单完成与取消违约金事务及同步 =====

    async def test_player_bounty_flow_transaction_and_sync(self):
        mgr = PlayerBountyManager(self.db)
        await self._mk_player("pb1", gold=5000)
        await self._mk_player("pb2", gold=0)
        stale1 = await self._fresh("pb1")
        stale1.gold = 0  # 过期快照不应误判余额不足
        ok, msg = await mgr.post(stale1, "采集灵草", 2000)
        self.assertTrue(ok, msg)
        self.assertEqual(stale1.gold, 3000, "发布悬赏后应同步调用方余额")
        self.assertEqual((await self._fresh("pb1")).gold, 3000)

        p2 = await self._fresh("pb2")
        ok, msg = await mgr.take(p2, 1)
        self.assertTrue(ok, msg)
        ok, msg = await mgr.verify_and_pay(p2, 1)
        self.assertFalse(ok, "未满 10 分钟不得提交")

        raw = await self.db.ext.get_system_config("pblty_pool")
        pool = json.loads(raw)
        pool[0]["taken_at"] = int(time.time()) - 11 * 60
        await self.db.ext.set_system_config("pblty_pool", json.dumps(pool, ensure_ascii=False))
        stale2 = await self._fresh("pb2")
        stale2.gold = 0
        ok, msg = await mgr.verify_and_pay(stale2, 1)
        self.assertTrue(ok, msg)
        self.assertEqual(stale2.gold, 2000, "领取托管赏金后应同步调用方余额")
        self.assertEqual((await self._fresh("pb2")).gold, 2000)
        self.assertEqual(json.loads(await self.db.ext.get_system_config("pblty_pool")), [])

        # 取消已接单悬赏：50% 违约金给接单者，50% 退回发布者
        p1 = await self._fresh("pb1")
        ok, msg = await mgr.post(p1, "协助除妖", 1000)
        self.assertTrue(ok, msg)
        self.assertEqual(p1.gold, 2000)
        ok, msg = await mgr.take(await self._fresh("pb2"), 1)
        self.assertTrue(ok, msg)
        ok, msg = await mgr.cancel(p1, 1)
        self.assertTrue(ok, msg)
        self.assertEqual(p1.gold, 2500, "取消悬赏后应同步调用方余额")
        self.assertEqual((await self._fresh("pb1")).gold, 2500)
        self.assertEqual((await self._fresh("pb2")).gold, 2500)

    # ===== 4. 奇遇：认领与结算单事务、事务内重读最新气血/功德、同步调用方 =====

    async def test_encounter_resolve_uses_latest_hp_and_syncs(self):
        mgr = EncounterManager(self.db, self.ring)
        p = await self._mk_player("en1", gold=0, exp=0, hp=1000, level=5)
        key = mgr._storage_key("en1")
        payload = {"key": "🏔️ 上古洞府", "expire": int(time.time()) + 180}
        await self.db.ext.set_system_config(key, json.dumps(payload, ensure_ascii=False))
        # 数据库最新气血为 800，调用方快照仍是 1000；强制风险选项失败扣 25% 气血
        await self.db.update_player_fields("en1", hp=800)
        with patch("random.random", return_value=0.9):
            ok, msg = await mgr.resolve_choice(p, 1)
        self.assertTrue(ok, msg)
        self.assertIsNone(await self.db.ext.get_system_config(key))
        self.assertEqual((await self._fresh("en1")).hp, 600, "应按最新气血 800 计算 25% 损失")
        self.assertEqual(p.hp, 600, "结算后应同步调用方气血")
        ok2, _ = await mgr.resolve_choice(p, 1)
        self.assertFalse(ok2, "已结算奇遇不可重复选择")

    async def test_encounter_reward_and_item_transaction_syncs(self):
        mgr = EncounterManager(self.db, self.ring)
        p = await self._mk_player("en2", gold=0, exp=0, hp=1000, level=5, karma=0)
        key = mgr._storage_key("en2")
        payload = {"key": "🏛️ 坍塌古殿", "expire": int(time.time()) + 180}
        await self.db.ext.set_system_config(key, json.dumps(payload, ensure_ascii=False))
        with patch("random.random", return_value=0.0):
            ok, msg = await mgr.resolve_choice(p, 1)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("en2")
        self.assertEqual(fresh.get_storage_ring_items().get("玄铁"), 4)
        self.assertEqual(p.get_storage_ring_items().get("玄铁"), 4, "奇遇物品应同步调用方储物戒")
        self.assertIsNone(await self.db.ext.get_system_config(key))

        # 善行必成：修为 + 功德，调用方同步
        payload2 = {"key": "⚱️ 荒冢灵柩", "expire": int(time.time()) + 180}
        await self.db.ext.set_system_config(key, json.dumps(payload2, ensure_ascii=False))
        p2 = await self._fresh("en2")
        p2.experience = 0
        p2.karma = 0
        ok, msg = await mgr.resolve_choice(p2, 2)
        self.assertTrue(ok, msg)
        fresh2 = await self._fresh("en2")
        self.assertEqual(fresh2.experience, int(5000 * mgr._reward_scale(p2)))
        self.assertEqual(fresh2.karma, 1)
        self.assertEqual(p2.experience, fresh2.experience, "奇遇修为应同步调用方")
        self.assertEqual(p2.karma, 1, "奇遇功德应同步调用方")

    async def test_encounter_maybe_trigger_keeps_active_and_replaces_expired(self):
        mgr = EncounterManager(self.db, self.ring)
        p = await self._mk_player("en3", level=5)
        key = mgr._storage_key("en3")
        valid = {"key": "🏔️ 上古洞府", "expire": int(time.time()) + 120}
        await self.db.ext.set_system_config(key, json.dumps(valid, ensure_ascii=False))
        with patch("random.randint", return_value=1):
            self.assertIsNone(await mgr.maybe_trigger(p))
        self.assertEqual(json.loads(await self.db.ext.get_system_config(key))["key"], valid["key"])

        expired = {"key": "🏔️ 上古洞府", "expire": int(time.time()) - 1}
        await self.db.ext.set_system_config(key, json.dumps(expired, ensure_ascii=False))
        with patch("random.randint", return_value=1), patch("random.choice", return_value=mgr.events["🏛️ 坍塌古殿"]):
            msg = await mgr.maybe_trigger(p)
        self.assertIsNotNone(msg)
        new_payload = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(new_payload["key"], "🏛️ 坍塌古殿")
        self.assertGreater(new_payload["expire"], int(time.time()))

    # ===== 5. 系统悬赏：完成时奖励/物品单事务发放并同步调用方 =====

    async def test_system_bounty_complete_atomic_and_sync(self):
        mgr = BountyManager(self.db, self.ring)
        p = await self._mk_player("sb1", gold=0, exp=0, level=0)
        bounties = await mgr.get_bounty_list(p)
        self.assertTrue(bounties)
        target = bounties[0]
        ok, msg = await mgr.accept_bounty(p, target["id"])
        self.assertTrue(ok, msg)
        await self.db.conn.execute(
            "UPDATE bounty_tasks SET current_progress = target_count WHERE user_id = ? AND status = 1",
            ("sb1",)
        )
        await self.db.conn.commit()
        stale = await self._fresh("sb1")
        stale.gold = 0
        stale.experience = 0
        with patch.object(mgr, "_roll_bounty_items", new=AsyncMock(return_value=[("灵草", 2)])):
            ok, msg = await mgr.complete_bounty(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("sb1")
        self.assertEqual(fresh.gold, target["reward"]["stone"])
        self.assertEqual(fresh.experience, target["reward"]["exp"])
        self.assertEqual(stale.gold, fresh.gold, "悬赏完成应同步调用方灵石")
        self.assertEqual(stale.experience, fresh.experience, "悬赏完成应同步调用方修为")
        self.assertEqual(fresh.get_storage_ring_items().get("灵草"), 2)
        self.assertEqual(stale.get_storage_ring_items().get("灵草"), 2, "悬赏物品应同步调用方储物戒")

    # ===== 6. 秘境探索：状态清空/掉落入库/奖励结算单事务 =====

    async def test_rift_finish_exploration_transaction(self):
        mgr = RiftManager(self.db, self.cm, self.ring)
        await self._mk_player("rf1", gold=0, exp=0, level=0)
        await self.db.ext.set_user_busy(
            "rf1", UserStatus.EXPLORING, int(time.time()) - 10,
            extra_data={"rift_id": 1, "rift_level": 1},
        )

        async def _drops(_self, player, rift_level, item_chance):
            return [("灵草", 2)]

        with patch.object(RiftManager, "_roll_rift_drops", new=_drops), patch("random.random", return_value=1.0):
            ok, msg, reward_data = await mgr.finish_exploration("rf1")
        self.assertTrue(ok, msg)
        self.assertIsNotNone(reward_data)
        fresh = await self._fresh("rf1")
        self.assertEqual(fresh.gold, reward_data["gold"])
        self.assertEqual(fresh.experience, reward_data["exp"])
        self.assertEqual(fresh.get_storage_ring_items().get("灵草"), 2)
        cd = await self.db.ext.get_user_cd("rf1")
        self.assertEqual(cd.type, UserStatus.IDLE)
        ok2, msg2, data2 = await mgr.finish_exploration("rf1")
        self.assertFalse(ok2)
        self.assertIsNone(data2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
