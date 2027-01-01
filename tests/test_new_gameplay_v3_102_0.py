# tests/test_new_gameplay_v3_102_0.py
"""v3.102.0 玩法深化与修正（第四十批）：签到里程碑/灵眼抢占/藏宝图/群灵植园/坊市幽灵玩家与卖家防护"""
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
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
CheckinMilestoneManager = _imp("managers.checkin_milestone").CheckinMilestoneManager
SpiritEyeManager = _imp("managers.spirit_eye_manager").SpiritEyeManager
TreasureMapManager = _imp("managers.treasure_map_manager").TreasureMapManager
GardenModule = _imp("managers.group_garden_manager")
GroupGardenManager = GardenModule.GroupGardenManager
AuctionManager = _imp("managers.auction_manager").AuctionManager


class NewGameplayV31020Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31020.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.checkin = CheckinMilestoneManager(self.db)
        self.eye = SpiritEyeManager(self.db)
        self.treasure = TreasureMapManager(self.db, self.ring)
        self.garden = GroupGardenManager(self.db)
        self.auction = AuctionManager(self.db, self.ring, self.cm)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, items=None, user_name=None):
        p = Player(
            user_id=uid, user_name=user_name or uid, level_index=5,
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

    # ===== 1. 签到里程碑：玩家缺失时不累计签到次数 =====

    async def test_checkin_milestone_missing_player_no_count(self):
        await self._mk_player("ck_gone1", gold=0)
        stale = await self._fresh("ck_gone1")
        await self._delete_player("ck_gone1")
        tag = self.checkin._month_tag()
        msg = await self.checkin.on_checkin(stale)
        self.assertEqual(msg, "")
        self.assertIsNone(
            await self.db.ext.get_system_config(f"ckms_ck_gone1_{tag}"),
            "幽灵玩家不应累计本月签到次数",
        )
        self.assertIsNone(
            await self.db.ext.get_system_config(f"ckms_claimed_ck_gone1_{tag}")
        )
        self.assertEqual(stale.gold, 0)

    # ===== 2. 签到里程碑：玩家缺失时不占档位/不虚报奖励 =====

    async def test_checkin_milestone_missing_player_no_claim(self):
        await self._mk_player("ck_gone2", gold=100)
        tag = self.checkin._month_tag()
        await self.db.ext.set_system_config(f"ckms_ck_gone2_{tag}", "6")
        stale = await self._fresh("ck_gone2")
        await self._delete_player("ck_gone2")
        msg = await self.checkin.on_checkin(stale)
        self.assertEqual(msg, "")
        self.assertEqual(
            await self.db.ext.get_system_config(f"ckms_ck_gone2_{tag}"), "6",
            "玩家缺失时签到次数不得推进",
        )
        self.assertIsNone(
            await self.db.ext.get_system_config(f"ckms_claimed_ck_gone2_{tag}"),
            "玩家缺失时不得占用档位领取标记",
        )
        self.assertEqual(stale.gold, 100)

    # ===== 3. 灵眼抢占：幽灵玩家不能占据灵眼 =====

    async def test_spirit_eye_claim_rejects_missing_player(self):
        await self._mk_player("eye_ghost")
        stale = await self._fresh("eye_ghost")
        await self._delete_player("eye_ghost")
        ok, _ = await self.eye.spawn_spirit_eye()
        self.assertTrue(ok)
        available = await self.eye.get_available_spirit_eyes()
        eye_id = available[0]["eye_id"]
        ok, msg = await self.eye.claim_spirit_eye(stale, eye_id)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT owner_id FROM spirit_eyes WHERE eye_id = ?", (eye_id,)
        ) as cur:
            row = await cur.fetchone()
        self.assertIsNone(row[0], "幽灵玩家不应占据灵眼")

    # ===== 4. 灵眼抢占：占用者道号取事务内最新玩家名 =====

    async def test_spirit_eye_claim_uses_fresh_name(self):
        await self._mk_player("eye_name", user_name="真名道友")
        stale = await self._fresh("eye_name")
        stale.user_name = "过期旧名"
        ok, _ = await self.eye.spawn_spirit_eye()
        self.assertTrue(ok)
        available = await self.eye.get_available_spirit_eyes()
        eye_id = available[0]["eye_id"]
        ok, msg = await self.eye.claim_spirit_eye(stale, eye_id)
        self.assertTrue(ok, msg)
        async with self.db.conn.execute(
            "SELECT owner_name FROM spirit_eyes WHERE eye_id = ?", (eye_id,)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], "真名道友", "灵眼占用者道号应取事务内最新玩家数据")

    # ===== 5. 藏宝图合成：玩家缺失时拒绝，不扣碎片不产图 =====

    async def test_treasure_map_synth_rejects_missing_player(self):
        await self._mk_player("tm_synth_ghost")
        await self.db.ext.set_system_config(self.treasure._frag_key("tm_synth_ghost"), "5")
        stale = await self._fresh("tm_synth_ghost")
        await self._delete_player("tm_synth_ghost")
        ok, msg = await self.treasure.synth(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertEqual(
            await self.treasure.get_frags("tm_synth_ghost"), 5,
            "幽灵玩家合成不得扣除碎片",
        )
        self.assertEqual(await self.treasure.get_maps("tm_synth_ghost"), 0)

    # ===== 6. 藏宝图探寻：玩家缺失时拒绝，不吞藏宝图 =====

    async def test_treasure_map_explore_rejects_missing_player(self):
        await self._mk_player("tm_exp_ghost", gold=1000)
        await self.db.ext.set_system_config(self.treasure._map_key("tm_exp_ghost"), "1")
        stale = await self._fresh("tm_exp_ghost")
        await self._delete_player("tm_exp_ghost")
        ok, msg = await self.treasure.explore(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertEqual(
            await self.treasure.get_maps("tm_exp_ghost"), 1,
            "幽灵玩家探寻不得消耗藏宝图",
        )
        self.assertEqual(stale.gold, 1000)

    # ===== 7. 群灵植园种植：幽灵玩家不能占园种植 =====

    async def test_group_garden_plant_rejects_missing_player(self):
        await self._mk_player("gg_plant_ghost")
        stale = await self._fresh("gg_plant_ghost")
        await self._delete_player("gg_plant_ghost")
        ok, msg = await self.garden.plant("g102_plant", stale, "青凝草")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(await self.garden.get_garden("g102_plant"))

    # ===== 8. 群灵植园照料：幽灵玩家不推进进度、不消耗每日次数 =====

    async def test_group_garden_tend_rejects_missing_player(self):
        await self._mk_player("gg_tend_real")
        await self._mk_player("gg_tend_ghost")
        stale = await self._fresh("gg_tend_ghost")
        await self._delete_player("gg_tend_ghost")
        garden = {
            "crop": "青凝草", "planted_at": int(time.time()) - 100,
            "planted_by": "gg_tend_real", "planted_name": "gg_tend_real",
            "contributors": {"gg_tend_real": 1}, "ready": False,
        }
        await self.db.ext.set_system_config(
            "garden_g102_tend", json.dumps(garden, ensure_ascii=False)
        )
        ok, msg = await self.garden.tend("g102_tend", stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = await self.garden.get_garden("g102_tend")
        self.assertEqual(after.get("contributors"), {"gg_tend_real": 1})
        limit_key = f"garden_tend_gg_tend_ghost_{GardenModule._today()}"
        self.assertIsNone(
            await self.db.ext.get_system_config(limit_key),
            "幽灵玩家照料不得占用每日次数",
        )

    # ===== 9. 群灵植园收取：幽灵不可收取，幽灵贡献不占份额 =====

    async def test_group_garden_harvest_ghost_caller_and_contributor(self):
        await self._mk_player("gg_real1", gold=0)
        await self._mk_player("gg_real2", gold=0)
        await self._mk_player("gg_harvest_ghost", gold=0)
        stale = await self._fresh("gg_harvest_ghost")
        await self._delete_player("gg_harvest_ghost")
        ready = {
            "crop": "青凝草", "planted_at": int(time.time()) - 100,
            "planted_by": "gg_real1", "planted_name": "gg_real1",
            "contributors": {
                "gg_real1": 1, "gg_real2": 1, "gg_harvest_ghost": 1,
            },
            "ready": True,
        }
        await self.db.ext.set_system_config(
            "garden_g102_harvest", json.dumps(ready, ensure_ascii=False)
        )
        ok, msg = await self.garden.harvest("g102_harvest", stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertTrue((await self.garden.get_garden("g102_harvest")).get("ready"),
                        "幽灵玩家不得收取灵园")

        real1 = await self._fresh("gg_real1")
        ok, msg = await self.garden.harvest("g102_harvest", real1)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("gg_real1")).gold, 4000,
                         "幽灵贡献不计入总人次，真实照料者应平分 8000 灵石池")
        self.assertEqual((await self._fresh("gg_real2")).gold, 4000)
        self.assertIn("本次共 2 人次协力", msg)

    # ===== 10. 坊市购买：卖家已删号时拒绝成交，不扣买家灵石 =====

    async def test_auction_buy_rejects_missing_seller(self):
        await self._mk_player("ac_seller", items={"测试丹材": 1})
        seller = await self._fresh("ac_seller")
        ok, msg = await self.auction.list_item(seller, "测试丹材", 1, 100)
        self.assertTrue(ok, msg)
        async with self.db.conn.execute(
            "SELECT id FROM auction_items WHERE seller_id = 'ac_seller' ORDER BY id DESC LIMIT 1"
        ) as cur:
            aid = (await cur.fetchone())[0]
        await self._mk_player("ac_buyer", gold=1000)
        buyer = await self._fresh("ac_buyer")
        await self._delete_player("ac_seller")
        ok, msg = await self.auction.buy_item(buyer, aid)
        self.assertFalse(ok)
        self.assertIn("卖家", msg)
        fresh_buyer = await self._fresh("ac_buyer")
        self.assertEqual(fresh_buyer.gold, 1000, "卖家缺失时不得扣除买家灵石")
        self.assertNotIn("测试丹材", fresh_buyer.get_storage_ring_items())
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM auction_items WHERE id = ?", (aid,)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 1, "卖家缺失时商品不得被删除")


if __name__ == "__main__":
    unittest.main()
