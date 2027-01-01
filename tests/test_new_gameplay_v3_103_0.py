# tests/test_new_gameplay_v3_103_0.py
"""v3.103.0 玩法深化与修正（第四十一批）：天骄榜/肉鸽秘境/灵兽探险/仙界银行/悬赏令幽灵玩家防护"""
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
SeasonManager = _imp("managers.season_manager").SeasonManager
RoguelikeRiftManager = _imp("managers.roguelike_rift_manager").RoguelikeRiftManager
PetManager = _imp("managers.pet_manager").PetManager
BankManager = _imp("managers.bank_manager").BankManager
BountyManager = _imp("managers.bounty_manager").BountyManager


class _Event:
    def __init__(self):
        self.texts = []

    def plain_result(self, text):
        self.texts.append(text)
        return text


class NewGameplayV31030Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31030.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.season = SeasonManager(self.db)
        self.rogue = RoguelikeRiftManager(self.db)
        self.pets = PetManager(self.db, self.ring)
        self.bank = BankManager(self.db, {})
        self.bounty = BountyManager(self.db, self.ring)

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

    async def _mk_pet(self, uid, pet_name="火灵狐", level=5, exp=0):
        await self.db.conn.execute(
            "INSERT OR REPLACE INTO player_pets (user_id, pet_name, pet_type, level, exp) "
            "VALUES (?, ?, ?, ?, ?)",
            (uid, pet_name, pet_name, level, exp),
        )
        await self.db.conn.commit()

    async def _expire_season(self, season_no):
        now = int(time.time())
        state = {"season_no": season_no, "start_ts": now - 1000, "end_ts": now - 10}
        await self.db.ext.set_system_config(
            "season_state", json.dumps(state, ensure_ascii=False)
        )
        return state

    # ===== 1. 天骄榜结算：幽灵玩家不占前十名次与奖励 =====

    async def test_season_settle_skips_ghost_players(self):
        await self._mk_player("ss_real1", gold=0)
        await self._mk_player("ss_real2", gold=0)
        await self._expire_season(1)
        await self.db.ext.set_system_config("season_exp_1_ss_ghost", "999")
        await self.db.ext.set_system_config("season_exp_1_ss_real1", "400")
        await self.db.ext.set_system_config("season_exp_1_ss_real2", "300")
        summary = await self.season.ensure_season()
        self.assertIsNotNone(summary)
        self.assertNotIn("无名散修", summary, "幽灵玩家不应出现在结算榜单")
        self.assertNotIn("ss_ghost", summary)
        fresh1 = await self._fresh("ss_real1")
        fresh2 = await self._fresh("ss_real2")
        self.assertEqual(fresh1.gold, 50000, "幽灵被剔除后真实第一名应获榜首奖励")
        self.assertEqual(fresh2.gold, 20000, "真实第二名应获亚军奖励")
        bonus = json.loads(fresh1.permanent_bonus)
        self.assertIn("当代天骄", bonus.get("titles", {}))
        self.assertIsNone(
            await self.db.ext.get_system_config("season_exp_1_ss_ghost"),
            "结算后仍应清理幽灵玩家的旧赛季增量键",
        )

    # ===== 2. 天骄榜查询：幽灵玩家不显示在榜单 =====

    async def test_season_board_hides_ghost_players(self):
        await self._mk_player("sb_real", exp=0)
        now = int(time.time())
        state = {"season_no": 3, "start_ts": now - 100, "end_ts": now + 10000}
        await self.db.ext.set_system_config(
            "season_state", json.dumps(state, ensure_ascii=False)
        )
        await self.db.ext.set_system_config("season_exp_3_sb_ghost", "999")
        await self.db.ext.set_system_config("season_exp_3_sb_real", "500")
        real = await self._fresh("sb_real")
        ev = _Event()
        async for _ in self.season.handle_board(real, ev):
            pass
        text = ev.texts[0]
        self.assertIn("sb_real", text)
        self.assertNotIn("sb_ghost", text, "幽灵玩家不应出现在天骄榜")
        self.assertNotIn("无名散修", text)

    # ===== 3. 肉鸽秘境开始：幽灵玩家不占每日次数/不建运行状态 =====

    async def test_roguelike_start_rejects_missing_player(self):
        await self._mk_player("rg_start_ghost")
        stale = await self._fresh("rg_start_ghost")
        await self._delete_player("rg_start_ghost")
        ok, msg = await self.rogue.start_run(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        day = time.strftime("%Y%m%d")
        self.assertIsNone(
            await self.db.ext.get_system_config(
                self.rogue._daily_key("rg_start_ghost", day)
            ),
            "幽灵玩家不应占用肉鸽秘境每日次数",
        )
        self.assertIsNone(
            await self.db.ext.get_system_config(self.rogue._run_key("rg_start_ghost"))
        )

    # ===== 4. 肉鸽秘境选择：幽灵玩家不能推进层数 =====

    async def test_roguelike_choose_rejects_missing_player(self):
        await self._mk_player("rg_choose_ghost")
        player = await self._fresh("rg_choose_ghost")
        ok, msg = await self.rogue.start_run(player)
        self.assertTrue(ok, msg)
        run_key = self.rogue._run_key("rg_choose_ghost")
        raw_before = await self.db.ext.get_system_config(run_key)
        stale = await self._fresh("rg_choose_ghost")
        await self._delete_player("rg_choose_ghost")
        ok, msg = await self.rogue.choose(stale, 1)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertEqual(
            await self.db.ext.get_system_config(run_key), raw_before,
            "幽灵玩家选择不得推进秘境层数/刷新事件",
        )

    # ===== 5. 灵兽探险派遣：幽灵玩家不能派遣灵兽 =====

    async def test_pet_start_expedition_rejects_missing_player(self):
        await self._mk_player("pet_start_ghost")
        await self._mk_pet("pet_start_ghost")
        stale = await self._fresh("pet_start_ghost")
        await self._delete_player("pet_start_ghost")
        ok, msg = await self.pets.start_expedition(stale, "灵矿深处")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(
            await self.db.ext.get_system_config(self.pets._exp_key("pet_start_ghost"))
        )

    # ===== 6. 灵兽探险归来：幽灵玩家不能吞掉探险状态 =====

    async def test_pet_collect_expedition_rejects_missing_player(self):
        await self._mk_player("pet_collect_ghost", gold=1000, exp=0)
        await self._mk_pet("pet_collect_ghost")
        player = await self._fresh("pet_collect_ghost")
        ok, msg = await self.pets.start_expedition(player, "灵矿深处")
        self.assertTrue(ok, msg)
        exp_key = self.pets._exp_key("pet_collect_ghost")
        raw = await self.db.ext.get_system_config(exp_key)
        state = json.loads(raw)
        state["end_ts"] = int(time.time()) - 1
        await self.db.ext.set_system_config(exp_key, json.dumps(state, ensure_ascii=False))
        stale = await self._fresh("pet_collect_ghost")
        await self._delete_player("pet_collect_ghost")
        ok, msg = await self.pets.collect_expedition(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNotNone(
            await self.db.ext.get_system_config(exp_key),
            "幽灵玩家不得消费/删除灵兽探险状态",
        )

    # ===== 7. 仙界银行利息：幽灵玩家不能领取/滚存利息 =====

    async def test_bank_claim_interest_rejects_missing_player(self):
        await self._mk_player("bank_interest_ghost", gold=10000)
        player = await self._fresh("bank_interest_ghost")
        ok, msg = await self.bank.deposit(player, 1000)
        self.assertTrue(ok, msg)
        old_last = int(time.time()) - 2 * 86400
        await self.db.conn.execute(
            "UPDATE bank_accounts SET last_interest_time = ? WHERE user_id = ?",
            (old_last, "bank_interest_ghost"),
        )
        await self.db.conn.commit()
        stale = await self._fresh("bank_interest_ghost")
        await self._delete_player("bank_interest_ghost")
        ok, msg = await self.bank.claim_interest(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT balance, last_interest_time FROM bank_accounts WHERE user_id = ?",
            ("bank_interest_ghost",),
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 1000, "幽灵玩家领取利息不得增加账户余额")
        self.assertEqual(row[1], old_last, "幽灵玩家领取利息不得推进计息时间")

    # ===== 8. 悬赏令接取：幽灵玩家不能占任务槽 =====

    async def test_bounty_accept_rejects_missing_player(self):
        await self._mk_player("bt_accept_ghost", gold=0, level=0)
        player = await self._fresh("bt_accept_ghost")
        bounties = await self.bounty.get_bounty_list(player)
        self.assertTrue(bounties)
        target = bounties[0]
        stale = await self._fresh("bt_accept_ghost")
        await self._delete_player("bt_accept_ghost")
        ok, msg = await self.bounty.accept_bounty(stale, target["id"])
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM bounty_tasks WHERE user_id = ? AND status = 1",
            ("bt_accept_ghost",),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 0, "幽灵玩家不应写入悬赏任务")

    # ===== 9. 悬赏令完成：幽灵玩家不能领取/虚报悬赏奖励 =====

    async def test_bounty_complete_rejects_missing_player(self):
        await self._mk_player("bt_complete_ghost", gold=0, exp=0, level=0)
        player = await self._fresh("bt_complete_ghost")
        bounties = await self.bounty.get_bounty_list(player)
        self.assertTrue(bounties)
        target = bounties[0]
        ok, msg = await self.bounty.accept_bounty(player, target["id"])
        self.assertTrue(ok, msg)
        await self.db.conn.execute(
            "UPDATE bounty_tasks SET current_progress = target_count "
            "WHERE user_id = ? AND status = 1",
            ("bt_complete_ghost",),
        )
        await self.db.conn.commit()
        stale = await self._fresh("bt_complete_ghost")
        await self._delete_player("bt_complete_ghost")
        ok, msg = await self.bounty.complete_bounty(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT status FROM bounty_tasks WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            ("bt_complete_ghost",),
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 1, "幽灵玩家不得将悬赏标记为已完成")

    # ===== 10. 悬赏令放弃：幽灵玩家不能清除任务/写冷却 =====

    async def test_bounty_abandon_rejects_missing_player(self):
        await self._mk_player("bt_abandon_ghost", gold=0, level=0)
        player = await self._fresh("bt_abandon_ghost")
        bounties = await self.bounty.get_bounty_list(player)
        self.assertTrue(bounties)
        target = bounties[0]
        ok, msg = await self.bounty.accept_bounty(player, target["id"])
        self.assertTrue(ok, msg)
        stale = await self._fresh("bt_abandon_ghost")
        await self._delete_player("bt_abandon_ghost")
        ok, msg = await self.bounty.abandon_bounty(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT status FROM bounty_tasks WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            ("bt_abandon_ghost",),
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 1, "幽灵玩家不得放弃悬赏任务")
        self.assertIsNone(
            await self.db.ext.get_system_config("bounty_abandon_cd_bt_abandon_ghost"),
            "幽灵玩家不得写入放弃冷却",
        )


if __name__ == "__main__":
    unittest.main()
