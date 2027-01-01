# tests/test_new_gameplay_v3_85_0.py
"""v3.85.0 玩法深化与修正（第二十三批）：仙侣结契/仙灵道侣/师德商店/拜师事务与快照同步"""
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
MarriageManager = _imp("managers.marriage_manager").MarriageManager
SocialManager = _imp("managers.social_manager").SocialManager


class NewGameplayV3850Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3850.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.marriage = MarriageManager(self.db, self.ring)
        self.social = SocialManager(self.db, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, level=0, gold=0, exp=0, virtue=0):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        p.permanent_bonus = "{}"
        await self.db.create_player(p)
        await self.db.update_player_fields(
            uid, level_index=level, gold=gold, experience=exp,
            virtue_points=virtue, permanent_bonus="{}",
        )
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _add_land(self, uid, gold_per_hour=100, last_collect_time=None, furniture="[]"):
        now = int(time.time())
        last_collect_time = now - 7200 if last_collect_time is None else last_collect_time
        await self.db.conn.execute(
            "INSERT INTO blessed_lands (user_id, land_type, land_name, level, exp_bonus, "
            "gold_per_hour, last_collect_time, furniture) VALUES (?, 1, '小洞天', 1, 0.05, ?, ?, ?)",
            (uid, gold_per_hour, last_collect_time, furniture),
        )
        await self.db.conn.commit()

    @staticmethod
    def _titles(player):
        try:
            data = json.loads(player.permanent_bonus or "{}")
        except (TypeError, ValueError):
            return {}
        owned = data.get("titles", {}) if isinstance(data, dict) else {}
        return owned if isinstance(owned, dict) else {}

    # ===== 1. 玩家结契：请求写入与礼金扣款同事务，余额/修为快照同步 =====

    async def test_marriage_propose_transaction_and_sync(self):
        a = await self._mk_player("mp_a", gold=100000)
        b = await self._mk_player("mp_b", gold=100000)
        a.gold = 0  # 过期低余额快照
        ok, msg = await self.marriage.propose(a, b)
        self.assertTrue(ok, msg)
        self.assertIn("结契请求已送达", msg)
        fresh = await self._fresh("mp_a")
        self.assertEqual(fresh.gold, 95000)
        self.assertEqual(a.gold, 95000, "发起结契后应同步调用方余额")
        req = await self.marriage._load_req("mp_b")
        self.assertIsInstance(req, dict)
        self.assertEqual(req.get("proposer_id"), "mp_a")

    async def test_marriage_propose_rolls_back_on_write_error(self):
        a = await self._mk_player("mp_rb", gold=100000)
        b = await self._mk_player("mp_rb_t", gold=100000)
        with patch.object(self.db.ext, "set_system_config",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            ok, msg = await self.marriage.propose(a, b)
        self.assertFalse(ok)
        self.assertIn("失败", msg)
        self.assertEqual((await self._fresh("mp_rb")).gold, 100000,
                         "请求写入失败必须回滚礼金")
        self.assertEqual(a.gold, 100000)
        self.assertIsNone(await self.marriage._load_req("mp_rb_t"))

    async def test_marriage_propose_insufficient_uses_fresh_balance(self):
        a = await self._mk_player("mp_poor", gold=1000)
        b = await self._mk_player("mp_poor_t", gold=100000)
        a.gold = 50000  # 过期虚高快照
        ok, msg = await self.marriage.propose(a, b)
        self.assertFalse(ok)
        self.assertIn("1,000", msg)
        self.assertNotIn("50,000", msg)
        self.assertEqual((await self._fresh("mp_poor")).gold, 1000)
        self.assertIsNone(await self.marriage._load_req("mp_poor_t"))

    async def test_marriage_accept_syncs_caller_experience(self):
        a = await self._mk_player("ma_a", gold=100000)
        b = await self._mk_player("ma_b", gold=100000)
        ok, msg = await self.marriage.propose(a, b)
        self.assertTrue(ok, msg)
        b_stale = await self._fresh("ma_b")
        b_stale.experience = 0
        ok, msg = await self.marriage.accept(b_stale)
        self.assertTrue(ok, msg)
        self.assertIn("结契礼成", msg)
        fresh_b = await self._fresh("ma_b")
        fresh_a = await self._fresh("ma_a")
        self.assertEqual(fresh_b.experience, 20000)
        self.assertEqual(b_stale.experience, 20000, "接受结契后应同步调用方修为")
        self.assertEqual(fresh_a.experience, 20000)
        self.assertEqual((await self.marriage._load_marriage("ma_a")).get("partner_id"), "ma_b")
        self.assertEqual((await self.marriage._load_marriage("ma_b")).get("partner_id"), "ma_a")
        self.assertIsNone(await self.marriage._load_req("ma_b"))

    # ===== 2. 仙灵道侣：结缘/共修/代收事务化与最新快照 =====

    async def test_social_bond_companion_uses_fresh_level_gold_and_sync(self):
        await self._mk_player("sc_bond", level=3, gold=60000)
        stale = await self._fresh("sc_bond")
        stale.level_index = 0  # 过期低境界快照
        stale.gold = 0
        ok, msg = await self.social.bond_companion(stale, "青璃")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("sc_bond")
        self.assertEqual(fresh.gold, 10000)
        self.assertEqual(stale.gold, 10000, "结缘仙灵后应同步调用方余额")
        comp = await self.social.get_companion("sc_bond")
        self.assertEqual(comp.get("npc_id"), "青璃")

        poor = await self._mk_player("sc_poor", level=3, gold=100)
        poor.gold = 999999
        ok, msg = await self.social.bond_companion(poor, "白芷")
        self.assertFalse(ok)
        self.assertIn("50,000", msg)
        self.assertEqual((await self._fresh("sc_poor")).gold, 100)
        self.assertIsNone(await self.social.get_companion("sc_poor"))

    async def test_social_bond_companion_concurrent_single_winner(self):
        await self._mk_player("sc_race", level=3, gold=100000)
        p1 = await self._fresh("sc_race")
        p2 = await self._fresh("sc_race")
        r1, r2 = await asyncio.gather(
            self.social.bond_companion(p1, "青璃"),
            self.social.bond_companion(p2, "白芷"),
        )
        self.assertEqual(sum(1 for ok, _ in (r1, r2) if ok), 1)
        fresh = await self._fresh("sc_race")
        self.assertEqual(fresh.gold, 50000, "并发结缘只能扣款一次")
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM npc_partners WHERE user_id = ?", ("sc_race",)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 1)

    async def test_social_daily_commune_transactional_and_sync(self):
        await self._mk_player("sc_com", level=10, exp=0)
        await self.db.conn.execute(
            "INSERT INTO npc_partners (user_id, npc_id, bond, daily_time, created_at) "
            "VALUES (?, '青璃', 0, 0, ?)",
            ("sc_com", int(time.time())),
        )
        await self.db.conn.commit()
        stale = await self._fresh("sc_com")
        stale.level_index = 0  # 过期低境界快照
        stale.experience = 0
        expected_exp = int(1500 * (1 + 10 // 5) * 1.1)
        ok, msg = await self.social.daily_commune(stale)
        self.assertTrue(ok, msg)
        self.assertIn(f"+{expected_exp:,}", msg)
        fresh = await self._fresh("sc_com")
        self.assertEqual(fresh.experience, expected_exp)
        self.assertEqual(stale.experience, expected_exp, "共修后应同步调用方修为")
        comp = await self.social.get_companion("sc_com")
        self.assertEqual(comp.get("bond"), 8)
        ok2, msg2 = await self.social.daily_commune(stale)
        self.assertFalse(ok2)
        self.assertIn("今日已", msg2)

    async def test_social_daily_commune_rolls_back_on_reward_failure(self):
        p = await self._mk_player("sc_com_rb", level=5, exp=0)
        await self.db.conn.execute(
            "INSERT INTO npc_partners (user_id, npc_id, bond, daily_time, created_at) "
            "VALUES (?, '青璃', 0, 0, ?)",
            ("sc_com_rb", int(time.time())),
        )
        await self.db.conn.commit()
        with patch.object(self.db, "add_player_exp",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            with self.assertRaises(RuntimeError):
                await self.social.daily_commune(p)
        comp = await self.social.get_companion("sc_com_rb")
        self.assertEqual(comp.get("bond"), 0, "修为发放失败不得累加情缘")
        self.assertEqual(comp.get("daily_time"), 0, "修为发放失败不得占用当日次数")

    async def test_social_companion_collect_land_atomic_and_sync(self):
        await self._mk_player("sc_land", gold=0)
        await self.db.conn.execute(
            "INSERT INTO npc_partners (user_id, npc_id, bond, daily_time, created_at) "
            "VALUES (?, '青璃', 3, 0, ?)",
            ("sc_land", int(time.time())),
        )
        await self.db.conn.commit()
        await self._add_land("sc_land", gold_per_hour=100, furniture='["灵泉假山"]')
        stale = await self._fresh("sc_land")
        stale.gold = 99999  # 过期高余额快照
        ok, msg = await self.social.companion_collect_land(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("sc_land")
        self.assertEqual(fresh.gold, 176)  # 100*2*1.1=220，玩家分成 80%=176
        self.assertEqual(stale.gold, 176, "代收后应同步调用方灵石")
        comp = await self.social.get_companion("sc_land")
        self.assertEqual(comp.get("bond"), 2)
        async with self.db.conn.execute(
            "SELECT last_collect_time FROM blessed_lands WHERE user_id = ?", ("sc_land",)
        ) as cur:
            self.assertGreater((await cur.fetchone())[0], int(time.time()) - 60)

    async def test_social_companion_collect_land_rolls_back_on_gold_failure(self):
        p = await self._mk_player("sc_land_rb", gold=0)
        await self.db.conn.execute(
            "INSERT INTO npc_partners (user_id, npc_id, bond, daily_time, created_at) "
            "VALUES (?, '青璃', 3, 0, ?)",
            ("sc_land_rb", int(time.time())),
        )
        await self.db.conn.commit()
        old_ts = int(time.time()) - 3600
        await self._add_land("sc_land_rb", gold_per_hour=100, last_collect_time=old_ts)
        with patch.object(self.db, "add_player_gold",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            with self.assertRaises(RuntimeError):
                await self.social.companion_collect_land(p)
        comp = await self.social.get_companion("sc_land_rb")
        self.assertEqual(comp.get("bond"), 3, "发灵石失败不得扣情缘")
        async with self.db.conn.execute(
            "SELECT last_collect_time FROM blessed_lands WHERE user_id = ?", ("sc_land_rb",)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], old_ts, "发灵石失败不得推进收取时间")
        self.assertEqual((await self._fresh("sc_land_rb")).gold, 0)

    # ===== 3. 师德商店：事务内重读师德点，扣点与发货/称号同事务 =====

    async def test_social_redeem_virtue_item_atomic_and_sync(self):
        mgr = SocialManager(self.db, self.ring)
        await self._mk_player("sv_item", virtue=200)
        stale = await self._fresh("sv_item")
        stale.virtue_points = 0  # 过期低师德快照
        ok, msg = await mgr.redeem_virtue(stale, 1)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("sv_item")
        self.assertEqual(fresh.virtue_points, 120)
        self.assertEqual(stale.virtue_points, 120, "兑换后应同步调用方师德点")
        self.assertEqual(fresh.get_storage_ring_items().get("引雷符"), 1)
        self.assertEqual(stale.get_storage_ring_items().get("引雷符"), 1)

    async def test_social_redeem_virtue_item_rollback_on_store_failure(self):
        mgr = SocialManager(self.db, self.ring)
        p = await self._mk_player("sv_rb", virtue=200)
        with patch.object(self.ring, "store_item", new=AsyncMock(return_value=(False, "full"))):
            ok, msg = await mgr.redeem_virtue(p, 1)
        self.assertFalse(ok)
        self.assertIn("退还", msg)
        self.assertEqual((await self._fresh("sv_rb")).virtue_points, 200,
                         "入库失败必须回滚师德点")
        self.assertEqual(p.virtue_points, 200)
        with patch.object(self.ring, "store_item", new=AsyncMock(side_effect=RuntimeError("boom"))):
            with self.assertRaises(RuntimeError):
                await mgr.redeem_virtue(p, 1)
        self.assertEqual((await self._fresh("sv_rb")).virtue_points, 200)

    async def test_social_redeem_virtue_title_atomic_and_owned(self):
        mgr = SocialManager(self.db, self.ring)
        await self._mk_player("sv_title", virtue=500)
        stale = await self._fresh("sv_title")
        stale.virtue_points = 0
        ok, msg = await mgr.redeem_virtue(stale, 3)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("sv_title")
        self.assertEqual(fresh.virtue_points, 200)
        self.assertEqual(stale.virtue_points, 200)
        self.assertEqual(fresh.title, "传道真人")
        self.assertEqual(stale.title, "传道真人")
        self.assertIn("传道真人", self._titles(fresh))
        self.assertIn("传道真人", self._titles(stale))

        await self.db.update_player_fields("sv_title", virtue_points=500)
        owned = await self._fresh("sv_title")
        ok2, msg2 = await mgr.redeem_virtue(owned, 3)
        self.assertFalse(ok2)
        self.assertIn("已拥有", msg2)
        self.assertEqual((await self._fresh("sv_title")).virtue_points, 500)

    async def test_social_redeem_virtue_legacy_without_ring_payload(self):
        mgr = SocialManager(self.db)
        p = await self._mk_player("sv_legacy", virtue=200)
        ok, msg = await mgr.redeem_virtue(p, 2)
        self.assertTrue(ok, msg)
        self.assertTrue(msg.startswith("__NEED_STORE__空间石|2|"), msg)
        self.assertEqual((await self._fresh("sv_legacy")).virtue_points, 50)
        self.assertEqual(p.virtue_points, 50)

    # ===== 4. 拜师：事务内重读境界/名额，并发不超收 =====

    async def test_social_take_disciple_atomic_limits_and_fresh_level(self):
        master = await self._mk_player("td_m", level=10)
        disciples = [
            await self._mk_player(f"td_d{i}", level=1) for i in range(3)
        ]
        results = await asyncio.gather(*[
            self.social.take_as_disciple(d, master.user_id) for d in disciples
        ])
        self.assertEqual(sum(1 for ok, _ in results if ok), 2, results)
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM master_relations WHERE master_id = ? AND graduated = 0",
            (master.user_id,),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 2, "同门在学弟子不得超过上限")

        master2 = await self._mk_player("td_m2", level=20)
        await self._mk_player("td_high", level=10)
        stale_high = await self._fresh("td_high")
        stale_high.level_index = 1
        ok, msg = await self.social.take_as_disciple(stale_high, master2.user_id)
        self.assertFalse(ok)
        self.assertIn("≥10", msg)
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM master_relations WHERE disciple_id = ?",
            ("td_high",),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 0)

        # 已出师历史记录不影响再次拜师
        ret = await self._mk_player("td_ret", level=1)
        await self.db.conn.execute(
            "INSERT INTO master_relations (master_id, disciple_id, created_at, graduated) "
            "VALUES (?, ?, ?, 1)",
            (master2.user_id, "td_ret", int(time.time())),
        )
        await self.db.conn.commit()
        ok, msg = await self.social.take_as_disciple(ret, master2.user_id)
        self.assertTrue(ok, msg)
        async with self.db.conn.execute(
            "SELECT master_id, graduated FROM master_relations WHERE disciple_id = ?",
            ("td_ret",),
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(tuple(row), (master2.user_id, 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
