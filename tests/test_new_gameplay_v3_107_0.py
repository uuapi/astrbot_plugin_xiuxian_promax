# tests/test_new_gameplay_v3_107_0.py
"""v3.107.0 玩法深化与修正（第四十五批）：玩家悬赏发布/取消、双修发起、结义同心、红包发送/过期退款、炼丹火候幽灵防护"""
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
PlayerBountyManager = _imp("managers.player_bounty_manager").PlayerBountyManager
DualCultivationManager = _imp("managers.dual_cultivation_manager").DualCultivationManager
BrotherhoodManager = _imp("managers.brotherhood_manager").BrotherhoodManager
RedPacketManager = _imp("managers.redpacket_manager").RedPacketManager
AlchemyManager = _imp("managers.alchemy_manager").AlchemyManager


class NewGameplayV31070Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31070.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.bounty = PlayerBountyManager(self.db)
        self.dual = DualCultivationManager(self.db)
        self.brotherhood = BrotherhoodManager(self.db)
        self.rp = RedPacketManager(self.db)
        self.alchemy = AlchemyManager(self.db, self.cm, self.ring)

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

    # ===== 1. 玩家悬赏发布：幽灵玩家不能发布悬赏 =====

    async def test_player_bounty_post_rejects_missing_player(self):
        await self._mk_player("pbp_ghost", gold=5000)
        stale = await self._fresh("pbp_ghost")
        await self._delete_player("pbp_ghost")
        ok, msg = await self.bounty.post(stale, "采集灵草", 1000)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(await self.db.ext.get_system_config("pblty_pool"))

    # ===== 2. 玩家悬赏取消：幽灵发布者不能取消悬赏/触发违约金 =====

    async def test_player_bounty_cancel_rejects_missing_poster(self):
        await self._mk_player("pbc_poster", gold=5000)
        await self._mk_player("pbc_taker", gold=0)
        poster = await self._fresh("pbc_poster")
        taker = await self._fresh("pbc_taker")
        ok, msg = await self.bounty.post(poster, "采集灵草", 2000)
        self.assertTrue(ok, msg)
        ok, msg = await self.bounty.take(taker, 1)
        self.assertTrue(ok, msg)
        stale = await self._fresh("pbc_poster")
        await self._delete_player("pbc_poster")
        ok, msg = await self.bounty.cancel(stale, 1)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        pool = json.loads(await self.db.ext.get_system_config("pblty_pool"))
        self.assertEqual(len(pool), 1, "幽灵发布者不得取消悬赏")
        self.assertEqual(pool[0]["id"], 1)
        self.assertEqual((await self._fresh("pbc_taker")).gold, 0, "幽灵取消不得发放违约金")

    # ===== 3. 双修发起：幽灵玩家不能创建双修请求 =====

    async def test_dual_send_rejects_missing_initiator(self):
        await self._mk_player("dc_target", exp=0)
        await self._mk_player("dc_ghost", exp=0)
        stale = await self._fresh("dc_ghost")
        await self._delete_player("dc_ghost")
        ok, msg = await self.dual.send_request(stale, "dc_target")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM dual_cultivation_requests WHERE target_id = ?",
            ("dc_target",),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 0, "幽灵玩家不应写入双修请求")

    # ===== 4. 双修发起：请求发起者道号取事务内最新玩家数据 =====

    async def test_dual_send_uses_fresh_initiator_name(self):
        await self._mk_player("dc_from", exp=0, user_name="真名道友")
        await self._mk_player("dc_target2", exp=0)
        stale = await self._fresh("dc_from")
        stale.user_name = "过期旧名"
        ok, msg = await self.dual.send_request(stale, "dc_target2")
        self.assertTrue(ok, msg)
        async with self.db.conn.execute(
            "SELECT from_name FROM dual_cultivation_requests WHERE target_id = ?",
            ("dc_target2",),
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], "真名道友", "双修请求应使用最新玩家道号")

    # ===== 5. 结义同心：幽灵成员不能累积义气/领奖励 =====

    async def test_brotherhood_contribute_rejects_missing_member(self):
        await self._mk_player("bhc_leader")
        await self._mk_player("bhc_ghost")
        now = int(time.time())
        data = {
            "id": "bhc1", "name": "同心社", "leader": "bhc_leader", "yixi": 0,
            "members": {
                "bhc_leader": {"name": "bhc_leader", "joined": now - 10},
                "bhc_ghost": {"name": "bhc_ghost", "joined": now},
            },
            "created": now,
        }
        data_key = f"{self.brotherhood.DATA_PREFIX}bhc1"
        await self.db.ext.set_system_config(data_key, json.dumps(data, ensure_ascii=False))
        await self.db.ext.set_system_config(f"{self.brotherhood.OF_PREFIX}bhc_leader", "bhc1")
        await self.db.ext.set_system_config(f"{self.brotherhood.OF_PREFIX}bhc_ghost", "bhc1")
        stale = await self._fresh("bhc_ghost")
        await self._delete_player("bhc_ghost")
        ok, msg = await self.brotherhood.contribute(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(data_key))
        self.assertEqual(after.get("yixi"), 0, "幽灵成员不得累积义气值")
        day = time.strftime("%Y%m%d")
        self.assertIsNone(
            await self.db.ext.get_system_config(f"brotherhood_daily_bhc_ghost_{day}")
        )

    # ===== 6. 结义同心：幽灵成员不能触发升级礼 =====

    async def test_brotherhood_contribute_ghost_no_level_up_reward(self):
        await self._mk_player("bhl_leader", gold=0, exp=0)
        await self._mk_player("bhl_ghost")
        now = int(time.time())
        data = {
            "id": "bhl1", "name": "升级社", "leader": "bhl_leader", "yixi": 90,
            "members": {
                "bhl_leader": {"name": "bhl_leader", "joined": now - 10},
                "bhl_ghost": {"name": "bhl_ghost", "joined": now},
            },
            "created": now,
        }
        data_key = f"{self.brotherhood.DATA_PREFIX}bhl1"
        await self.db.ext.set_system_config(data_key, json.dumps(data, ensure_ascii=False))
        await self.db.ext.set_system_config(f"{self.brotherhood.OF_PREFIX}bhl_leader", "bhl1")
        await self.db.ext.set_system_config(f"{self.brotherhood.OF_PREFIX}bhl_ghost", "bhl1")
        stale = await self._fresh("bhl_ghost")
        await self._delete_player("bhl_ghost")
        ok, msg = await self.brotherhood.contribute(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(data_key))
        self.assertEqual(after.get("yixi"), 90, "幽灵成员不得推进结义等级")
        leader = await self._fresh("bhl_leader")
        self.assertEqual(leader.gold, 0, "幽灵成员不得触发结义升级礼")
        self.assertEqual(leader.experience, 0)

    # ===== 7. 红包发送：幽灵玩家不能发红包 =====

    async def test_redpacket_send_rejects_missing_player(self):
        await self._mk_player("rp_ghost_send", gold=1000)
        stale = await self._fresh("rp_ghost_send")
        await self._delete_player("rp_ghost_send")
        ok, msg = await self.rp.send(stale, 100, 1)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM system_config WHERE key LIKE 'rp_%'"
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 0, "幽灵玩家不应创建红包")

    # ===== 8. 红包过期退款：发送者已删号时不虚报已退回 =====

    async def test_redpacket_expired_missing_sender_message(self):
        await self._mk_player("rp_ghost_owner", gold=0)
        await self._delete_player("rp_ghost_owner")
        pid = "rp107exp"
        now = int(time.time())
        state = {
            "sender": "rp_ghost_owner", "sender_name": "幽灵发送者",
            "total": 1000, "count": 1, "shares": [1000],
            "claimed": {}, "created_at": now - 1000, "expire_ts": now - 10,
        }
        key = self.rp._key(pid)
        slot_key = f"rp_{pid}_0"
        await self.db.ext.set_system_config(key, json.dumps(state, ensure_ascii=False))
        await self.db.ext.set_system_config(slot_key, "1")
        expired, msg = await self.rp._refund_if_expired(pid, state)
        self.assertTrue(expired)
        self.assertIn("发送者已不存在", msg)
        self.assertIn("无法退回", msg)
        self.assertNotIn("已退回发送者", msg)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertTrue(after.get("expired"))
        self.assertIsNone(await self.db.ext.get_system_config(slot_key))

    # ===== 9. 炼丹火候选择：幽灵玩家不能改写火候状态 =====

    async def test_alchemy_set_fire_choice_rejects_missing_player(self):
        await self._mk_player("al_ghost")
        key = self.alchemy.FIRE_STATE_PREFIX + "al_ghost"
        state = {
            "pill_id": 1, "recipe": "炼气丹",
            "expire": int(time.time()) + 180, "choice": "3",
        }
        await self.db.ext.set_system_config(key, json.dumps(state, ensure_ascii=False))
        await self._delete_player("al_ghost")
        ok, msg = await self.alchemy.set_fire_choice("al_ghost", "1")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(after.get("choice"), "3", "幽灵玩家不得改写火候状态")

    # ===== 10. 炼丹火候取出：幽灵玩家不能消费火候状态 =====

    async def test_alchemy_pop_fire_state_rejects_missing_player(self):
        await self._mk_player("al_ghost2")
        key = self.alchemy.FIRE_STATE_PREFIX + "al_ghost2"
        state = {
            "pill_id": 1, "recipe": "炼气丹",
            "expire": int(time.time()) + 180, "choice": "2",
        }
        await self.db.ext.set_system_config(key, json.dumps(state, ensure_ascii=False))
        await self._delete_player("al_ghost2")
        pill_id, choice = await self.alchemy.pop_fire_state("al_ghost2")
        self.assertIsNone(pill_id)
        self.assertIsNone(choice)
        self.assertIsNotNone(
            await self.db.ext.get_system_config(key),
            "幽灵玩家不得消费炼丹火候状态",
        )


if __name__ == "__main__":
    unittest.main()
