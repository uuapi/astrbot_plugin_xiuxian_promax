# tests/test_new_gameplay_v3_112_0.py
"""v3.112.0 玩法深化与修正（第五十批）：称号钩子、天骄榜记录、道侣羁绊、战利品拍卖结算、红包领取幽灵防护"""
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
TitleHooks = _imp("managers.title_hooks").TitleHooks
SeasonManager = _imp("managers.season_manager").SeasonManager
MarriageManager = _imp("managers.marriage_manager").MarriageManager
LootAuctionManager = _imp("managers.loot_auction_manager").LootAuctionManager
RedPacketManager = _imp("managers.redpacket_manager").RedPacketManager


class NewGameplayV31120Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31120.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.hooks = TitleHooks(self.db)
        self.season = SeasonManager(self.db)
        self.marriage = MarriageManager(self.db, self.ring)
        self.loot = LootAuctionManager(self.db)
        self.rp = RedPacketManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=5, user_name=None):
        p = Player(
            user_id=uid, user_name=user_name or uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _delete_player(self, uid):
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", (uid,))
        await self.db.conn.commit()

    # ===== 1. 称号钩子：幽灵玩家不能创建行为计数 =====

    async def test_title_hooks_bump_rejects_missing_player(self):
        stale = await self._mk_player("th_ghost")
        await self._delete_player("th_ghost")
        await self.hooks.bump(stale, "enhance_count")
        self.assertIsNone(
            await self.db.ext.get_system_config("title_cnt_enhance_count_th_ghost"),
            "幽灵玩家不得创建称号行为计数",
        )

    # ===== 2. 称号钩子：幽灵玩家不能累加既有行为计数 =====

    async def test_title_hooks_bump_ghost_does_not_increment_existing(self):
        stale = await self._mk_player("th_ghost2")
        key = "title_cnt_forge_count_th_ghost2"
        await self.db.ext.set_system_config(key, "3")
        await self._delete_player("th_ghost2")
        await self.hooks.bump(stale, "forge_count", 2)
        self.assertEqual(await self.db.ext.get_system_config(key), "3")

    # ===== 3. 天骄榜记录：幽灵玩家不能写入赛季修为增量 =====

    async def test_season_record_exp_gain_rejects_missing_player(self):
        now = int(time.time())
        await self.db.ext.set_system_config(
            "season_state",
            json.dumps({"season_no": 1, "start_ts": now, "end_ts": now + 86400}),
        )
        await self._mk_player("ss_ghost")
        await self._delete_player("ss_ghost")
        await self.season.record_exp_gain("ss_ghost", 500)
        self.assertIsNone(
            await self.db.ext.get_system_config("season_exp_1_ss_ghost"),
            "幽灵玩家不得写入天骄榜增量",
        )

    # ===== 4. 天骄榜记录：幽灵玩家不能累加既有赛季增量 =====

    async def test_season_record_exp_gain_ghost_does_not_increment_existing(self):
        now = int(time.time())
        await self.db.ext.set_system_config(
            "season_state",
            json.dumps({"season_no": 1, "start_ts": now, "end_ts": now + 86400}),
        )
        await self._mk_player("ss_ghost2")
        await self.db.ext.set_system_config("season_exp_1_ss_ghost2", "10")
        await self._delete_player("ss_ghost2")
        await self.season.record_exp_gain("ss_ghost2", 500)
        self.assertEqual(
            await self.db.ext.get_system_config("season_exp_1_ss_ghost2"), "10"
        )

    # ===== 5. 道侣羁绊：对方已不存在时不增加真人道侣羁绊 =====

    async def test_marriage_add_bond_skips_missing_partner(self):
        await self._mk_player("mg_a")
        now = int(time.time())
        key = "marriage_mg_a"
        await self.db.ext.set_system_config(
            key,
            json.dumps({"partner_id": "mg_b", "since": now, "bond": 0}, ensure_ascii=False),
        )
        await self.marriage.add_bond("mg_a", "mg_b", 2)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(after.get("bond"), 0, "幽灵道侣不应产生羁绊增长")

    # ===== 6. 道侣羁绊：幽灵玩家自身记录不能累加羁绊 =====

    async def test_marriage_add_bond_ghost_own_record_unchanged(self):
        await self._mk_player("mg_rb")
        await self._mk_player("mg_ga")
        now = int(time.time())
        await self.db.ext.set_system_config(
            "marriage_mg_ga",
            json.dumps({"partner_id": "mg_rb", "since": now, "bond": 0}, ensure_ascii=False),
        )
        await self.db.ext.set_system_config(
            "marriage_mg_rb",
            json.dumps({"partner_id": "mg_ga", "since": now, "bond": 0}, ensure_ascii=False),
        )
        await self._delete_player("mg_ga")
        await self.marriage.add_bond("mg_ga", "mg_rb", 2)
        ghost_rec = json.loads(await self.db.ext.get_system_config("marriage_mg_ga"))
        real_rec = json.loads(await self.db.ext.get_system_config("marriage_mg_rb"))
        self.assertEqual(ghost_rec.get("bond"), 0, "幽灵玩家自身羁绊记录不得增长")
        self.assertEqual(real_rec.get("bond"), 0, "幽灵道侣不应给真人增加羁绊")

    # ===== 7. 战利品拍卖结算：幽灵赢家不再虚报拍品奖励已发放 =====

    async def test_loot_auction_settle_ghost_winner_message(self):
        await self._mk_player("la_ghost_win", gold=10000)
        ok_open, msg_open = await self.loot.open_auction("测试魔龙", 1)
        self.assertTrue(ok_open, msg_open)
        ok_bid, msg_bid = await self.loot.bid(await self._fresh("la_ghost_win"), 3000)
        self.assertTrue(ok_bid, msg_bid)
        await self._delete_player("la_ghost_win")
        state = json.loads(await self.db.ext.get_system_config(self.loot.STATE_KEY))
        state["end_ts"] = int(time.time()) - 1
        await self.db.ext.set_system_config(
            self.loot.STATE_KEY, json.dumps(state, ensure_ascii=False)
        )
        summary = await self.loot.settle()
        self.assertIn("已不存在", summary)
        self.assertIn("未发放", summary)
        self.assertNotIn("（已发放）", summary, "幽灵赢家不应虚报拍品奖励已发放")

    # ===== 8. 战利品拍卖结算：幽灵赢家场景下落选者仍正常退款 =====

    async def test_loot_auction_settle_ghost_winner_still_refunds_runner_up(self):
        await self._mk_player("la_ghost_win2", gold=10000)
        await self._mk_player("la_runner", gold=10000)
        ok_open, msg_open = await self.loot.open_auction("测试魔龙", 1)
        self.assertTrue(ok_open, msg_open)
        ok1, msg1 = await self.loot.bid(await self._fresh("la_runner"), 3000)
        self.assertTrue(ok1, msg1)
        ok2, msg2 = await self.loot.bid(await self._fresh("la_ghost_win2"), 5000)
        self.assertTrue(ok2, msg2)
        await self._delete_player("la_ghost_win2")
        state = json.loads(await self.db.ext.get_system_config(self.loot.STATE_KEY))
        state["end_ts"] = int(time.time()) - 1
        await self.db.ext.set_system_config(
            self.loot.STATE_KEY, json.dumps(state, ensure_ascii=False)
        )
        summary = await self.loot.settle()
        self.assertIn("已不存在", summary)
        self.assertIn("未发放", summary)
        self.assertNotIn("（已发放）", summary)
        runner = await self._fresh("la_runner")
        self.assertEqual(runner.gold, 10000, "落选者托管款应全额退回")

    # ===== 9. 红包领取：幽灵玩家不能触发过期退款/标记红包过期 =====

    async def test_redpacket_grab_rejects_missing_player(self):
        stale = await self._mk_player("rp_grab_ghost")
        await self._mk_player("rp_sender", gold=0)
        now = int(time.time())
        pid = "rp112a"
        state = {
            "sender": "rp_sender", "sender_name": "发红包者",
            "total": 1000, "count": 2, "shares": [500, 500],
            "claimed": {}, "created_at": now - 1000, "expire_ts": now - 10,
        }
        await self.db.ext.set_system_config(
            self.rp._key(pid), json.dumps(state, ensure_ascii=False)
        )
        await self._delete_player("rp_grab_ghost")
        ok, msg = await self.rp.grab(stale, pid)
        self.assertFalse(ok)
        self.assertIn("未找到你的修仙档案", msg)
        after = json.loads(await self.db.ext.get_system_config(self.rp._key(pid)))
        self.assertFalse(after.get("expired"), "幽灵玩家不得触发红包过期结算")
        self.assertEqual((await self._fresh("rp_sender")).gold, 0, "幽灵玩家不得触发过期退款")

    # ===== 10. 红包领取：曾抢过红包的幽灵玩家也返回档案未找到 =====

    async def test_redpacket_grab_ghost_already_claimed_message(self):
        stale = await self._mk_player("rp_grab_ghost2")
        now = int(time.time())
        pid = "rp112b"
        state = {
            "sender": "rp_sender", "sender_name": "发红包者",
            "total": 1000, "count": 2, "shares": [500, 500],
            "claimed": {"0": "rp_grab_ghost2"}, "created_at": now, "expire_ts": now + 300,
        }
        await self.db.ext.set_system_config(
            self.rp._key(pid), json.dumps(state, ensure_ascii=False)
        )
        await self._delete_player("rp_grab_ghost2")
        ok, msg = await self.rp.grab(stale, pid)
        self.assertFalse(ok)
        self.assertIn("未找到你的修仙档案", msg)
        after = json.loads(await self.db.ext.get_system_config(self.rp._key(pid)))
        self.assertEqual(after.get("claimed"), {"0": "rp_grab_ghost2"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
