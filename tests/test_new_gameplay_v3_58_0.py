# tests/test_new_gameplay_v3_58_0.py
"""v3.58.0 新玩法回归测试：组队秘境 / 玩家求购订单簿 / 灵兽血脉觉醒"""
import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

import aiosqlite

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
_mig = _imp("data.migration")
MigrationManager = _mig.MigrationManager
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
TeamRiftManager = _imp("managers.team_rift_manager").TeamRiftManager
BuyOrderManager = _imp("managers.buy_order_manager").BuyOrderManager
PetManager = _imp("managers.pet_manager").PetManager
TeamRiftHandlers = _imp("handlers.team_rift_handlers").TeamRiftHandlers
BuyOrderHandlers = _imp("handlers.buy_order_handlers").BuyOrderHandlers
PetHandlers = _imp("handlers.pet_handlers").PetHandlers


class FakeEvent:
    def __init__(self, uid, text=""):
        self._uid = str(uid)
        self.message_str = text
        self.replies = []
        self.message_obj = SimpleNamespace(message_str=text, message=[])

    def get_sender_id(self):
        return self._uid

    def get_self_id(self):
        return "bot"

    def get_message_str(self):
        return self.message_str

    def plain_result(self, msg):
        self.replies.append(str(msg))
        return str(msg)


