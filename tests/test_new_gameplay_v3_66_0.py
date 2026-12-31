# tests/test_new_gameplay_v3_66_0.py
"""v3.66.0 玩法深化与修正（第四批）：银行/贷款事务与快照 · 押镖/劫镖/潜入结算加固"""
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
UserStatus = _imp("models_extended").UserStatus
BankManager = _imp("managers.bank_manager").BankManager
BreakthroughManager = _imp("core.breakthrough_manager").BreakthroughManager
EscortManager = _imp("managers.escort_manager").EscortManager
RobberyManager = _imp("managers.robbery_manager").RobberyManager


class StubCombat:
    def __init__(self, winner):
        self.winner = winner

    @staticmethod
    def get_element_from_name(_name):
        return ""

    def calculate_hp_mp(self, _exp):
        return 1000, 100

    def calculate_atk(self, *_args):
        return 100

    def player_vs_player(self, _p1, _p2, combat_type=1):
        return {"winner": self.winner, "combat_log": ["战斗日志"]}


class NewGameplayV3660Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3660.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.bank = BankManager(self.db, {})
        self.bt = BreakthroughManager(self.db, self.cm, {})

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, hp=1000, items=None,
                         level=5, karma=0, sect_id=0, sect_position=4):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=hp, karma=karma, sect_id=sect_id,
            sect_position=sect_position,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _set_bank(self, uid, balance, last_time):
        await self.db.conn.execute(
            "INSERT INTO bank_accounts (user_id, balance, last_interest_time) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET balance = excluded.balance, "
            "last_interest_time = excluded.last_interest_time",
            (uid, balance, last_time),
        )
        await self.db.conn.commit()

    async def _mk_loan(self, uid, principal=1000, rate=0.008, loan_type="breakthrough",
                       borrowed_at=None, due_at=None):
        now = int(time.time())
        borrowed_at = now if borrowed_at is None else borrowed_at
        due_at = now + 3 * 86400 if due_at is None else due_at
        cur = await self.db.conn.execute(
            "INSERT INTO bank_loans (user_id, principal, interest_rate, borrowed_at, due_at, status, loan_type) "
            "VALUES (?, ?, ?, ?, ?, 'active', ?)",
            (uid, principal, rate, borrowed_at, due_at, loan_type),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    # ===== 1. 银行存款/取款：结转利息、上限、快照同步 =====

    async def test_bank_withdraw_settles_accrued_interest_and_syncs_caller(self):
        await self._mk_player("bw1", gold=5000)
        stale = await self._fresh("bw1")
        stale.gold = 10  # 模拟过期调用方快照
        now = int(time.time())
        old_last = now - 2 * 86400
        await self._set_bank("bw1", 1000, old_last)
        await self.db.update_player_fields("bw1", gold=5000)

        ok, msg = await self.bank.withdraw(stale, 500)
        self.assertTrue(ok, msg)
        self.assertIn("结转", msg)
        fresh = await self._fresh("bw1")
        self.assertEqual(fresh.gold, 5500, "取款应使用事务内最新余额入账")
        self.assertEqual(stale.gold, 5500, "取款后应同步调用方对象")
        async with self.db.conn.execute(
            "SELECT balance, last_interest_time FROM bank_accounts WHERE user_id = 'bw1'"
        ) as cur:
            balance, last_time = await cur.fetchone()
        self.assertEqual(balance, 504, "取款应先结转 2 天利息（1000→1004）再扣 500")
        self.assertGreater(last_time, old_last)
        self.assertLessEqual(last_time, now)
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM bank_transactions WHERE user_id = 'bw1' AND trans_type = 'interest'"
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 1)

    async def test_bank_deposit_cap_includes_accrued_and_syncs(self):
        bank = BankManager(self.db, {"BANK": {"max_deposit": 10000}})
        await self._mk_player("bd1", gold=50000)
        stale = await self._fresh("bd1")
        stale.gold = 0
        now = int(time.time())
        await self._set_bank("bd1", 9999, now - 86400)
        await self.db.update_player_fields("bd1", gold=50000)

        ok, msg = await bank.deposit(stale, 1)
        self.assertFalse(ok)
        self.assertIn("结转利息", msg)
        self.assertEqual((await self._fresh("bd1")).gold, 50000)
        self.assertEqual(stale.gold, 0)

        await self._set_bank("bd1", 0, 0)
        ok, msg = await bank.deposit(stale, 2000)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("bd1")).gold, 48000)
        self.assertEqual(stale.gold, 48000, "存款后应同步调用方对象")

    # ===== 2. 银行贷款：类型校验、快照同步、突破自动还款事务化 =====

    async def test_bank_borrow_validate_sync_and_repay(self):
        await self._mk_player("bl1", gold=1000)
        stale = await self._fresh("bl1")
        stale.gold = 0

        ok, msg = await self.bank.borrow(stale, 1000, "bogus")
        self.assertFalse(ok)
        self.assertEqual((await self._fresh("bl1")).gold, 1000)

        ok, msg = await self.bank.borrow(stale, 1000, "normal")
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("bl1")).gold, 2000)
        self.assertEqual(stale.gold, 2000, "放款后应同步调用方对象")

        stale.gold = 0  # 模拟过期快照，还款应按 DB 最新余额扣款
        ok, msg = await self.bank.repay(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("bl1")
        self.assertEqual(fresh.gold, 995)  # 2000 - (1000 + 5)
        self.assertEqual(stale.gold, 995, "还款后应同步调用方对象")
        self.assertIsNone(await self.db.ext.get_active_loan("bl1"))

    async def test_breakthrough_loan_auto_repay_success_and_penalty(self):
        # 成功自动还款：使用 DB 最新余额，不被过期调用方快照影响
        await self._mk_player("ba1", gold=5000)
        stale = await self._fresh("ba1")
        stale.gold = 999999
        await self._mk_loan("ba1", principal=1000, rate=0.008, loan_type="breakthrough")
        msg = await self.bt._handle_breakthrough_loan_repay(stale)
        self.assertIn("自动还款成功", msg)
        fresh = await self._fresh("ba1")
        self.assertEqual(fresh.gold, 3992)  # 5000 - (1000 + 1000*0.008*1)
        self.assertEqual(stale.gold, 3992)
        self.assertIsNone(await self.db.ext.get_active_loan("ba1"))
        async with self.db.conn.execute(
            "SELECT trans_type, amount FROM bank_transactions WHERE user_id = 'ba1' ORDER BY id DESC LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(tuple(row), ("auto_repay", -1008))

        # 余额不足：事务内清空最新灵石、减半最新气血，贷款转逾期
        await self._mk_player("ba2", gold=300, hp=101)
        stale2 = await self._fresh("ba2")
        stale2.gold = 50000
        stale2.hp = 9999
        await self._mk_loan("ba2", principal=1000, rate=0.008, loan_type="breakthrough")
        msg2 = await self.bt._handle_breakthrough_loan_repay(stale2)
        self.assertIn("自动还款失败", msg2)
        fresh2 = await self._fresh("ba2")
        self.assertEqual(fresh2.gold, 0)
        self.assertEqual(fresh2.hp, 50)
        self.assertEqual(stale2.gold, 0)
        self.assertEqual(stale2.hp, 50)
        loan = await self.db.ext.get_active_loan("ba2")
        self.assertEqual(loan["status"], "overdue")

    # ===== 3. 押镖完成：单事务结算、冷却、防重复领取 =====

    async def test_finish_escort_transactional_and_idempotent(self):
        await self._mk_player("es1", gold=5000, exp=0, karma=0, level=5)
        stale = await self._fresh("es1")
        stale.gold = 0
        stale.experience = 0
        stale.karma = 0
        now = int(time.time())
        await self.db.ext.set_user_busy(
            "es1", UserStatus.DELIVERING, now - 1,
            {"escort_gold": 2000, "escort_exp": 1000},
        )
        await self.db.update_player_fields("es1", gold=5000, experience=0, karma=0)
        mgr = EscortManager(self.db, StubCombat("es1"), self.ring)

        ok, msg = await mgr.finish_escort(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("es1")
        self.assertEqual(fresh.gold, 7000)
        self.assertEqual(fresh.experience, 1000)
        self.assertEqual(fresh.karma, 1)
        self.assertEqual(stale.gold, 7000, "押镖结算后应同步调用方余额")
        self.assertEqual(stale.karma, 1)
        cd = await self.db.ext.get_user_cd("es1")
        self.assertEqual(cd.type, UserStatus.IDLE)
        self.assertTrue(await self.db.ext.get_system_config("escort_cd_es1"))

        ok2, msg2 = await mgr.finish_escort(stale)
        self.assertFalse(ok2)
        fresh2 = await self._fresh("es1")
        self.assertEqual(fresh2.gold, 7000, "重复结算不得二次发奖")
        self.assertEqual(fresh2.karma, 1)

    # ===== 4. 劫镖成功/失败：事务内结算与快照同步 =====

    async def test_rob_escort_win_and_fail_snapshots(self):
        await self._mk_player("rt1", gold=1000, level=5)
        await self._mk_player("ra1", gold=0, level=5, items={"迷神香": 2})
        await self._mk_player("rf1", gold=500, level=5, items={"迷神香": 1})
        stale_win = await self._fresh("ra1")
        stale_win.gold = 0
        stale_fail = await self._fresh("rf1")
        stale_fail.gold = 999999
        now = int(time.time())
        await self.db.ext.set_user_busy(
            "rt1", UserStatus.DELIVERING, now + 1800,
            {"escort_gold": 5000, "escort_exp": 1000},
        )

        mgr_win = EscortManager(self.db, StubCombat("ra1"), self.ring)
        ok, msg = await mgr_win.rob_escort(stale_win, "rt1")
        self.assertTrue(ok, msg)
        self.assertIn("劫镖成功", msg)
        self.assertEqual((await self._fresh("ra1")).gold, 1500)
        self.assertEqual(stale_win.gold, 1500, "劫镖成功应同步调用方最新余额")
        self.assertEqual(stale_win.karma, -1)
        cd = await self.db.ext.get_user_cd("rt1")
        self.assertEqual(cd.get_extra_data()["escort_gold"], 3500)
        self.assertEqual((await self._fresh("ra1")).get_storage_ring_items().get("迷神香"), 1)

        # 失败赔偿：按 DB 最新余额扣款（过期快照 999999 不能用于赔付）
        mgr_fail = EscortManager(self.db, StubCombat("rt1"), self.ring)
        await self.db.ext.set_system_config("escort_rob_cd_rf1", "")
        ok, msg = await mgr_fail.rob_escort(stale_fail, "rt1")
        self.assertTrue(ok, msg)
        self.assertIn("劫镖失败", msg)
        self.assertEqual((await self._fresh("rf1")).gold, 0)
        self.assertEqual(stale_fail.gold, 0, "劫镖失败应同步调用方最新余额")
        self.assertEqual((await self._fresh("rt1")).gold, 1000 + 500)

    # ===== 5. 护府大阵 / 潜入：单事务与快照修复 =====

    async def test_shield_and_robbery_snapshots(self):
        await self._mk_player("sh1", items={"护府令": 2})
        stale = await self._fresh("sh1")
        now = int(time.time())
        await self.db.update_player_fields("sh1", shield_expire_time=now + 3600)

        mgr = RobberyManager(self.db, self.ring)
        ok, msg = await mgr.use_shield(stale)
        self.assertFalse(ok)
        self.assertIn("已经开启", msg)
        self.assertEqual((await self._fresh("sh1")).get_storage_ring_items().get("护府令"), 2)

        await self.db.update_player_fields("sh1", shield_expire_time=0)
        ok, msg = await mgr.use_shield(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("sh1")
        self.assertGreater(fresh.shield_expire_time, now)
        self.assertEqual(stale.shield_expire_time, fresh.shield_expire_time)
        self.assertEqual(fresh.get_storage_ring_items().get("护府令"), 1)

        await self._mk_player("rb_t", gold=0)
        await self._mk_player("rb_a", gold=1000, items={"迷神香": 1})
        await self.db.conn.execute(
            "INSERT INTO blessed_lands (user_id, gold_per_hour, last_collect_time) VALUES (?, ?, ?)",
            ("rb_t", 1000, now - 7200),
        )
        await self.db.conn.commit()
        stale_a = await self._fresh("rb_a")
        stale_a.gold = 0
        stale_a.karma = 0
        with patch("random.random", return_value=0.0):
            ok, msg, caught = await mgr.rob_player(stale_a, "rb_t")
        self.assertTrue(ok, msg)
        self.assertFalse(caught)
        self.assertEqual((await self._fresh("rb_a")).gold, 1300)
        self.assertEqual(stale_a.gold, 1300, "潜入成功应同步调用方最新余额")
        self.assertEqual(stale_a.karma, -1)
        self.assertEqual((await self._fresh("rb_a")).get_storage_ring_items().get("迷神香"), None)


if __name__ == "__main__":
    unittest.main()
