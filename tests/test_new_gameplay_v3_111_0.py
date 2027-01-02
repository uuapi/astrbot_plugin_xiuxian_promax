# tests/test_new_gameplay_v3_111_0.py
"""v3.111.0 玩法深化与修正（第四十九批）：双修接受、离线信箱、日常任务领奖、悬赏助力、轮回玉发放幽灵与最新道号防护"""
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
DualCultivationManager = _imp("managers.dual_cultivation_manager").DualCultivationManager
MailboxManager = _imp("managers.enhance_systems").MailboxManager
DailyTaskManager = _imp("managers.daily_task_manager").DailyTaskManager
BountyAssist = _imp("managers.sect_coop").BountyAssist
SamsaraManager = _imp("managers.samsara_manager").SamsaraManager


class NewGameplayV31110Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31110.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.dual = DualCultivationManager(self.db)
        self.mailbox = MailboxManager(self.db)
        self.tasks = DailyTaskManager(self.db)
        self.assist = BountyAssist(self.db)
        self.samsara = SamsaraManager(self.db)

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

    async def _mk_active_bounty(self, target_id, bounty_id=1, stone=1000, exp=2000):
        now = int(time.time())
        await self.db.conn.execute(
            "INSERT INTO bounty_tasks (user_id, bounty_id, bounty_name, target_type, "
            "target_count, current_progress, rewards, start_time, expire_time, status) "
            "VALUES (?, ?, '除妖悬赏', 'hunt', 1, 0, ?, ?, ?, 1)",
            (target_id, bounty_id, json.dumps({"stone": stone, "exp": exp}), now, now + 3600),
        )
        await self.db.conn.commit()

    # ===== 1. 双修接受：成功提示使用事务内最新发起者道号 =====

    async def test_dual_accept_uses_fresh_initiator_name(self):
        await self._mk_player("dc_rename", exp=10000, level=10, user_name="旧道号")
        await self._mk_player("dc_accept", exp=20000, level=10)
        initiator = await self._fresh("dc_rename")
        ok_send, msg_send = await self.dual.send_request(initiator, "dc_accept")
        self.assertTrue(ok_send, msg_send)
        await self.db.update_player_fields("dc_rename", user_name="新道号")
        acceptor = await self._fresh("dc_accept")
        ok, msg = await self.dual.accept_request(acceptor)
        self.assertTrue(ok, msg)
        self.assertIn("新道号", msg)
        self.assertNotIn("旧道号", msg, "双修成功提示应使用最新道号")

    # ===== 2. 双修接受：幽灵接收者返回玩家数据不存在且保留请求 =====

    async def test_dual_accept_missing_acceptor_message(self):
        await self._mk_player("dc_from2", exp=10000, level=10)
        await self._mk_player("dc_accept2", exp=20000, level=10)
        initiator = await self._fresh("dc_from2")
        ok_send, msg_send = await self.dual.send_request(initiator, "dc_accept2")
        self.assertTrue(ok_send, msg_send)
        stale_acceptor = await self._fresh("dc_accept2")
        await self._delete_player("dc_accept2")
        ok, msg = await self.dual.accept_request(stale_acceptor)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM dual_cultivation_requests WHERE target_id = ?",
            ("dc_accept2",),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 1, "幽灵接收者不得吞掉双修请求")

    # ===== 3. 离线信箱：幽灵收件人不能创建/追加信箱 =====

    async def test_mailbox_send_rejects_missing_player(self):
        await self._mk_player("mb_ghost")
        await self._delete_player("mb_ghost")
        await self.mailbox.send("mb_ghost", "系统", "测试信件")
        self.assertIsNone(
            await self.db.ext.get_system_config("mailbox_mb_ghost"),
            "幽灵玩家不应收到离线信件",
        )

    # ===== 4. 离线信箱：幽灵玩家查看不标记已读并返回玩家不存在 =====

    async def test_mailbox_view_ghost_does_not_mark_read(self):
        stale = await self._mk_player("mb_view_ghost")
        key = "mailbox_mb_view_ghost"
        mails = [{"from": "系统", "content": "测试信件", "time": int(time.time()), "read": False}]
        await self.db.ext.set_system_config(key, json.dumps(mails, ensure_ascii=False))
        await self._delete_player("mb_view_ghost")
        msg = await self.mailbox.view(stale)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertFalse(after[0].get("read"), "幽灵玩家查看信箱不得标记已读")

    # ===== 5. 日常任务领奖：幽灵玩家不能结算已完成任务 =====

    async def test_daily_task_claim_rejects_missing_player_with_completed(self):
        stale = await self._mk_player("dt_ghost")
        rewards = json.dumps({"exp": 1000, "gold": 500, "materials": []})
        await self.db.conn.execute(
            "INSERT INTO daily_tasks (user_id, task_level, title, target_type, target_count, "
            "current_progress, rewards_json, status, expire_time) VALUES (?, '黄', '晨钟暮鼓', "
            "'check_in', 1, 1, ?, 2, ?)",
            ("dt_ghost", rewards, int(time.time()) + 3600),
        )
        await self.db.conn.commit()
        await self._delete_player("dt_ghost")
        ok, msg, items = await self.tasks.claim_rewards(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertEqual(items, [])
        async with self.db.conn.execute(
            "SELECT status FROM daily_tasks WHERE user_id = ?", ("dt_ghost",)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 2, "幽灵玩家不得消耗任务领奖状态")

    # ===== 6. 日常任务领奖：幽灵玩家无任务时也返回玩家不存在 =====

    async def test_daily_task_claim_ghost_without_tasks_message(self):
        stale = await self._mk_player("dt_ghost2")
        await self._delete_player("dt_ghost2")
        ok, msg, items = await self.tasks.claim_rewards(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertEqual(items, [])

    # ===== 7. 悬赏助力：幽灵助力者不能登记名额/领取奖励 =====

    async def test_bounty_assist_rejects_missing_helper(self):
        await self._mk_player("ba_target")
        stale = await self._mk_player("ba_helper")
        await self._mk_active_bounty("ba_target", bounty_id=1)
        await self._delete_player("ba_helper")
        ok, msg = await self.assist.assist(stale, "ba_target")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(
            await self.db.ext.get_system_config("bounty_assist_bounty_1"),
            "幽灵助力者不得占用助力名额",
        )

    # ===== 8. 悬赏助力：信箱通知使用事务内最新道号 =====

    async def test_bounty_assist_mailbox_uses_fresh_name(self):
        await self._mk_player("ba_target2")
        await self._mk_player("ba_helper2", user_name="真名道友")
        await self._mk_active_bounty("ba_target2", bounty_id=2)
        stale = await self._fresh("ba_helper2")
        stale.user_name = "过期旧名"
        ok, msg = await self.assist.assist(stale, "ba_target2")
        self.assertTrue(ok, msg)
        raw = await self.db.ext.get_system_config("mailbox_ba_target2")
        self.assertIsNotNone(raw)
        self.assertIn("真名道友", raw, "助力信箱应使用最新道号")
        self.assertNotIn("过期旧名", raw)

    # ===== 9. 轮回玉发放：幽灵玩家不能获得轮回玉 =====

    async def test_samsara_grant_jade_rejects_missing_player(self):
        await self._mk_player("sj_ghost")
        await self._delete_player("sj_ghost")
        got = await self.samsara.grant_jade("sj_ghost", 100000)
        self.assertEqual(got, 0)
        self.assertIsNone(
            await self.db.ext.get_system_config("samsara_jade_sj_ghost"),
            "幽灵玩家不得获得轮回玉",
        )

    # ===== 10. 轮回玉发放：幽灵玩家不能累加既有轮回玉 =====

    async def test_samsara_grant_jade_ghost_does_not_increment_existing(self):
        await self._mk_player("sj_ghost2")
        await self.db.ext.set_system_config("samsara_jade_sj_ghost2", "5")
        await self._delete_player("sj_ghost2")
        got = await self.samsara.grant_jade("sj_ghost2", 100000)
        self.assertEqual(got, 0)
        self.assertEqual(await self.samsara.get_jade("sj_ghost2"), 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