class NewGameplayV3580Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3580.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        await self.db.ensure_performance_indexes()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.team = TeamRiftManager(self.db, self.cm, self.ring)
        self.orders = BuyOrderManager(self.db, self.ring, self.cm)
        self.pets = PetManager(self.db, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, level=0, gold=0, exp=0, items=None):
        p = Player(user_id=uid, user_name=uid, level_index=level, gold=gold, experience=exp, hp=1000)
        p.atk = 100
        p.atkpractice = 0
        p.physical_damage = 50
        p.magic_damage = 50
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_pet(self, uid, pet_name="火灵狐", pet_type="火灵狐", level=10):
        await self.db.conn.execute(
            "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) VALUES (?, ?, ?, ?, 0)",
            (uid, pet_name, pet_type, level),
        )
        await self.db.conn.commit()

    async def _order_row(self, oid):
        async with self.db.conn.execute(
            "SELECT * FROM market_buy_orders WHERE id = ?", (oid,)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    # ===== 1. 组队秘境 =====

    async def test_team_rift_create_join_start_rewards_and_real_items(self):
        p1 = await self._mk_player("tr1", level=0, gold=0, exp=0)
        p2 = await self._mk_player("tr2", level=0, gold=0, exp=0)
        ok, msg = await self.team.create_team(p1, 1)
        self.assertTrue(ok, msg)
        tid = await self.db.ext.get_system_config("team_rift_of_tr1")
        self.assertTrue(tid)
        self.assertIn("创建成功", msg)

        ok, msg = await self.team.join_team(p2, tid)
        self.assertTrue(ok, msg)
        self.assertIn("已加入", msg)

        from unittest.mock import patch
        with patch.object(TeamRiftManager, "_roll_pill", return_value=("聚灵丹", 1)):
            ok, msg = await self.team.start_team(p1)
        self.assertTrue(ok, msg)
        self.assertIn("通关", msg)

        f1 = await self._fresh("tr1")
        f2 = await self._fresh("tr2")
        self.assertGreater(f1.experience, 0)
        self.assertGreater(f1.gold, 0)
        self.assertGreater(f2.experience, 0)
        self.assertGreater(f2.gold, 0)
        self.assertIn("丹药背包", msg)
        self.assertGreaterEqual(f1.get_pills_inventory().get("聚灵丹", 0), 1)

        drop_names = {e["name"] for e in TeamRiftManager.RIFT_DROP_TABLE[1]}
        items1 = f1.get_storage_ring_items()
        self.assertEqual(len(items1), 1)
        item_name, item_count = next(iter(items1.items()))
        self.assertIn(item_name, drop_names)
        self.assertIn(item_name, self.cm.items_data, "组队秘境掉落必须是真实配置物品")
        self.assertGreaterEqual(item_count, 1)
        self.assertIn("丹药背包", msg)

        today_key = f"team_rift_daily_tr1_{__import__('time').strftime('%Y%m%d')}"
        self.assertEqual(await self.db.ext.get_system_config(today_key), "1")
        self.assertIsNone(await self.db.ext.get_system_config(f"team_rift_of_tr1"))
        self.assertIsNone(await self.db.ext.get_system_config(f"team_rift_team_{tid}"))

        # 当日再次组队挑战应被每日次数拦截，且队伍保留
        p1 = await self._fresh("tr1")
        p2 = await self._fresh("tr2")
        ok, _ = await self.team.create_team(p1, 1)
        self.assertTrue(ok)
        tid2 = await self.db.ext.get_system_config("team_rift_of_tr1")
        ok, _ = await self.team.join_team(p2, tid2)
        self.assertTrue(ok)
        ok, msg = await self.team.start_team(p1)
        self.assertFalse(ok)
        self.assertIn("今日已挑战", msg)
        self.assertIsNotNone(await self.db.ext.get_system_config(f"team_rift_team_{tid2}"))

    async def test_team_rift_level_capacity_leave_and_disband(self):
        low = await self._mk_player("tl1", level=0)
        p2 = await self._mk_player("tl2", level=5)
        p3 = await self._mk_player("tl3", level=5)
        p4 = await self._mk_player("tl4", level=5)

        ok, msg = await self.team.create_team(low, 2)
        self.assertFalse(ok)
        self.assertIn("境界不足", msg)

        ok, _ = await self.team.create_team(low, 1)
        self.assertTrue(ok)
        tid = await self.db.ext.get_system_config("team_rift_of_tl1")

        ok, _ = await self.team.join_team(p2, tid)
        self.assertTrue(ok)
        ok, _ = await self.team.join_team(p3, tid)
        self.assertTrue(ok)
        ok, msg = await self.team.join_team(p4, tid)
        self.assertFalse(ok)
        self.assertIn("满员", msg)

        ok, msg = await self.team.leave_team(low)
        self.assertTrue(ok, msg)
        self.assertIn("队长已自动传给", msg)
        raw = await self.db.ext.get_system_config(f"team_rift_team_{tid}")
        team_data = json.loads(raw)
        self.assertEqual(team_data["leader"], "tl2")

        ok, _ = await self.team.disband_team(p2)
        self.assertTrue(ok)
        self.assertIsNone(await self.db.ext.get_system_config(f"team_rift_team_{tid}"))
        self.assertIsNone(await self.db.ext.get_system_config("team_rift_of_tl2"))
        self.assertIsNone(await self.db.ext.get_system_config("team_rift_of_tl3"))

        ok, msg = await self.team.join_team(p2, "999999")
        self.assertFalse(ok)
        self.assertIn("不存在", msg)

    async def test_team_rift_concurrent_start_only_once_and_busy_guard(self):
        p1 = await self._mk_player("tc1", level=0)
        p2 = await self._mk_player("tc2", level=0)
        ok, _ = await self.team.create_team(p1, 1)
        self.assertTrue(ok)
        tid = await self.db.ext.get_system_config("team_rift_of_tc1")
        ok, _ = await self.team.join_team(p2, tid)
        self.assertTrue(ok)

        # 队员忙碌时无法开始，且不消耗次数
        await self.db.ext.set_user_busy("tc2", 1, 9999999999)
        ok, msg = await self.team.start_team(p1)
        self.assertFalse(ok)
        self.assertIn("忙碌", msg)
        self.assertIsNotNone(await self.db.ext.get_system_config(f"team_rift_team_{tid}"))
        await self.db.ext.set_user_free("tc2")

        results = await asyncio.gather(
            self.team.start_team(p1), self.team.start_team(p1)
        )
        self.assertEqual(sum(1 for ok, _ in results if ok), 1, "并发开始只能成功一次")
        today_key = f"team_rift_daily_tc1_{__import__('time').strftime('%Y%m%d')}"
        self.assertEqual(await self.db.ext.get_system_config(today_key), "1")
        self.assertIsNone(await self.db.ext.get_system_config("team_rift_of_tc1"))

    async def test_team_rift_drop_tables_use_real_config_items_and_cleanup(self):
        item_names = set(self.cm.items_data)
        pill_names = set(self.cm.pills_data) | set(self.cm.exp_pills_data) | set(self.cm.utility_pills_data)
        for level, table in TeamRiftManager.RIFT_DROP_TABLE.items():
            for entry in table:
                self.assertIn(entry["name"], item_names, f"Lv{level} 掉落 {entry['name']} 不在物品配置中")
        for level, table in TeamRiftManager.PILL_DROP_TABLE.items():
            for entry in table:
                self.assertIn(entry["name"], pill_names, f"Lv{level} 丹药 {entry['name']} 不在丹药配置中")

        await self.db.ext.set_system_config("team_rift_daily_old_20200101", "1")
        await self.db.ext.set_system_config("team_rift_team_12345", "{}")
        await self.db.ext.purge_dated_config_keys(days=8)
        self.assertIsNone(await self.db.ext.get_system_config("team_rift_daily_old_20200101"))
        self.assertIsNotNone(await self.db.ext.get_system_config("team_rift_team_12345"))

    # ===== 2. 玩家求购订单簿 =====

    async def test_buy_order_create_escrow_and_board(self):
        buyer = await self._mk_player("bo1", gold=100000)
        ok, msg = await self.orders.create_order(buyer, "洗练石", 5, 1000)
        self.assertTrue(ok, msg)
        self.assertIn("发布成功", msg)
        fresh = await self._fresh("bo1")
        self.assertEqual(fresh.gold, 95000)
        row = await self._order_row(1)
        self.assertEqual(row["escrow"], 5000)
        self.assertEqual(row["quantity"], 5)
        self.assertEqual(row["filled"], 0)
        self.assertEqual(row["status"], "open")

        board = await self.orders.get_board_text()
        self.assertIn("洗练石", board)
        self.assertIn("#1", board)
        self.assertIn("1,000", board)
        mine = await self.orders.get_my_orders_text(fresh)
        self.assertIn("进行中", mine)
        self.assertIn("剩余托管 5,000", mine)

    async def test_buy_order_create_validation(self):
        poor = await self._mk_player("bv1", gold=100)
        ok, msg = await self.orders.create_order(poor, "洗练石", 5, 1000)
        self.assertFalse(ok)
        self.assertIn("灵石不足", msg)
        self.assertEqual((await self._fresh("bv1")).gold, 100)
        async with self.db.conn.execute("SELECT COUNT(*) FROM market_buy_orders") as cur:
            self.assertEqual((await cur.fetchone())[0], 0)

        rich = await self._mk_player("bv2", gold=100000)
        for args in (
            ("洗练石", 0, 100),
            ("洗练石", 1, 0),
            ("", 1, 100),
            ("聚灵丹", 1, 100),
            ("幽灵材料XYZ", 1, 100),
            ("洗练石", 1, 2_000_000_000),
        ):
            ok, _ = await self.orders.create_order(rich, *args)
            self.assertFalse(ok, f"非法参数应拒绝: {args}")
        self.assertEqual((await self._fresh("bv2")).gold, 100000)

    async def test_buy_order_partial_and_full_fill_with_tax(self):
        buyer = await self._mk_player("bf1", gold=10000)
        seller = await self._mk_player("bf2", gold=0, items={"洗练石": 5})
        ok, _ = await self.orders.create_order(buyer, "洗练石", 5, 1000)
        self.assertTrue(ok)
        self.assertEqual((await self._fresh("bf1")).gold, 5000)

        ok, msg = await self.orders.fill_order(seller, 1, 2)
        self.assertTrue(ok, msg)
        self.assertIn("实得 1,900", msg)
        seller_f = await self._fresh("bf2")
        self.assertEqual(seller_f.gold, 1900)
        self.assertEqual(seller_f.get_storage_ring_items(), {"洗练石": 3})
        row = await self._order_row(1)
        self.assertEqual(row["filled"], 2)
        self.assertEqual(row["escrow"], 3000)
        self.assertEqual(row["status"], "open")

        seller = await self._fresh("bf2")
        ok, msg = await self.orders.fill_order(seller, 1)
        self.assertTrue(ok, msg)
        seller_f = await self._fresh("bf2")
        self.assertEqual(seller_f.gold, 4750)
        self.assertEqual(seller_f.get_storage_ring_items(), {})
        row = await self._order_row(1)
        self.assertEqual(row["filled"], 5)
        self.assertEqual(row["escrow"], 0)
        self.assertEqual(row["status"], "filled")
        self.assertEqual((await self._fresh("bf1")).gold, 5000)

    async def test_buy_order_fill_validation_and_own_order(self):
        buyer = await self._mk_player("bx1", gold=10000)
        seller = await self._mk_player("bx2", gold=0, items={"洗练石": 1})
        ok, _ = await self.orders.create_order(buyer, "洗练石", 5, 1000)
        self.assertTrue(ok)

        ok, msg = await self.orders.fill_order(buyer, 1)
        self.assertFalse(ok)
        self.assertIn("自己", msg)

        ok, msg = await self.orders.fill_order(seller, 1, 2)
        self.assertFalse(ok)
        self.assertIn("不足", msg)
        self.assertEqual((await self._fresh("bx2")).get_storage_ring_items(), {"洗练石": 1})

        ok, msg = await self.orders.fill_order(seller, 1, 6)
        self.assertFalse(ok)
        self.assertIn("仅剩", msg)

        ok, msg = await self.orders.fill_order(seller, 999)
        self.assertFalse(ok)
        self.assertIn("不存在", msg)

        row = await self._order_row(1)
        self.assertEqual(row["filled"], 0)
        self.assertEqual(row["escrow"], 5000)
        self.assertEqual((await self._fresh("bx2")).gold, 0)

    async def test_buy_order_cancel_refunds_remaining(self):
        buyer = await self._mk_player("bc1", gold=10000)
        seller = await self._mk_player("bc2", gold=0, items={"洗练石": 5})
        other = await self._mk_player("bc3", gold=0)
        ok, _ = await self.orders.create_order(buyer, "洗练石", 5, 1000)
        self.assertTrue(ok)
        ok, _ = await self.orders.fill_order(seller, 1, 2)
        self.assertTrue(ok)

        ok, msg = await self.orders.cancel_order(other, 1)
        self.assertFalse(ok)
        self.assertIn("只能取消", msg)

        ok, msg = await self.orders.cancel_order(await self._fresh("bc1"), 1)
        self.assertTrue(ok, msg)
        self.assertIn("3,000", msg)
        self.assertEqual((await self._fresh("bc1")).gold, 8000)
        row = await self._order_row(1)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["escrow"], 0)

        ok, _ = await self.orders.cancel_order(await self._fresh("bc1"), 1)
        self.assertFalse(ok)
        ok, msg = await self.orders.fill_order(await self._fresh("bc2"), 1)
        self.assertFalse(ok)
        self.assertIn("已取消", msg)

    async def test_buy_order_concurrent_fill_and_create(self):
        buyer = await self._mk_player("bk1", gold=10000)
        seller = await self._mk_player("bk2", gold=0, items={"洗练石": 2})
        ok, _ = await self.orders.create_order(buyer, "洗练石", 2, 1000)
        self.assertTrue(ok)
        results = await asyncio.gather(
            self.orders.fill_order(await self._fresh("bk2"), 1, 2),
            self.orders.fill_order(await self._fresh("bk2"), 1, 2),
        )
        self.assertEqual(sum(1 for ok, _ in results if ok), 1, "并发接单只能成交一次")
        seller_f = await self._fresh("bk2")
        self.assertEqual(seller_f.gold, 1900)
        self.assertEqual(seller_f.get_storage_ring_items(), {})
        row = await self._order_row(1)
        self.assertEqual(row["filled"], 2)
        self.assertEqual(row["status"], "filled")

        buyer2 = await self._mk_player("bk3", gold=5000)
        results = await asyncio.gather(
            self.orders.create_order(buyer2, "强化石", 5, 1000),
            self.orders.create_order(buyer2, "强化石", 5, 1000),
        )
        self.assertEqual(sum(1 for ok, _ in results if ok), 1, "并发发布不能双扣托管")
        self.assertEqual((await self._fresh("bk3")).gold, 0)
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM market_buy_orders WHERE buyer_id = 'bk3'"
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 1)

    async def test_migration_v30_and_fresh_table(self):
        self.assertEqual(_mig.LATEST_DB_VERSION, 30)
        async with self.db.conn.execute("PRAGMA table_info(market_buy_orders)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        for col in ("buyer_id", "item_name", "unit_price", "quantity", "filled", "escrow", "status"):
            self.assertIn(col, cols)

        path = os.path.join(self._tmp.name, "v29.db")
        conn = await aiosqlite.connect(path)
        try:
            await _mig._create_all_tables_v2(conn)
            await conn.execute("INSERT INTO db_info (version) VALUES (29)")
            await conn.commit()
            await MigrationManager(conn, None).migrate()
            async with conn.execute("SELECT version FROM db_info") as cur:
                self.assertEqual((await cur.fetchone())[0], 30)
            async with conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='market_buy_orders'"
            ) as cur:
                self.assertIsNotNone(await cur.fetchone(), "v29 升级到 v30 必须创建求购订单表")
        finally:
            await conn.close()

    # ===== 3. 灵兽血脉觉醒 =====

    async def test_pet_awaken_success_cost_and_no_pet(self):
        p1 = await self._mk_player("pa1", gold=100000, items={"洗练石": 5})
        ok, msg = await self.pets.awaken_pet(p1)
        self.assertFalse(ok)
        self.assertIn("还没有灵兽", msg)

        await self._mk_pet("pa1", level=10)
        p1 = await self._fresh("pa1")
        ok, msg = await self.pets.awaken_pet(p1)
        self.assertTrue(ok, msg)
        self.assertIn("1/5", msg)
        fresh = await self._fresh("pa1")
        self.assertEqual(fresh.gold, 80000)
        self.assertEqual(fresh.get_storage_ring_items(), {"洗练石": 3})
        self.assertEqual(await self.pets.get_awaken_level("pa1"), 1)
        pet = await self.pets.get_pet("pa1")
        self.assertEqual(pet["awaken"], 1)

        info = await self.pets.get_awaken_text(fresh)
        self.assertIn("1/5", info)
        self.assertIn("40,000", info)

        # 1→2 需要洗练石4，现有3，应失败且不扣任何资源
        ok, msg = await self.pets.awaken_pet(fresh)
        self.assertFalse(ok)
        self.assertIn("材料不足", msg)
        fresh = await self._fresh("pa1")
        self.assertEqual(fresh.gold, 80000)
        self.assertEqual(fresh.get_storage_ring_items(), {"洗练石": 3})
        self.assertEqual(await self.pets.get_awaken_level("pa1"), 1)

    async def test_pet_awaken_insufficient_gold_and_rollback(self):
        await self._mk_player("pg1", gold=100, items={"洗练石": 2})
        await self._mk_pet("pg1")
        p = await self._fresh("pg1")
        ok, msg = await self.pets.awaken_pet(p)
        self.assertFalse(ok)
        self.assertIn("灵石不足", msg)
        fresh = await self._fresh("pg1")
        self.assertEqual(fresh.gold, 100)
        self.assertEqual(fresh.get_storage_ring_items(), {"洗练石": 2})
        self.assertEqual(await self.pets.get_awaken_level("pg1"), 0)

        await self._mk_player("pg2", gold=100000, items={"洗练石": 1})
        await self._mk_pet("pg2")
        p2 = await self._fresh("pg2")
        ok, msg = await self.pets.awaken_pet(p2)
        self.assertFalse(ok)
        self.assertIn("材料不足", msg)
        fresh2 = await self._fresh("pg2")
        self.assertEqual(fresh2.gold, 100000)
        self.assertEqual(fresh2.get_storage_ring_items(), {"洗练石": 1})

    async def test_pet_awaken_effects_and_max_level(self):
        await self._mk_player("pe1", gold=0)
        await self._mk_pet("pe1", pet_name="火灵狐", pet_type="火灵狐", level=10)
        pet0 = await self.pets.get_pet("pe1")
        eff0 = self.pets.get_pet_combat_effects(pet0)
        rate0, dmg0 = await self.pets.get_coop_profile(pet0, "pe1")

        await self.db.ext.set_system_config("pet_awaken_pe1", "5")
        pet5 = await self.pets.get_pet("pe1")
        eff5 = self.pets.get_pet_combat_effects(pet5)
        rate5, dmg5 = await self.pets.get_coop_profile(pet5, "pe1")
        self.assertAlmostEqual(eff5["crit_rate"], eff0["crit_rate"] * 1.5, places=6)
        self.assertAlmostEqual(dmg5, dmg0 * 1.5, places=6)
        self.assertGreater(rate5, rate0)
        self.assertLessEqual(rate5, 1.0)

        await self._mk_player("pe2", gold=0)
        await self._mk_pet("pe2", pet_name="噬金鼠", pet_type="噬金鼠", level=10)
        await self.db.ext.set_system_config("pet_awaken_pe2", "5")
        self.assertAlmostEqual(await self.pets.get_gold_bonus("pe2"), 0.15, places=6)

        # 非法值自愈/钳制
        await self.db.ext.set_system_config("pet_awaken_pe1", "abc")
        self.assertEqual(await self.pets.get_awaken_level("pe1"), 0)
        await self.db.ext.set_system_config("pet_awaken_pe1", "99")
        self.assertEqual(await self.pets.get_awaken_level("pe1"), 5)

        p = await self._mk_player("pe3", gold=999999, items={
            "洗练石": 20, "强化石": 10, "空间石": 10, "护府令": 5, "护体符": 5,
        })
        await self._mk_pet("pe3")
        await self.db.ext.set_system_config("pet_awaken_pe3", "5")
        p = await self._fresh("pe3")
        ok, msg = await self.pets.awaken_pet(p)
        self.assertFalse(ok)
        self.assertIn("最高", msg)
        fresh = await self._fresh("pe3")
        self.assertEqual(fresh.gold, 999999)
        self.assertEqual(fresh.get_storage_ring_items().get("洗练石"), 20)

    async def test_pet_release_clears_awaken(self):
        await self._mk_player("pr1", gold=0)
        await self._mk_pet("pr1")
        await self.db.ext.set_system_config("pet_awaken_pr1", "2")
        p = await self._fresh("pr1")
        ok, msg = await self.pets.release_pet(p)
        self.assertTrue(ok, msg)
        self.assertEqual(await self.pets.get_awaken_level("pr1"), 0)
        self.assertIsNone(await self.db.ext.get_system_config("pet_awaken_pr1"))

    # ===== 4. Handler 指令解析 =====

    async def test_handlers_team_rift_buy_order_and_pet_awaken(self):
        await self._mk_player("h1", level=0, gold=100000, items={"洗练石": 2})
        await self._mk_player("h2", level=0, gold=0)
        trh = TeamRiftHandlers(self.db, self.team)
        ev1 = FakeEvent("h1", "组队秘境 创建 1")
        async for _ in trh.handle_team_rift(ev1, "创建 1"):
            pass
        self.assertIn("创建成功", ev1.replies[-1])
        tid = await self.db.ext.get_system_config("team_rift_of_h1")

        ev2 = FakeEvent("h2", f"组队秘境 加入 {tid}")
        async for _ in trh.handle_team_rift(ev2, f"加入 {tid}"):
            pass
        self.assertIn("已加入", ev2.replies[-1])

        ev3 = FakeEvent("h1", "组队秘境 开始")
        async for _ in trh.handle_team_rift(ev3, "开始"):
            pass
        self.assertIn("通关", ev3.replies[-1])

        boh = BuyOrderHandlers(self.db, self.orders)
        ev4 = FakeEvent("h1", "求购 发布 洗练石 1 100")
        async for _ in boh.handle_order(ev4, "发布 洗练石 1 100"):
            pass
        self.assertIn("发布成功", ev4.replies[-1])
        ev5 = FakeEvent("h1", "求购 查看")
        async for _ in boh.handle_order(ev5, "查看"):
            pass
        self.assertIn("洗练石", ev5.replies[-1])

        await self._mk_pet("h2")
        await self.db.ext.set_system_config("pet_awaken_h2", "0")
        await self.db.update_player_fields("h2", storage_ring_items="{}", gold=100000)
        ph = PetHandlers(self.db, self.pets)
        ev6 = FakeEvent("h2", "灵兽觉醒")
        async for _ in ph.handle_awaken(ev6, ""):
            pass
        self.assertIn("0/5", ev6.replies[-1])
        ev7 = FakeEvent("h2", "灵兽觉醒 突破")
        async for _ in ph.handle_awaken(ev7, "突破"):
            pass
        self.assertIn("材料不足", ev7.replies[-1])


if __name__ == "__main__":
    unittest.main()
