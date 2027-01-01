# tests/test_new_gameplay_v3_71_0.py
"""v3.71.0 玩法深化与修正（第九批）：世界Boss事务化/幂等结算，赌石黑市/坊市快照同步"""
import asyncio
import json
import os
import random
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
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
WorldBossManager = _imp("managers.world_boss_manager").WorldBossManager
GambleManager = _imp("managers.gamble_manager").GambleManager
GambleModule = _imp("managers.gamble_manager")
AuctionManager = _imp("managers.auction_manager").AuctionManager


class NewGameplayV3710Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3710.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.world_boss = WorldBossManager(self.db, self.cm, self.ring)
        self.gamble = GambleManager(self.db, self.cm, self.ring)
        self.auction = AuctionManager(self.db, self.ring, self.cm)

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

    async def _mk_boss(self, max_hp=1000, current_hp=1000, expire_delta=3600):
        now = int(time.time())
        cur = await self.db.conn.execute(
            "INSERT INTO world_boss (boss_name, boss_level, max_hp, current_hp, atk, defense, spawn_time, expire_time, status) "
            "VALUES (?, 2, ?, ?, 50, 50, ?, ?, 1)",
            ("测试魔龙", max_hp, current_hp, now, now + expire_delta),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    # ===== 1. 世界Boss并发首击：事务内复查次数/冷却，只产生一条伤害记录 =====

    async def test_world_boss_concurrent_first_attack_single_record(self):
        boss_id = await self._mk_boss(max_hp=1000, current_hp=1000)
        await self._mk_player("wb_c", exp=10000, level=5)
        p = await self._fresh("wb_c")
        r1, r2 = await asyncio.gather(
            self.world_boss.challenge_boss(p),
            self.world_boss.challenge_boss(p),
        )
        self.assertEqual(sum(1 for ok, _ in (r1, r2) if ok), 1, "同一玩家并发首击只能成功一次")
        async with self.db.conn.execute(
            "SELECT COUNT(*), MAX(attack_count) FROM world_boss_damage WHERE boss_id = ? AND user_id = ?",
            (boss_id, "wb_c"),
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 1, "并发首击不得插入重复伤害记录")
        self.assertEqual(row[1], 1)
        async with self.db.conn.execute(
            "SELECT current_hp FROM world_boss WHERE boss_id = ?", (boss_id,)
        ) as cur:
            hp = (await cur.fetchone())[0]
        self.assertEqual(hp, 750, "并发首击只应扣除一次伤害（25% 上限）")

    # ===== 2. 世界Boss每日次数限制与冷却在事务内生效 =====

    async def test_world_boss_daily_limit_and_cooldown(self):
        boss_id = await self._mk_boss(max_hp=1000, current_hp=1000)
        await self._mk_player("wb_d", exp=10000, level=5)
        now = int(time.time())
        today = time.strftime("%Y%m%d")
        self.assertEqual(today, time.strftime("%Y%m%d", time.localtime(now)))
        await self.db.conn.execute(
            "INSERT INTO world_boss_damage (boss_id, user_id, total_damage, attack_count, last_attack_time) "
            "VALUES (?, ?, 100, 3, ?)",
            (boss_id, "wb_d", now - 1000),
        )
        await self.db.conn.commit()
        ok, msg = await self.world_boss.challenge_boss(await self._fresh("wb_d"))
        self.assertFalse(ok)
        self.assertIn("次数已用尽", msg)

        await self.db.conn.execute(
            "UPDATE world_boss_damage SET attack_count = 1, last_attack_time = ? WHERE boss_id = ? AND user_id = ?",
            (now - 10, boss_id, "wb_d"),
        )
        await self.db.conn.commit()
        ok2, msg2 = await self.world_boss.challenge_boss(await self._fresh("wb_d"))
        self.assertFalse(ok2)
        self.assertIn("调息中", msg2)

        await self.db.conn.execute(
            "UPDATE world_boss_damage SET last_attack_time = ? WHERE boss_id = ? AND user_id = ?",
            (now - 301, boss_id, "wb_d"),
        )
        await self.db.conn.commit()
        ok3, msg3 = await self.world_boss.challenge_boss(await self._fresh("wb_d"))
        self.assertTrue(ok3, msg3)

    # ===== 3. 世界Boss击杀结算：单事务发奖/称号/清理并幂等，同步尾刀调用方 =====

    async def test_world_boss_kill_settlement_atomic_and_idempotent(self):
        boss_id = await self._mk_boss(max_hp=100, current_hp=10)
        await self._mk_player("wb_k", gold=0, exp=10000, level=5)
        await self._mk_player("wb_h", gold=0, exp=1000, level=5)
        await self._mk_player("wb_p2", gold=0, exp=1000, level=5)
        await self._mk_player("wb_p3", gold=0, exp=1000, level=5)
        now = int(time.time())
        rows = [
            ("wb_k", 1000, 0, 0),
            ("wb_h", 500, 1, now - 1000),
            ("wb_p2", 100, 1, now - 1000),
            ("wb_p3", 10, 1, now - 1000),
        ]
        for uid, dmg, cnt, ts in rows:
            await self.db.conn.execute(
                "INSERT INTO world_boss_damage (boss_id, user_id, total_damage, attack_count, last_attack_time) "
                "VALUES (?, ?, ?, ?, ?)",
                (boss_id, uid, dmg, cnt, ts),
            )
        await self.db.conn.commit()
        killer = await self._fresh("wb_k")
        killer.gold = 0
        killer.set_storage_ring_items({})
        ok, msg = await self.world_boss.challenge_boss(killer)
        self.assertTrue(ok, msg)
        self.assertIn("世界Boss已被成功击杀", msg)

        fresh_k = await self._fresh("wb_k")
        self.assertEqual(fresh_k.gold, 20000)
        self.assertEqual(fresh_k.title, "灭世魔神")
        self.assertEqual(json.loads(fresh_k.storage_ring_items).get("洗练石"), 2)
        self.assertEqual(killer.gold, 20000, "击杀后应同步调用方灵石")
        self.assertEqual(killer.title, "灭世魔神", "击杀后应同步调用方称号")
        self.assertEqual(json.loads(killer.storage_ring_items).get("洗练石"), 2, "击杀后应同步调用方储物戒")
        self.assertEqual((await self._fresh("wb_h")).gold, 8000)
        self.assertEqual(json.loads((await self._fresh("wb_h")).storage_ring_items).get("洗练石"), 1)
        self.assertEqual((await self._fresh("wb_p2")).gold, 8000)
        self.assertEqual((await self._fresh("wb_p3")).gold, 2000)
        async with self.db.conn.execute(
            "SELECT status FROM world_boss WHERE boss_id = ?", (boss_id,)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 2)

        again = await self.world_boss.settle_boss_kill(boss_id, "wb_k")
        self.assertIn("已结算", again)
        self.assertEqual((await self._fresh("wb_k")).gold, 20000, "重复结算不得重复发奖")
        self.assertEqual((await self._fresh("wb_h")).gold, 8000, "重复结算不得重复发奖")

    # ===== 4. 赌石：不被过期低余额误拒，扣款后同步最新余额 =====

    async def test_gamble_cut_stone_uses_latest_gold_and_syncs(self):
        await self._mk_player("g1", gold=30000)
        stale = await self._fresh("g1")
        stale.gold = 0
        ok, msg = await self.gamble.cut_stone(stale, 1)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("g1")
        self.assertEqual(fresh.gold, 20000)
        self.assertEqual(stale.gold, 20000, "切石后应同步调用方最新余额")
        self.assertIn("20,000", msg)

        await self._mk_player("g2", gold=1000)
        stale2 = await self._fresh("g2")
        stale2.gold = 999999
        ok2, msg2 = await self.gamble.cut_stone(stale2, 1)
        self.assertFalse(ok2)
        self.assertIn("灵石不足", msg2)
        self.assertEqual((await self._fresh("g2")).gold, 1000, "余额不足不得扣款")

    # ===== 5. 黑市：过期低余额不误拒，假货/即食/入包分支均同步调用方 =====

    async def test_gamble_black_market_uses_latest_gold_and_syncs(self):
        rng = random.Random(int(time.strftime("%Y%m%d")))
        today_items = rng.sample(GambleModule._BLACK_MARKET_POOL, 3)
        price = today_items[0]["price"]
        await self._mk_player("bm1", gold=250000)
        stale = await self._fresh("bm1")
        stale.gold = 0
        ok, msg = await self.gamble.buy_black_market(stale, 1)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("bm1")
        self.assertEqual(fresh.gold, 250000 - price)
        self.assertEqual(stale.gold, fresh.gold, "黑市购买后应同步调用方最新余额")

        await self._mk_player("bm2", gold=100)
        stale2 = await self._fresh("bm2")
        stale2.gold = 999999
        ok2, msg2 = await self.gamble.buy_black_market(stale2, 1)
        self.assertFalse(ok2)
        self.assertIn("灵石不足", msg2)
        self.assertEqual((await self._fresh("bm2")).gold, 100, "余额不足不得扣款")

    # ===== 6. 坊市上架：按事务内最新储物戒校验，不被过期空背包误拒 =====

    async def test_auction_list_uses_latest_ring(self):
        await self._mk_player("as1", items={"测试丹材": 1})
        stale = await self._fresh("as1")
        stale.set_storage_ring_items({})
        ok, msg = await self.auction.list_item(stale, "测试丹材", 1, 100)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("as1")
        self.assertEqual(json.loads(fresh.storage_ring_items).get("测试丹材", 0), 0)
        self.assertEqual(json.loads(stale.storage_ring_items).get("测试丹材", 0), 0)
        async with self.db.conn.execute("SELECT COUNT(*) FROM auction_items WHERE seller_id = 'as1'") as cur:
            self.assertEqual((await cur.fetchone())[0], 1)

    # ===== 7. 坊市购买：成交后同步买家余额/储物戒，过期高余额不能透支 =====

    async def test_auction_buy_syncs_buyer_snapshot(self):
        await self._mk_player("bs_s", items={"测试丹材": 1})
        seller = await self._fresh("bs_s")
        ok, msg = await self.auction.list_item(seller, "测试丹材", 1, 100)
        self.assertTrue(ok, msg)
        async with self.db.conn.execute("SELECT id FROM auction_items WHERE seller_id = 'bs_s' ORDER BY id DESC LIMIT 1") as cur:
            aid = (await cur.fetchone())[0]

        await self._mk_player("bs_b", gold=1000)
        stale = await self._fresh("bs_b")
        stale.gold = 0
        stale.set_storage_ring_items({})
        ok2, msg2 = await self.auction.buy_item(stale, aid)
        self.assertTrue(ok2, msg2)
        fresh = await self._fresh("bs_b")
        self.assertEqual(fresh.gold, 900)
        self.assertEqual(json.loads(fresh.storage_ring_items).get("测试丹材"), 1)
        self.assertEqual(stale.gold, 900, "购买后应同步调用方余额")
        self.assertEqual(json.loads(stale.storage_ring_items).get("测试丹材"), 1, "购买后应同步调用方储物戒")

        # 过期高余额快照不能绕过事务内余额校验
        await self._mk_player("bs_s2", items={"测试丹材": 1})
        seller2 = await self._fresh("bs_s2")
        ok3, _ = await self.auction.list_item(seller2, "测试丹材", 1, 500)
        self.assertTrue(ok3)
        async with self.db.conn.execute("SELECT id FROM auction_items WHERE seller_id = 'bs_s2' ORDER BY id DESC LIMIT 1") as cur:
            aid2 = (await cur.fetchone())[0]
        await self._mk_player("bs_b2", gold=100)
        stale2 = await self._fresh("bs_b2")
        stale2.gold = 999999
        ok4, msg4 = await self.auction.buy_item(stale2, aid2)
        self.assertFalse(ok4)
        self.assertIn("灵石不足", msg4)
        self.assertEqual((await self._fresh("bs_b2")).gold, 100, "余额不足不得扣款")
        self.assertEqual((await self._fresh("bs_s2")).gold, 0, "交易失败卖家不得入账")


if __name__ == "__main__":
    unittest.main()
