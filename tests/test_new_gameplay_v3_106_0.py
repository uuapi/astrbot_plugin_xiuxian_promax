# tests/test_new_gameplay_v3_106_0.py
"""v3.106.0 玩法深化与修正（第四十四批）：灵茶会离开、结义加入/创建、封号台/战利品拍卖行竞价、顿悟幽灵防护"""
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
TeaPartyManager = _imp("managers.tea_party_manager").TeaPartyManager
BrotherhoodManager = _imp("managers.brotherhood_manager").BrotherhoodManager
TitleAuctionManager = _imp("managers.title_auction_manager").TitleAuctionManager
LootAuctionManager = _imp("managers.loot_auction_manager").LootAuctionManager
EnlightenManager = _imp("managers.enlighten_manager").EnlightenManager


class NewGameplayV31060Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31060.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.tea = TeaPartyManager(self.db)
        self.brotherhood = BrotherhoodManager(self.db)
        self.title = TitleAuctionManager(self.db)
        self.loot = LootAuctionManager(self.db)
        self.enlighten = EnlightenManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=5, items=None, user_name=None):
        p = Player(
            user_id=uid, user_name=user_name or uid, level_index=level,
            gold=gold, experience=exp,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _delete_player(self, uid):
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", (uid,))
        await self.db.conn.commit()

    # ===== 1. 灵茶会离开：幽灵举办者不能取消茶会 =====

    async def test_tea_party_host_leave_rejects_missing_player(self):
        await self._mk_player("tp_host", gold=5000)
        host = await self._fresh("tp_host")
        ok, msg = await self.tea.host("g106", host, "清心茶")
        self.assertTrue(ok, msg)
        key = self.tea._state_key("g106")
        stale = await self._fresh("tp_host")
        await self._delete_player("tp_host")
        ok, msg = await self.tea.leave("g106", stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNotNone(
            await self.db.ext.get_system_config(key), "幽灵举办者不得取消灵茶会"
        )
        party = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(party.get("host"), "tp_host")

    # ===== 2. 灵茶会离开：幽灵成员不能离席 =====

    async def test_tea_party_member_leave_rejects_missing_player(self):
        await self._mk_player("tp_host2", gold=5000)
        await self._mk_player("tp_guest")
        host = await self._fresh("tp_host2")
        guest = await self._fresh("tp_guest")
        ok, msg = await self.tea.host("g106b", host, "清心茶")
        self.assertTrue(ok, msg)
        ok, msg = await self.tea.join("g106b", guest)
        self.assertTrue(ok, msg)
        key = self.tea._state_key("g106b")
        stale = await self._fresh("tp_guest")
        await self._delete_player("tp_guest")
        ok, msg = await self.tea.leave("g106b", stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        party = json.loads(await self.db.ext.get_system_config(key))
        self.assertIn("tp_guest", party.get("members", {}), "幽灵成员不得离开灵茶会")

    # ===== 3. 结义加入：幽灵玩家不能占结义名额 =====

    async def test_brotherhood_join_rejects_missing_player(self):
        await self._mk_player("bhj_leader")
        now = int(time.time())
        data = {
            "id": "bhj1", "name": "桃源分社", "leader": "bhj_leader", "yixi": 0,
            "members": {"bhj_leader": {"name": "bhj_leader", "joined": now}},
            "created": now,
        }
        data_key = f"{self.brotherhood.DATA_PREFIX}bhj1"
        await self.db.ext.set_system_config(data_key, json.dumps(data, ensure_ascii=False))
        await self.db.ext.set_system_config(f"{self.brotherhood.OF_PREFIX}bhj_leader", "bhj1")
        await self.db.ext.set_system_config(f"{self.brotherhood.NAME_PREFIX}桃源分社", "bhj1")
        await self._mk_player("bhj_ghost")
        stale = await self._fresh("bhj_ghost")
        await self._delete_player("bhj_ghost")
        ok, msg = await self.brotherhood.join_brotherhood(stale, "桃源分社")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(data_key))
        self.assertNotIn("bhj_ghost", after.get("members", {}), "幽灵玩家不得加入结义")
        self.assertIsNone(
            await self.db.ext.get_system_config(f"{self.brotherhood.OF_PREFIX}bhj_ghost")
        )

    # ===== 4. 结义创建：幽灵玩家不能创建结义/占名称 =====

    async def test_brotherhood_create_rejects_missing_player(self):
        await self._mk_player("bhc_ghost", gold=5000)
        stale = await self._fresh("bhc_ghost")
        await self._delete_player("bhc_ghost")
        ok, msg = await self.brotherhood.create_brotherhood(stale, "幽灵结义")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(
            await self.db.ext.get_system_config(f"{self.brotherhood.NAME_PREFIX}幽灵结义")
        )
        self.assertIsNone(
            await self.db.ext.get_system_config(f"{self.brotherhood.OF_PREFIX}bhc_ghost")
        )

    # ===== 5. 封号台竞价：幽灵玩家不能竞拍封号 =====

    async def test_title_auction_rejects_missing_player(self):
        goods = self.title._goods()
        target = goods[0]
        ghost = Player(user_id="ta_ghost", user_name="ta_ghost", gold=999999)
        ghost.set_storage_ring_items({})
        ghost.set_pills_inventory({})
        ok, msg = await self.title.bid(ghost, target["idx"])
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        owner_key = self.title._owner_key(self.title._month(), target["idx"])
        self.assertIsNone(await self.db.ext.get_system_config(owner_key))

    # ===== 6. 封号台竞价：成交记录使用事务内最新道号 =====

    async def test_title_auction_uses_fresh_buyer_name(self):
        goods = self.title._goods()
        target = goods[1]
        await self._mk_player("ta_fresh", gold=500000, user_name="真名买家")
        stale = await self._fresh("ta_fresh")
        stale.user_name = "过期旧名"
        ok, msg = await self.title.bid(stale, target["idx"])
        self.assertTrue(ok, msg)
        owner_key = self.title._owner_key(self.title._month(), target["idx"])
        owner = json.loads(await self.db.ext.get_system_config(owner_key))
        self.assertEqual(owner.get("buyer_name"), "真名买家",
                         "封号成交记录应取事务内最新玩家道号")
        self.assertEqual(owner.get("buyer"), "ta_fresh")

    # ===== 7. 战利品拍卖：幽灵玩家不能出价托管 =====

    async def test_loot_auction_bid_rejects_missing_player(self):
        ok, msg = await self.loot.open_auction("测试魔龙", 1)
        self.assertTrue(ok, msg)
        ghost = Player(user_id="la_ghost", user_name="la_ghost", gold=100000)
        ghost.set_storage_ring_items({})
        ghost.set_pills_inventory({})
        ok, msg = await self.loot.bid(ghost, 5000)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        state = await self.loot._load_state()
        self.assertEqual(state.get("bids"), {}, "幽灵玩家不得写入竞价记录")

    # ===== 8. 战利品拍卖：出价记录与提示使用事务内最新道号 =====

    async def test_loot_auction_bid_uses_fresh_bidder_name(self):
        ok, msg = await self.loot.open_auction("测试魔龙", 1)
        self.assertTrue(ok, msg)
        await self._mk_player("la_fresh", gold=100000, user_name="真名竞价者")
        stale = await self._fresh("la_fresh")
        stale.user_name = "过期旧名"
        ok, msg = await self.loot.bid(stale, 5000)
        self.assertTrue(ok, msg)
        self.assertIn("真名竞价者", msg)
        self.assertNotIn("过期旧名", msg)
        state = await self.loot._load_state()
        self.assertEqual(state["bids"]["la_fresh"]["name"], "真名竞价者")
        self.assertEqual((await self._fresh("la_fresh")).gold, 95000)
        self.assertEqual(stale.gold, 95000)

    # ===== 9. 顿悟：幽灵玩家不能触发顿悟/占每日名额 =====

    async def test_enlighten_rejects_missing_player(self):
        await self._mk_player("en_ghost")
        stale = await self._fresh("en_ghost")
        await self._delete_player("en_ghost")
        with patch("random.random", return_value=0.0), \
                patch("random.choices", return_value=[2.0]):
            mult, msg = await self.enlighten.roll_enlighten(stale)
        self.assertEqual(mult, 1.0)
        self.assertEqual(msg, "")
        self.assertIsNone(
            await self.db.ext.get_system_config(self.enlighten._daily_key("en_ghost"))
        )
        self.assertIsNone(
            await self.db.ext.get_system_config(self.enlighten._daoxin_key("en_ghost"))
        )

    # ===== 10. 顿悟：幽灵玩家不能累加已有道心 =====

    async def test_enlighten_missing_player_keeps_daoxin(self):
        await self._mk_player("en_ghost2")
        await self.db.ext.set_system_config(self.enlighten._daoxin_key("en_ghost2"), "5")
        stale = await self._fresh("en_ghost2")
        await self._delete_player("en_ghost2")
        with patch("random.random", return_value=0.0), \
                patch("random.choices", return_value=[3.0]):
            mult, msg = await self.enlighten.roll_enlighten(stale)
        self.assertEqual(mult, 1.0)
        self.assertEqual(msg, "")
        self.assertEqual(
            await self.db.ext.get_system_config(self.enlighten._daoxin_key("en_ghost2")),
            "5",
            "幽灵玩家不得累加道心",
        )
        self.assertIsNone(
            await self.db.ext.get_system_config(self.enlighten._daily_key("en_ghost2"))
        )


if __name__ == "__main__":
    unittest.main()
