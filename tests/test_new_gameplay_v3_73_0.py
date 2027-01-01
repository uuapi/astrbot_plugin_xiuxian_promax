# tests/test_new_gameplay_v3_73_0.py
"""v3.73.0 玩法深化与修正（第十一批）：常规Boss事务化、战利品拍卖与称号拍卖快照同步"""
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
CombatManager = _imp("managers.combat_manager").CombatManager
BossManager = _imp("managers.boss_manager").BossManager
LootAuctionManager = _imp("managers.loot_auction_manager").LootAuctionManager
TitleAuctionManager = _imp("managers.title_auction_manager").TitleAuctionManager


class NewGameplayV3730Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3730.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.combat = CombatManager()
        self.boss = BossManager(self.db, self.combat, self.cm, self.ring)
        self.loot = LootAuctionManager(self.db)
        self.title = TitleAuctionManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, hp=1000, level=5, items=None, weapon=""):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=hp, weapon=weapon,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_boss(self, name="测试妖王", hp=100, max_hp=100, reward=500):
        cur = await self.db.conn.execute(
            "INSERT INTO boss (boss_name, boss_level, hp, max_hp, atk, defense, stone_reward, create_time, status) "
            "VALUES (?, '练气', ?, ?, 10, 0, ?, ?, 1)",
            (name, hp, max_hp, reward, int(time.time())),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    # ===== 1. 常规Boss：config_manager 接线 + 击杀奖励/战损单事务落库 =====

    async def test_boss_kill_reward_atomic_and_element_lookup(self):
        self.assertIs(self.boss.config_manager, self.cm, "BossManager 必须保存 config_manager 供五行解析使用")
        boss_id = await self._mk_boss(hp=100, max_hp=100, reward=500)
        await self._mk_player("b1", gold=100, exp=10000, hp=1000, weapon="玄铁剑")
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
                   lambda self, a, b: {
                       "winner": "b1", "reward": 500, "rounds": 2,
                       "player_final_hp": 500, "player_final_mp": 200,
                       "boss_final_hp": 0, "combat_log": ["你击败了Boss"],
                   }):
            ok, msg, result = await self.boss.challenge_boss("b1")
        self.assertTrue(ok, msg)
        self.assertIsNotNone(result)
        fresh = await self._fresh("b1")
        self.assertEqual(fresh.gold, 600, "击杀奖励必须落库")
        self.assertEqual(fresh.hp, 500)
        self.assertEqual(fresh.mp, 200)
        fresh_boss = await self.db.ext.get_boss_by_id(boss_id)
        self.assertEqual(fresh_boss.status, 0, "Boss 必须标记为已击败")

    async def test_boss_loser_damage_and_consolation_atomic(self):
        boss_id = await self._mk_boss(hp=1000, max_hp=1000, reward=50)
        await self._mk_player("b2", gold=100, exp=10000, hp=1000)
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
                   lambda self, a, b: {
                       "winner": "boss", "reward": 50, "rounds": 3,
                       "player_final_hp": 0, "player_final_mp": 10,
                       "boss_final_hp": 700, "combat_log": ["你被击败了"],
                   }):
            ok, msg, _ = await self.boss.challenge_boss("b2")
        self.assertTrue(ok, msg)
        self.assertIn("挑战失败", msg)
        fresh_boss = await self.db.ext.get_boss_by_id(boss_id)
        self.assertEqual(fresh_boss.hp, 700, "Boss 应扣除本场伤害 300")
        fresh = await self._fresh("b2")
        self.assertEqual(fresh.gold, 150, "安慰奖必须落库")
        self.assertEqual(fresh.hp, 0, "战斗后气血必须落库")
        self.assertEqual(fresh.mp, 10, "战斗后真元必须落库")

    # ===== 2. 天机阁战利品拍卖：出价同步调用方最新余额 =====

    async def test_loot_auction_bid_syncs_caller_gold(self):
        await self._mk_player("lb1", gold=10000)
        ok_open, msg_open = await self.loot.open_auction("测试魔龙", 1)
        self.assertTrue(ok_open, msg_open)
        stale = await self._fresh("lb1")
        stale.gold = 0
        ok, msg = await self.loot.bid(stale, 3000)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("lb1")
        self.assertEqual(fresh.gold, 7000)
        self.assertEqual(stale.gold, 7000, "出价后应同步调用方最新余额")
        stale.gold = 0
        ok2, msg2 = await self.loot.bid(stale, 5000)
        self.assertTrue(ok2, msg2)
        fresh2 = await self._fresh("lb1")
        self.assertEqual(fresh2.gold, 5000)
        self.assertEqual(stale.gold, 5000, "加价后应同步调用方最新余额")
        state = json.loads(await self.db.ext.get_system_config(self.loot.STATE_KEY))
        self.assertEqual(state["bids"]["lb1"]["amount"], 5000)

        await self._mk_player("lb2", gold=500)
        stale2 = await self._fresh("lb2")
        stale2.gold = 999999
        ok3, msg3 = await self.loot.bid(stale2, 6000)
        self.assertFalse(ok3)
        self.assertIn("灵石不足", msg3)
        self.assertEqual((await self._fresh("lb2")).gold, 500, "余额不足不得扣款")
        state2 = json.loads(await self.db.ext.get_system_config(self.loot.STATE_KEY))
        self.assertNotIn("lb2", state2.get("bids") or {})

    # ===== 3. 天机阁拍卖结算：赢家发奖、落选退款、状态清空且重复结算无副作用 =====

    async def test_loot_auction_settle_atomic_and_idempotent(self):
        await self._mk_player("ls1", gold=10000)
        await self._mk_player("ls2", gold=10000)
        ok_open, msg_open = await self.loot.open_auction("测试魔龙", 1)
        self.assertTrue(ok_open, msg_open)
        ok1, msg1 = await self.loot.bid(await self._fresh("ls1"), 3000)
        self.assertTrue(ok1, msg1)
        ok2, msg2 = await self.loot.bid(await self._fresh("ls2"), 5000)
        self.assertTrue(ok2, msg2)
        raw = await self.db.ext.get_system_config(self.loot.STATE_KEY)
        state = json.loads(raw)
        state["end_ts"] = int(time.time()) - 1
        await self.db.ext.set_system_config(self.loot.STATE_KEY, json.dumps(state, ensure_ascii=False))

        settle_msg = await self.loot.settle()
        self.assertIn("落槌", settle_msg)
        f1 = await self._fresh("ls1")
        f2 = await self._fresh("ls2")
        self.assertEqual(f1.gold, 10000, "落选者应退回全部托管款")
        self.assertEqual(f2.gold, 10000 - 5000 + 20000, "赢家应获得拍品灵石奖励且托管款不退还")
        self.assertEqual(f2.experience, 30000, "赢家应获得拍品修为奖励")
        final_state = json.loads(await self.db.ext.get_system_config(self.loot.STATE_KEY))
        self.assertFalse(final_state.get("open"))
        self.assertEqual(final_state.get("bids"), {})
        self.assertEqual(final_state.get("pending_refunds"), {})
        self.assertEqual(await self.loot.settle(), "", "重复结算不得再次发奖/退款")
        self.assertEqual((await self._fresh("ls2")).gold, f2.gold)

    # ===== 4. 天道封号台：同步调用方余额/封号，空占位行可被正常竞得 =====

    async def test_title_auction_bid_syncs_caller_and_handles_empty_placeholder(self):
        goods = self.title._goods()
        target = goods[0]
        await self._mk_player("ta1", gold=500000)
        stale = await self._fresh("ta1")
        stale.gold = 0
        ok, msg = await self.title.bid(stale, target["idx"])
        self.assertTrue(ok, msg)
        fresh = await self._fresh("ta1")
        self.assertEqual(fresh.gold, 500000 - target["price"])
        self.assertEqual(stale.gold, fresh.gold, "竞拍封号后应同步调用方最新余额")
        self.assertEqual(json.loads(stale.permanent_bonus).get("auction_title"), target["name"])
        self.assertEqual(json.loads(fresh.permanent_bonus).get("auction_title"), target["name"])

        target2 = goods[1]
        await self._mk_player("ta2", gold=500000)
        owner_key = self.title._owner_key(self.title._month(), target2["idx"])
        await self.db.ext.set_system_config(owner_key, "")
        ok2, msg2 = await self.title.bid(await self._fresh("ta2"), target2["idx"])
        self.assertTrue(ok2, msg2)
        self.assertEqual((await self._fresh("ta2")).gold, 500000 - target2["price"])
        owner = json.loads(await self.db.ext.get_system_config(owner_key))
        self.assertEqual(owner.get("buyer"), "ta2")

    async def test_title_auction_insufficient_stale_high_rejected(self):
        target = self.title._goods()[0]
        await self._mk_player("ta3", gold=100)
        stale = await self._fresh("ta3")
        stale.gold = 999999
        ok, msg = await self.title.bid(stale, target["idx"])
        self.assertFalse(ok)
        self.assertIn("灵石不足", msg)
        self.assertEqual((await self._fresh("ta3")).gold, 100, "余额不足不得扣款")
        self.assertIsNone(await self.db.ext.get_system_config(self.title._owner_key(self.title._month(), target["idx"])))


if __name__ == "__main__":
    unittest.main()
