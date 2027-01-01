# tests/test_new_gameplay_v3_91_0.py
"""v3.91.0 玩法深化与修正（第二十九批）：日常任务接取原子化/过期任务一致性 · 飞升转生单事务与新鲜快照"""
import asyncio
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
DailyTaskManager = _imp("managers.daily_task_manager").DailyTaskManager
ReincarnationManager = _imp("managers.reincarnation_manager").ReincarnationManager


class NewGameplayV3910Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3910.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.tasks = DailyTaskManager(self.db)
        self.reinc = ReincarnationManager(self.db, self.cm, None)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=0, fate=0, reinc=0, items=None, bonus=None):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000, fate_points=fate, reincarnation_count=reinc,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        p.permanent_bonus = json.dumps(bonus or {}, ensure_ascii=False)
        await self.db.create_player(p)
        await self.db.update_player_fields(
            uid, level_index=level, gold=gold, experience=exp,
            fate_points=fate, reincarnation_count=reinc,
            storage_ring_items=json.dumps(items or {}, ensure_ascii=False),
            pills_inventory="{}",
            permanent_bonus=json.dumps(bonus or {}, ensure_ascii=False),
        )
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _task_count(self, uid):
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM daily_tasks WHERE user_id = ?", (uid,)
        ) as cur:
            row = await cur.fetchone()
        return int(row[0] or 0)

    # ===== 1. 日常任务接取：名额占用与任务写入原子化 =====

    async def test_generate_task_rolls_back_slot_on_random_failure(self):
        await self._mk_player("dt_rand", level=0)
        player = await self._fresh("dt_rand")
        date = time.strftime("%Y%m%d")
        limit_key = f"task_accept_dt_rand_黄_{date}"
        with patch("random.choice", side_effect=RuntimeError("choice boom")):
            ok, msg = await self.tasks.generate_task(player, "黄")
        self.assertFalse(ok)
        self.assertIn("接取任务失败", msg)
        used = await self.db.ext.syscfg_get_number(limit_key)
        self.assertEqual(used, 0, "随机抽取异常不得吞掉每日接取名额")
        self.assertEqual(await self._task_count("dt_rand"), 0, "异常不得留下任务行")

    async def test_generate_task_rolls_back_slot_when_insert_fails(self):
        await self._mk_player("dt_ins", level=0)
        player = await self._fresh("dt_ins")
        date = time.strftime("%Y%m%d")
        limit_key = f"task_accept_dt_ins_黄_{date}"
        await self.db.conn.execute(
            "CREATE TRIGGER fail_daily_task_insert BEFORE INSERT ON daily_tasks "
            "BEGIN SELECT RAISE(ABORT, 'insert boom'); END"
        )
        await self.db.conn.commit()
        ok, msg = await self.tasks.generate_task(player, "黄")
        self.assertFalse(ok)
        self.assertIn("接取任务失败", msg)
        self.assertEqual(await self.db.ext.syscfg_get_number(limit_key), 0,
                         "任务写入失败必须回滚名额占用")
        self.assertEqual(await self._task_count("dt_ins"), 0)
        await self.db.conn.execute("DROP TRIGGER fail_daily_task_insert")
        await self.db.conn.commit()
        ok2, msg2 = await self.tasks.generate_task(player, "黄")
        self.assertTrue(ok2, msg2)
        self.assertEqual(await self.db.ext.syscfg_get_number(limit_key), 1)
        self.assertEqual(await self._task_count("dt_ins"), 1)

    async def test_generate_task_uses_fresh_level_and_commits_task(self):
        await self._mk_player("dt_fresh", level=10)
        stale = await self._fresh("dt_fresh")
        stale.level_index = 0
        ok, msg = await self.tasks.generate_task(stale, "天")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("dt_fresh")
        self.assertEqual(await self._task_count("dt_fresh"), 1)
        self.assertEqual(
            await self.db.ext.syscfg_get_number(
                f"task_accept_dt_fresh_天_{time.strftime('%Y%m%d')}"
            ),
            1,
        )
        async with self.db.conn.execute(
            "SELECT rewards_json FROM daily_tasks WHERE user_id = ?", ("dt_fresh",)
        ) as cur:
            row = await cur.fetchone()
        rewards = json.loads(row[0])
        self.assertEqual(rewards["exp"], int(30000 * (1 + fresh.level_index * 0.15)),
                         "任务奖励应按事务内最新境界缩放")

    async def test_generate_task_pool_exhausted_does_not_consume_slot(self):
        await self._mk_player("dt_pool", level=0)
        player = await self._fresh("dt_pool")
        pool = self.tasks.get_daily_pool("dt_pool", "黄")
        self.assertTrue(pool)
        template = pool[0][1]
        await self.db.conn.execute(
            "INSERT INTO daily_tasks (user_id, task_level, title, target_type, target_count, "
            "current_progress, rewards_json, status, expire_time) VALUES (?, '黄', ?, ?, ?, 0, '{}', 1, ?)",
            ("dt_pool", template["title"], template["type"], template["count"],
             int(time.time()) + 3600),
        )
        await self.db.conn.commit()
        date = time.strftime("%Y%m%d")
        limit_key = f"task_accept_dt_pool_黄_{date}"
        with patch.object(self.tasks, "get_daily_pool", return_value=[pool[0]]):
            ok, msg = await self.tasks.generate_task(player, "黄")
        self.assertFalse(ok)
        self.assertIn("都已接取", msg)
        self.assertEqual(await self.db.ext.syscfg_get_number(limit_key), 0,
                         "任务池耗尽不得消耗每日接取名额")
        self.assertEqual(await self._task_count("dt_pool"), 1)

    async def test_generate_task_concurrent_respects_limit(self):
        await self._mk_player("dt_conc", level=10)
        p1 = await self._fresh("dt_conc")
        p2 = await self._fresh("dt_conc")
        p3 = await self._fresh("dt_conc")
        results = await asyncio.gather(
            self.tasks.generate_task(p1, "天"),
            self.tasks.generate_task(p2, "天"),
            self.tasks.generate_task(p3, "天"),
        )
        ok_count = sum(1 for ok, _ in results if ok)
        self.assertEqual(ok_count, 1, "并发接取天阶任务不得超过每日 1 次上限")
        self.assertTrue(any("次数已用尽" in msg for ok, msg in results if not ok))
        self.assertEqual(
            await self.db.ext.syscfg_get_number(
                f"task_accept_dt_conc_天_{time.strftime('%Y%m%d')}"
            ),
            1,
        )
        self.assertEqual(await self._task_count("dt_conc"), 1)

    # ===== 2. 日常任务过期一致性：过期任务不计进度、不可领奖 =====

    async def test_expired_task_ignored_by_progress_and_claim(self):
        await self._mk_player("dt_exp", gold=0, exp=0)
        player = await self._fresh("dt_exp")
        past = int(time.time()) - 60
        await self.db.conn.execute(
            "INSERT INTO daily_tasks (user_id, task_level, title, target_type, target_count, "
            "current_progress, rewards_json, status, expire_time) VALUES (?, '黄', '过期进行中', "
            "'check_in', 2, 0, '{}', 1, ?)",
            ("dt_exp", past),
        )
        await self.db.conn.execute(
            "INSERT INTO daily_tasks (user_id, task_level, title, target_type, target_count, "
            "current_progress, rewards_json, status, expire_time) VALUES (?, '黄', '过期已完成', "
            "'check_in', 1, 1, ?, 2, ?)",
            ("dt_exp", json.dumps({"exp": 1000, "gold": 500, "materials": []}), past),
        )
        await self.db.conn.commit()
        await self.db.ext.add_task_progress("dt_exp", "check_in", 1)
        async with self.db.conn.execute(
            "SELECT title, current_progress, status FROM daily_tasks WHERE user_id = ? "
            "ORDER BY id", ("dt_exp",)
        ) as cur:
            rows = [tuple(r) for r in await cur.fetchall()]
        self.assertEqual(rows[0][1], 0, "过期任务不得继续累计进度")
        self.assertEqual(rows[0][2], 1)
        ok, msg, items = await self.tasks.claim_rewards(player)
        self.assertFalse(ok)
        self.assertIn("没有已完成待领取", msg)
        self.assertEqual(items, [])
        fresh = await self._fresh("dt_exp")
        self.assertEqual(fresh.gold, 0, "过期任务不得发放灵石")
        self.assertEqual(fresh.experience, 0, "过期任务不得发放修为")

    # ===== 3. 飞升转生：事务内新鲜快照、轮回玉与轮回复位同事务 =====

    async def test_reincarnate_uses_fresh_state_and_grants_jade_atomically(self):
        max_level = len(self.cm.get_level_data("灵修")) - 1
        await self._mk_player(
            "rc1", gold=50000, exp=200000, level=max_level, fate=50, reinc=0,
            items={"灵草": 2}, bonus={"titles": {"仙途新星": 1.0}, "keep": 7},
        )
        stale = await self._fresh("rc1")
        stale.level_index = 0
        stale.experience = 1
        stale.gold = 0
        stale.fate_points = 0
        stale.reincarnation_count = 5
        stale.set_storage_ring_items({})
        ok, msg = await self.reinc.try_reincarnate(stale, "灵草")
        self.assertTrue(ok, msg)
        self.assertIn("飞升成功", msg)
        self.assertIn("轮回玉", msg)
        fresh = await self._fresh("rc1")
        self.assertEqual(fresh.level_index, 0)
        self.assertEqual(fresh.experience, 0)
        self.assertEqual(fresh.gold, 1000)
        self.assertEqual(fresh.reincarnation_count, 1)
        expected_points = 100 + int(__import__("math").log10(200000) * 10) + 50
        self.assertEqual(fresh.fate_points, expected_points,
                         "仙缘点应按事务内最新修为/周目/仙缘点计算")
        self.assertEqual(fresh.get_storage_ring_items(), {})
        self.assertEqual(fresh.get_pills_inventory(), {})
        bonus = json.loads(fresh.permanent_bonus)
        self.assertEqual(bonus.get("keep"), 7, "转生不得覆盖永久加成中的其他字段")
        self.assertEqual(bonus.get("titles"), {"仙途新星": 1.0})
        self.assertEqual(bonus.get("heirloom"), {"name": "灵草", "sealed": True})
        jade = await self.db.ext.syscfg_get_number("samsara_jade_rc1")
        self.assertEqual(jade, 2000, "轮回玉应按事务内最新前世修为 1% 发放")
        self.assertEqual(stale.level_index, 0, "飞升后应同步调用方对象")
        self.assertEqual(stale.gold, 1000)
        self.assertEqual(stale.experience, 0)
        self.assertEqual(stale.fate_points, expected_points)
        self.assertEqual(stale.reincarnation_count, 1)
        self.assertEqual(json.loads(stale.permanent_bonus).get("heirloom"),
                         {"name": "灵草", "sealed": True})
        self.assertEqual(stale.get_storage_ring_items(), {})

    async def test_reincarnate_rejects_stale_heirloom_not_in_db(self):
        max_level = len(self.cm.get_level_data("灵修")) - 1
        await self._mk_player("rc2", gold=50000, exp=100000, level=max_level)
        stale = await self._fresh("rc2")
        stale.set_storage_ring_items({"灵草": 1})
        ok, msg = await self.reinc.try_reincarnate(stale, "灵草")
        self.assertFalse(ok)
        self.assertIn("并没有【灵草】", msg)
        fresh = await self._fresh("rc2")
        self.assertEqual(fresh.level_index, max_level, "传家宝校验失败不得飞升")
        self.assertEqual(fresh.gold, 50000)
        self.assertEqual(fresh.experience, 100000)
        self.assertEqual(await self.db.ext.syscfg_get_number("samsara_jade_rc2"), 0,
                         "校验失败不得发放轮回玉")

    async def test_reincarnate_failure_rolls_back_jade_and_caller(self):
        max_level = len(self.cm.get_level_data("灵修")) - 1
        await self._mk_player(
            "rc3", gold=50000, exp=100000, level=max_level, fate=10,
            items={"灵草": 1}, bonus={"titles": {"仙途新星": 1.0}},
        )
        caller = await self._fresh("rc3")
        await self.db.conn.execute(
            "CREATE TRIGGER fail_reinc_update BEFORE UPDATE ON players "
            "WHEN NEW.level_index = 0 BEGIN SELECT RAISE(ABORT, 'reinc boom'); END"
        )
        await self.db.conn.commit()
        ok, msg = await self.reinc.try_reincarnate(caller, "灵草")
        self.assertFalse(ok)
        self.assertIn("飞升失败", msg)
        self.assertEqual(await self.db.ext.syscfg_get_number("samsara_jade_rc3"), 0,
                         "转生事务失败不得预先发放轮回玉")
        fresh = await self._fresh("rc3")
        self.assertEqual(fresh.level_index, max_level, "失败不得重置境界")
        self.assertEqual(fresh.gold, 50000)
        self.assertEqual(fresh.experience, 100000)
        self.assertEqual(fresh.reincarnation_count, 0)
        self.assertEqual(fresh.fate_points, 10)
        self.assertEqual(fresh.get_storage_ring_items(), {"灵草": 1})
        self.assertEqual(json.loads(fresh.permanent_bonus).get("titles"),
                         {"仙途新星": 1.0})
        self.assertEqual(caller.level_index, max_level, "失败不得污染调用方对象")
        self.assertEqual(caller.gold, 50000)
        self.assertEqual(caller.experience, 100000)
        self.assertEqual(caller.reincarnation_count, 0)
        self.assertEqual(caller.fate_points, 10)
        self.assertEqual(caller.get_storage_ring_items(), {"灵草": 1})
        self.assertIsNone(await self.db.ext.get_system_config("reinc_lock_rc3"),
                          "失败后应释放飞升锁")


if __name__ == "__main__":
    unittest.main(verbosity=2)
