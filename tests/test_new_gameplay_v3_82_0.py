# tests/test_new_gameplay_v3_82_0.py
"""v3.82.0 玩法深化与修正（第二十批）：云游商人/仙侣送礼/师徒出师与威望/斗法台报名事务与快照同步"""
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
PillManager = _imp("core.pill_manager").PillManager
WanderMerchantManager = _imp("managers.wander_merchant_manager").WanderMerchantManager
MarriageManager = _imp("managers.marriage_manager").MarriageManager
SocialManager = _imp("managers.social_manager").SocialManager
TournamentManager = _imp("managers.tournament_manager").TournamentManager


class NewGameplayV3820Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3820.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.pill_mgr = PillManager(self.db, self.cm)
        self.merchant = WanderMerchantManager(self.db, self.ring, self.pill_mgr)
        self.marriage = MarriageManager(self.db, self.ring)
        self.social = SocialManager(self.db)
        self.tournament = TournamentManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, level=0, gold=0, exp=0, items=None):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.atk = 100
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 云游商人：限购/扣款/发货单事务，失败回滚，成功同步调用方 =====

    async def test_wander_merchant_atomic_purchase_and_snapshot(self):
        goods = [{
            "idx": 1, "name": "护体符", "type": "item", "base": 8000,
            "price": 1000, "discount": 0.5,
        }]
        p = await self._mk_player("wm_ok", gold=10000)
        p.gold = 0
        with patch.object(WanderMerchantManager, "_goods", return_value=goods):
            ok, msg = await self.merchant.buy(p, 1)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("wm_ok")
        self.assertEqual(fresh.gold, 9000)
        self.assertEqual(p.gold, 9000, "购买后应同步调用方最新灵石")
        self.assertEqual(fresh.get_storage_ring_items(), {"护体符": 1})
        self.assertEqual(p.get_storage_ring_items(), {"护体符": 1})
        self.assertEqual(await self.db.ext.syscfg_get_number(self.merchant._limit_key("wm_ok", 1)), 1)
        with patch.object(WanderMerchantManager, "_goods", return_value=goods):
            ok2, msg2 = await self.merchant.buy(p, 1)
        self.assertFalse(ok2)
        self.assertIn("限购", msg2)
        self.assertEqual((await self._fresh("wm_ok")).gold, 9000)

        poor = await self._mk_player("wm_poor", gold=500)
        poor.gold = 99999  # 过期快照虚高不得放行/误报
        with patch.object(WanderMerchantManager, "_goods", return_value=goods):
            ok3, msg3 = await self.merchant.buy(poor, 1)
        self.assertFalse(ok3)
        self.assertIn("500", msg3)
        self.assertNotIn("99,999", msg3)
        self.assertEqual((await self._fresh("wm_poor")).gold, 500)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.merchant._limit_key("wm_poor", 1)), 0)

    async def test_wander_merchant_delivery_failure_rolls_back_all(self):
        goods = [{
            "idx": 1, "name": "护体符", "type": "item", "base": 8000,
            "price": 1000, "discount": 0.5,
        }]
        p = await self._mk_player("wm_rb", gold=10000)
        with patch.object(WanderMerchantManager, "_goods", return_value=goods), \
                patch.object(self.ring, "store_item", new=AsyncMock(return_value=(False, "full"))):
            ok, msg = await self.merchant.buy(p, 1)
        self.assertFalse(ok)
        self.assertIn("退还", msg)
        self.assertEqual((await self._fresh("wm_rb")).gold, 10000, "发货失败必须回滚扣款")
        self.assertEqual(await self.db.ext.syscfg_get_number(self.merchant._limit_key("wm_rb", 1)), 0,
                         "发货失败必须释放限购")

        with patch.object(WanderMerchantManager, "_goods", return_value=goods), \
                patch.object(self.ring, "store_item", new=AsyncMock(side_effect=RuntimeError("boom"))):
            ok, msg = await self.merchant.buy(p, 1)
        self.assertFalse(ok)
        self.assertIn("交付异常", msg)
        self.assertEqual((await self._fresh("wm_rb")).gold, 10000)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.merchant._limit_key("wm_rb", 1)), 0)

    async def test_wander_merchant_pill_delivery_syncs_inventory(self):
        goods = [{
            "idx": 1, "name": "聚灵丹", "type": "pill", "base": 8000,
            "price": 1000, "discount": 0.5,
        }]
        p = await self._mk_player("wm_pill", gold=5000)
        p.gold = 0
        p.set_pills_inventory({})
        with patch.object(WanderMerchantManager, "_goods", return_value=goods):
            ok, msg = await self.merchant.buy(p, 1)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("wm_pill")
        self.assertEqual(fresh.gold, 4000)
        self.assertEqual(p.gold, 4000)
        self.assertEqual(fresh.get_pills_inventory(), {"聚灵丹": 1})
        self.assertEqual(p.get_pills_inventory(), {"聚灵丹": 1})

    # ===== 2. 仙侣送礼：名额/物品转移/落库单事务 =====

    async def _setup_couple(self, a_uid="mg_a", b_uid="mg_b", item="空间石", count=1):
        a = await self._mk_player(a_uid, gold=100000, items={item: count})
        b = await self._mk_player(b_uid, gold=100000)
        now = int(time.time())
        await self.marriage._save_marriage(a_uid, b_uid, now, bond=10)
        await self.marriage._save_marriage(b_uid, a_uid, now, bond=10)
        return a, b

    async def test_marriage_gift_atomic_rollback_and_sync(self):
        a, b = await self._setup_couple()
        orig_store = self.ring.store_item

        async def fail_partner(player, name, count=1, silent=True, **kw):
            if player.user_id == "mg_b":
                return False, "full"
            return await orig_store(player, name, count, silent=silent, **kw)

        with patch.object(self.ring, "store_item", new=fail_partner):
            ok, msg = await self.marriage.send_gift(a, "空间石", self.ring)
        self.assertFalse(ok)
        self.assertIn("退回", msg)
        self.assertEqual((await self._fresh("mg_a")).get_storage_ring_items(), {"空间石": 1})
        self.assertEqual((await self._fresh("mg_b")).get_storage_ring_items(), {})
        gift_key = self.marriage._gift_key("mg_a")
        self.assertEqual(await self.db.ext.syscfg_get_number(gift_key), 0,
                         "送礼失败不得占用每日名额")

        with patch.object(self.db.ext, "set_system_config", new=AsyncMock(side_effect=RuntimeError("db boom"))):
            with self.assertRaises(RuntimeError):
                await self.marriage.send_gift(a, "空间石", self.ring)
        self.assertEqual((await self._fresh("mg_a")).get_storage_ring_items(), {"空间石": 1},
                         "落库异常必须回滚已取出的物品")
        self.assertEqual(await self.db.ext.syscfg_get_number(gift_key), 0)

        a.set_storage_ring_items({})
        ok, msg = await self.marriage.send_gift(a, "空间石", self.ring)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("mg_a")).get_storage_ring_items(), {})
        self.assertEqual((await self._fresh("mg_b")).get_storage_ring_items(), {"空间石": 1})
        self.assertEqual(a.get_storage_ring_items(), {}, "送礼后应同步送礼者储物戒")
        self.assertEqual(await self.db.ext.syscfg_get_number(gift_key), 1)
        ok2, msg2 = await self.marriage.send_gift(a, "空间石", self.ring)
        self.assertFalse(ok2)
        self.assertIn("今日已赠过仙礼", msg2)

        a.gold = 0  # 过期低余额快照不应误拒解除结契
        ok3, msg3 = await self.marriage.divorce(a)
        self.assertTrue(ok3, msg3)
        self.assertEqual((await self._fresh("mg_a")).gold, 90000)
        self.assertEqual(a.gold, 90000, "解除结契后应同步调用方最新灵石")
        self.assertIsNone(await self.db.ext.get_system_config(self.marriage._marriage_key("mg_b")))

    # ===== 3. 师徒：出师考/出师奖励/师门威望单事务与快照同步 =====

    async def _setup_pair(self, m_uid="s_m", d_uid="s_d"):
        master = await self._mk_player(m_uid, level=20, gold=100000)
        disciple = await self._mk_player(d_uid, level=5, gold=100000, exp=80000)
        await self.db.conn.execute(
            "INSERT INTO master_relations (master_id, disciple_id, created_at, graduated) VALUES (?, ?, 0, 0)",
            (m_uid, d_uid),
        )
        await self.db.conn.commit()
        return master, disciple

    async def test_social_graduation_trial_atomic_and_limit(self):
        _, disciple = await self._setup_pair("gt_m", "gt_d")
        win_patch = patch(
            f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
            lambda self_, a, b: {"winner": disciple.user_id, "rounds": 2},
        )
        with win_patch, patch.object(self.db.ext, "set_system_config", new=AsyncMock(side_effect=RuntimeError("boom"))):
            ok, msg = await self.social.graduation_trial(disciple)
        self.assertFalse(ok)
        cnt_key = self.social._chukao_cnt_key("gt_d")
        pass_key = self.social._chukao_pass_key("gt_d")
        self.assertEqual(await self.db.ext.syscfg_get_number(cnt_key), 0, "试炼落盘失败不得吞次数")
        self.assertIsNone(await self.db.ext.get_system_config(pass_key))

        with patch(
            f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
            lambda self_, a, b: {"winner": disciple.user_id, "rounds": 2},
        ):
            ok, msg = await self.social.graduation_trial(disciple)
        self.assertTrue(ok, msg)
        self.assertIn("通过", msg)
        self.assertEqual(await self.db.ext.get_system_config(pass_key), "1")
        self.assertEqual(await self.db.ext.syscfg_get_number(cnt_key), 1)
        ok2, msg2 = await self.social.graduation_trial(disciple)
        self.assertFalse(ok2)
        self.assertIn("已通过出师考", msg2)
        self.assertEqual(await self.db.ext.syscfg_get_number(cnt_key), 1)

        _, loser = await self._setup_pair("gl_m", "gl_d")
        with patch(
            f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
            lambda self_, a, b: {"winner": "inner_demon", "rounds": 1},
        ):
            ok, _ = await self.social.graduation_trial(loser)
            self.assertTrue(ok)
            ok2, msg2 = await self.social.graduation_trial(loser)
        self.assertFalse(ok2)
        self.assertIn("每日 1 次", msg2)

    async def test_social_graduate_disciple_atomic_rollback_and_sync(self):
        master, disciple = await self._setup_pair("gd_m", "gd_d")
        pass_key = self.social._chukao_pass_key("gd_d")
        await self.db.ext.set_system_config(pass_key, "1")
        with patch.object(self.db, "add_player_exp", new=AsyncMock(side_effect=RuntimeError("exp boom"))):
            ok, msg = await self.social.graduate_disciple(master, "gd_d")
        self.assertFalse(ok)
        self.assertIn("失败", msg)
        cur = await self.db.conn.execute(
            "SELECT graduated FROM master_relations WHERE disciple_id = ?", ("gd_d",)
        )
        row = await cur.fetchone()
        self.assertEqual(row[0], 0, "奖励失败时出师状态必须回滚")
        self.assertEqual((await self._fresh("gd_d")).gold, 100000, "弟子灵石不得半发")
        self.assertEqual((await self._fresh("gd_m")).gold, 100000, "师父灵石不得半发")
        self.assertEqual(await self.social.get_prestige("gd_m"), 0)
        self.assertEqual(await self.db.ext.get_system_config(pass_key), "1", "翻倍标记不得提前消费")

        master.gold = 0
        ok, msg = await self.social.graduate_disciple(master, "gd_d")
        self.assertTrue(ok, msg)
        self.assertIn("翻倍", msg)
        fresh_m = await self._fresh("gd_m")
        fresh_d = await self._fresh("gd_d")
        self.assertEqual(fresh_m.gold, 100000 + 40000)
        self.assertEqual(master.gold, fresh_m.gold, "出师后应同步师父最新灵石")
        self.assertEqual(fresh_d.gold, 100000 + 60000)
        self.assertEqual(fresh_d.experience, 80000 + 40000)
        self.assertEqual(fresh_d.fate_points, 40)
        self.assertEqual(await self.social.get_prestige("gd_m"), 10)
        self.assertIsNone(await self.db.ext.get_system_config(pass_key))

    async def test_social_prestige_milestone_atomic_and_sync(self):
        master = await self._mk_player("pm_m", level=20, gold=100000)
        await self.db.ext.set_system_config(self.social._prestige_key("pm_m"), "35")
        with patch.object(self.db, "add_player_gold", new=AsyncMock(side_effect=RuntimeError("gold boom"))):
            ok, msg = await self.social.claim_prestige_milestone(master)
        self.assertFalse(ok)
        self.assertIsNone(await self.db.ext.get_system_config("prestige_claim_pm_m_30"))
        self.assertEqual((await self._fresh("pm_m")).gold, 100000)

        master.gold = 0
        ok, msg = await self.social.claim_prestige_milestone(master)
        self.assertTrue(ok, msg)
        self.assertIn("30,000", msg)
        self.assertEqual((await self._fresh("pm_m")).gold, 130000)
        self.assertEqual(master.gold, 130000, "领取后应同步调用方最新灵石")
        self.assertEqual(await self.db.ext.get_system_config("prestige_claim_pm_m_30"), "1")
        ok2, msg2 = await self.social.claim_prestige_milestone(master)
        self.assertTrue(ok2, msg2)
        self.assertIn("10,000", msg2)
        self.assertEqual((await self._fresh("pm_m")).gold, 140000)
        self.assertEqual(master.gold, 140000)
        ok3, _ = await self.social.claim_prestige_milestone(master)
        self.assertFalse(ok3)

    # ===== 4. 斗法台报名：按 DB 最新余额扣费/提示并同步调用方 =====

    async def test_tournament_signup_uses_fresh_balance_and_syncs(self):
        p = await self._mk_player("tn_ok", gold=10000)
        p.gold = 0  # 过期快照不应误拒
        with patch.object(TournamentManager, "_weekday", return_value=0):
            ok, msg = await self.tournament.signup(p)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("tn_ok")
        self.assertEqual(fresh.gold, 5000)
        self.assertEqual(p.gold, 5000, "报名后应同步调用方最新灵石")
        state = json.loads(await self.db.ext.get_system_config(self.tournament._week_key()))
        self.assertIn("tn_ok", state["players"])

        poor = await self._mk_player("tn_poor", gold=100)
        poor.gold = 999999  # 过期快照虚高不得放行/误报
        with patch.object(TournamentManager, "_weekday", return_value=0):
            ok2, msg2 = await self.tournament.signup(poor)
        self.assertFalse(ok2)
        self.assertIn("100", msg2)
        self.assertNotIn("999,999", msg2)
        self.assertEqual((await self._fresh("tn_poor")).gold, 100)
        state = json.loads(await self.db.ext.get_system_config(self.tournament._week_key()))
        self.assertNotIn("tn_poor", state["players"])

        with patch.object(TournamentManager, "_weekday", return_value=0):
            ok3, msg3 = await self.tournament.signup(p)
        self.assertFalse(ok3)
        self.assertIn("已报名", msg3)
        self.assertEqual((await self._fresh("tn_ok")).gold, 5000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
