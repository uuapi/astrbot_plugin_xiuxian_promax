# tests/test_new_gameplay_v3_99_0.py
"""v3.99.0 玩法深化与修正（第三十七批）：悬赏助力/灵眼/宗门捐献/灵脉战事务边界"""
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
SectManager = _imp("managers.sect_manager").SectManager
BountyAssist = _imp("managers.sect_coop").BountyAssist
SpiritEyeManager = _imp("managers.spirit_eye_manager").SpiritEyeManager
StrongholdManager = _imp("managers.stronghold_manager").StrongholdManager
current_week = _imp("managers.stronghold_manager").current_week


class NewGameplayV3990Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3990.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, karma=0, sect_id=0,
                         sect_position=4, level=5):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000, karma=karma, sect_id=sect_id,
            sect_position=sect_position,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_sect(self, name, owner):
        cur = await self.db.conn.execute(
            "INSERT INTO sects (sect_name, sect_owner, sect_scale, sect_used_stone, "
            "sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level, buildings) "
            "VALUES (?, ?, 100, 0, 0, 100, '0', '0', 0, '{}')",
            (name, owner),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    def _bounty_raw(self, bounty_id, stone, exp):
        now = int(time.time())
        return {
            "id": bounty_id,
            "bounty_name": f"悬赏{bounty_id}",
            "rewards": json.dumps({"stone": stone, "exp": exp}),
            "start_time": now,
            "status": 1,
        }

    # ===== 1. 悬赏助力：事务内重读悬赏有效性 =====

    async def test_bounty_assist_rechecks_active_bounty_in_tx(self):
        await self._mk_player("bt_target", gold=0)
        await self._mk_player("bt_helper", gold=100, exp=0, karma=0)
        stale = await self._fresh("bt_helper")
        raw = self._bounty_raw(7, 1000, 2000)
        mock = AsyncMock(side_effect=[raw, None])
        with patch.object(self.db.ext, "get_active_bounty", new=mock):
            ok, msg = await BountyAssist(self.db).assist(stale, "bt_target")
        self.assertFalse(ok)
        self.assertIn("没有进行中的悬赏", msg)
        self.assertEqual(mock.await_count, 2)
        fresh = await self._fresh("bt_helper")
        self.assertEqual(fresh.gold, 100)
        self.assertEqual(fresh.experience, 0)
        self.assertEqual(fresh.karma, 0)
        self.assertIsNone(await self.db.ext.get_system_config("bounty_assist_bounty_7"))

    # ===== 2. 悬赏助力：按事务内最新悬赏奖励发奖 =====

    async def test_bounty_assist_uses_fresh_reward_in_tx(self):
        await self._mk_player("br_target", gold=0)
        await self._mk_player("br_helper", gold=100, exp=0, karma=0)
        stale = await self._fresh("br_helper")
        old_raw = self._bounty_raw(8, 1000, 2000)
        new_raw = self._bounty_raw(8, 5000, 8000)
        mock = AsyncMock(side_effect=[old_raw, new_raw])
        with patch.object(self.db.ext, "get_active_bounty", new=mock):
            ok, msg = await BountyAssist(self.db).assist(stale, "br_target")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("br_helper")
        self.assertEqual(fresh.gold, 600)  # 100 + 5000*10%
        self.assertEqual(fresh.experience, 800)  # 8000*10%
        self.assertEqual(fresh.karma, 1)
        self.assertEqual(stale.gold, 600)
        self.assertIn("500", msg)

    # ===== 3. 悬赏助力：按最新悬赏编号登记名额 =====

    async def test_bounty_assist_uses_fresh_bounty_id_for_slot(self):
        await self._mk_player("bi_target", gold=0)
        await self._mk_player("bi_helper", gold=100, exp=0, karma=0)
        stale = await self._fresh("bi_helper")
        old_raw = self._bounty_raw(11, 1000, 2000)
        new_raw = self._bounty_raw(12, 3000, 4000)
        mock = AsyncMock(side_effect=[old_raw, new_raw])
        with patch.object(self.db.ext, "get_active_bounty", new=mock):
            ok, msg = await BountyAssist(self.db).assist(stale, "bi_target")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("bi_helper")
        self.assertEqual(fresh.gold, 400)  # 100 + 3000*10%
        self.assertEqual(fresh.experience, 400)
        self.assertIsNone(await self.db.ext.get_system_config("bounty_assist_bounty_11"))
        raw_slot = await self.db.ext.get_system_config("bounty_assist_bounty_12")
        self.assertIn("bi_helper", json.loads(raw_slot))

    # ===== 4. 灵眼收取：玩家缺失时回滚，不吞收取时间 =====

    async def test_spirit_eye_collect_missing_player_rolls_back(self):
        await self._mk_player("se_missing", exp=500)
        mgr = SpiritEyeManager(self.db)
        ok, _ = await mgr.spawn_spirit_eye()
        self.assertTrue(ok)
        async with self.db.conn.execute(
            "SELECT eye_id, exp_per_hour FROM spirit_eyes WHERE owner_id IS NULL LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        eye_id = int(row[0])
        stale = await self._fresh("se_missing")
        ok, msg = await mgr.claim_spirit_eye(stale, eye_id)
        self.assertTrue(ok, msg)
        old_ts = int(time.time()) - 7200
        await self.db.conn.execute(
            "UPDATE spirit_eyes SET last_collect_time = ? WHERE eye_id = ?",
            (old_ts, eye_id),
        )
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("se_missing",))
        await self.db.conn.commit()
        with patch.object(self.db, "get_player_by_id", new=AsyncMock(return_value=None)):
            ok, msg = await mgr.collect_spirit_eye(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT last_collect_time FROM spirit_eyes WHERE eye_id = ?", (eye_id,)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], old_ts, "玩家缺失时不应吞掉灵眼收取时间")
        self.assertEqual(stale.experience, 500)

    # ===== 5. 灵眼收取：玩家恢复后仍可领取未消耗窗口 =====

    async def test_spirit_eye_collect_missing_player_preserves_collect_window(self):
        await self._mk_player("se_retry", exp=0)
        mgr = SpiritEyeManager(self.db)
        ok, _ = await mgr.spawn_spirit_eye()
        self.assertTrue(ok)
        async with self.db.conn.execute(
            "SELECT eye_id, exp_per_hour FROM spirit_eyes WHERE owner_id IS NULL LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        eye_id, hourly = int(row[0]), int(row[1])
        stale = await self._fresh("se_retry")
        ok, msg = await mgr.claim_spirit_eye(stale, eye_id)
        self.assertTrue(ok, msg)
        await self.db.conn.execute(
            "UPDATE spirit_eyes SET last_collect_time = ? WHERE eye_id = ?",
            (int(time.time()) - 2 * 3600 - 5, eye_id),
        )
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("se_retry",))
        await self.db.conn.commit()
        with patch.object(self.db, "get_player_by_id", new=AsyncMock(return_value=None)):
            ok, _ = await mgr.collect_spirit_eye(stale)
        self.assertFalse(ok)
        await self._mk_player("se_retry", exp=0)
        ok2, msg2 = await mgr.collect_spirit_eye(await self._fresh("se_retry"))
        self.assertTrue(ok2, msg2)
        fresh = await self._fresh("se_retry")
        self.assertEqual(fresh.experience, hourly * 2)

    # ===== 6. 宗门捐献：周榜/周报键事务内写入，不依赖提交后 helper =====

    async def test_sect_donate_weekly_keys_without_post_commit_helper(self):
        sid = await self._mk_sect("青云宗", "d1")
        await self._mk_player("d1", gold=10000, sect_id=sid, sect_position=0)
        mgr = SectManager(self.db, None)
        fake = AsyncMock(side_effect=RuntimeError("boom"))
        with patch.object(self.db.ext, "syscfg_adjust_number", new=fake):
            ok, msg = await mgr.donate_to_sect("d1", 2000)
        self.assertTrue(ok, msg)
        self.assertEqual(fake.await_count, 0, "捐献事务内不应再调用会隐式提交的 helper")
        week = time.strftime('%G-W%V')
        for key in (
            f"sect_donate_week_{sid}_{week}",
            f"sect_donate_user_d1_{week}",
            f"weekly_donate_d1_{week}",
        ):
            self.assertEqual(await self.db.ext.get_system_config(key), "2000")
        fresh = await self._fresh("d1")
        self.assertEqual(fresh.gold, 8000)
        self.assertEqual(fresh.sect_contribution, 2000)
        async with self.db.conn.execute(
            "SELECT sect_used_stone, sect_scale FROM sects WHERE sect_id = ?", (sid,)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 2000)
        self.assertEqual(row[1], 20100)

    # ===== 7. 宗门捐献：周榜首键写入失败整体回滚 =====

    async def test_sect_donate_rolls_back_when_first_rank_key_fails(self):
        sid = await self._mk_sect("玄天宗", "d2")
        await self._mk_player("d2", gold=10000, sect_id=sid, sect_position=0)
        await self.db.conn.execute(
            "CREATE TRIGGER fail_donate_week BEFORE INSERT ON system_config "
            "WHEN NEW.key LIKE 'sect_donate_week_%' "
            "BEGIN SELECT RAISE(ABORT, 'rank boom'); END"
        )
        await self.db.conn.commit()
        mgr = SectManager(self.db, None)
        with self.assertRaises(Exception):
            await mgr.donate_to_sect("d2", 2000)
        fresh = await self._fresh("d2")
        self.assertEqual(fresh.gold, 10000)
        self.assertEqual(fresh.sect_contribution, 0)
        async with self.db.conn.execute(
            "SELECT sect_used_stone, sect_scale FROM sects WHERE sect_id = ?", (sid,)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 0)
        self.assertEqual(row[1], 100)
        week = time.strftime('%G-W%V')
        for key in (
            f"sect_donate_week_{sid}_{week}",
            f"sect_donate_user_d2_{week}",
            f"weekly_donate_d2_{week}",
        ):
            self.assertIsNone(await self.db.ext.get_system_config(key))

    # ===== 8. 宗门捐献：后续周报键写入失败也整体回滚（旧代码会留下部分榜单） =====

    async def test_sect_donate_rolls_back_when_report_key_fails(self):
        sid = await self._mk_sect("丹霞宗", "d3")
        await self._mk_player("d3", gold=10000, sect_id=sid, sect_position=0)
        await self.db.conn.execute(
            "CREATE TRIGGER fail_donate_report BEFORE INSERT ON system_config "
            "WHEN NEW.key LIKE 'weekly_donate_%' "
            "BEGIN SELECT RAISE(ABORT, 'report boom'); END"
        )
        await self.db.conn.commit()
        mgr = SectManager(self.db, None)
        with self.assertRaises(Exception):
            await mgr.donate_to_sect("d3", 2000)
        fresh = await self._fresh("d3")
        self.assertEqual(fresh.gold, 10000)
        self.assertEqual(fresh.sect_contribution, 0)
        async with self.db.conn.execute(
            "SELECT sect_used_stone, sect_scale FROM sects WHERE sect_id = ?", (sid,)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 0)
        self.assertEqual(row[1], 100)
        week = time.strftime('%G-W%V')
        for key in (
            f"sect_donate_week_{sid}_{week}",
            f"sect_donate_user_d3_{week}",
            f"weekly_donate_d3_{week}",
        ):
            self.assertIsNone(await self.db.ext.get_system_config(key))

    # ===== 9. 灵脉战：拒绝残留 sect_id 的幽灵宗门 =====

    async def test_stronghold_attack_rejects_ghost_sect(self):
        await self._mk_player("ghost1", gold=10000, sect_id=999, sect_position=0)
        stale = await self._fresh("ghost1")
        mgr = StrongholdManager(self.db)
        ok, msg = await mgr.attack(stale, 1, 1000)
        self.assertFalse(ok)
        self.assertIn("宗门信息异常", msg)
        fresh = await self._fresh("ghost1")
        self.assertEqual(fresh.gold, 10000)
        self.assertEqual(stale.gold, 10000)
        self.assertIsNone(await self.db.ext.get_system_config(mgr._data_key(current_week())))

    # ===== 10. 灵脉战：幽灵宗门不能抢占已有据点，正常宗门仍可进攻 =====

    async def test_stronghold_ghost_sect_cannot_steal_occupied_spot(self):
        sid = await self._mk_sect("天剑门", "owner2")
        await self._mk_player("owner2", gold=10000, sect_id=sid, sect_position=0)
        await self._mk_player("ghost2", gold=10000, sect_id=999, sect_position=0)
        mgr = StrongholdManager(self.db)
        ok, msg = await mgr.attack(await self._fresh("owner2"), 1, 1000)
        self.assertTrue(ok, msg)
        ghost = await self._fresh("ghost2")
        ok2, msg2 = await mgr.attack(ghost, 1, 5000)
        self.assertFalse(ok2)
        self.assertIn("宗门信息异常", msg2)
        self.assertEqual((await self._fresh("ghost2")).gold, 10000)
        self.assertEqual(ghost.gold, 10000)
        raw = await self.db.ext.get_system_config(mgr._data_key(current_week()))
        spot = json.loads(raw)["spots"]["1"]
        self.assertEqual(spot["occupant"], sid)
        self.assertEqual(spot["scores"][str(sid)], 1000)
        self.assertNotIn("999", spot["scores"])


if __name__ == "__main__":
    unittest.main()
