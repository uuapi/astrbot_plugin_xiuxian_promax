# tests/test_new_gameplay_v3_61_0.py
"""v3.61.0 新玩法回归测试：结义副本 / 灵茶会"""
import asyncio
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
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
BrotherhoodManager = _imp("managers.brotherhood_manager").BrotherhoodManager
BrotherhoodRaidManager = _imp("managers.brotherhood_raid_manager").BrotherhoodRaidManager
TeaPartyManager = _imp("managers.tea_party_manager").TeaPartyManager
BrotherhoodRaidHandlers = _imp("handlers.brotherhood_raid_handlers").BrotherhoodRaidHandlers
TeaPartyHandlers = _imp("handlers.tea_party_handlers").TeaPartyHandlers


class FakeEvent:
    def __init__(self, uid, text="", group_id="g1"):
        self._uid = str(uid)
        self._group_id = group_id
        self.message_str = text
        self.replies = []
        self.message_obj = SimpleNamespace(message_str=text, message=[])

    def get_sender_id(self):
        return self._uid

    def get_self_id(self):
        return "bot"

    def get_message_str(self):
        return self.message_str

    def get_group_id(self):
        return self._group_id

    def plain_result(self, msg):
        self.replies.append(str(msg))
        return str(msg)


class NewGameplayV3610Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3610.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        await self.db.ensure_performance_indexes()
        self.cm = ConfigManager(ROOT)
        self.bh = BrotherhoodManager(self.db)
        self.raid = BrotherhoodRaidManager(self.db)
        self.tea = TeaPartyManager(self.db)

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

    async def _mk_brotherhood(self, leader="r1", name="桃源五友", members=("r1", "r2", "r3"), level=0):
        for uid in members:
            await self._mk_player(uid, level=level, gold=10000)
        leader_p = await self._fresh(leader)
        ok, msg = await self.bh.create_brotherhood(leader_p, name)
        self.assertTrue(ok, msg)
        for uid in members:
            if uid == leader:
                continue
            p = await self._fresh(uid)
            ok, msg = await self.bh.join_brotherhood(p, name)
            self.assertTrue(ok, msg)
        bh_id = await self.db.ext.get_system_config(f"brotherhood_of_{leader}")
        return bh_id

    # ===== 1. 结义副本 =====

    async def test_raid_no_brotherhood_rejected(self):
        p = await self._mk_player("solo")
        panel = await self.raid.get_panel(p)
        self.assertIn("尚未结义", panel)
        ok, msg = await self.raid.challenge(p)
        self.assertFalse(ok)
        self.assertIn("尚未结义", msg)
        ok, msg = await self.raid.claim(p)
        self.assertFalse(ok)
        self.assertIn("尚未结义", msg)

    async def test_raid_challenge_daily_limit_damage_and_panel(self):
        await self._mk_brotherhood(leader="r1", members=("r1", "r2"), level=5)
        p1 = await self._fresh("r1")
        panel = await self.raid.get_panel(p1)
        self.assertIn("义盟妖王", panel)
        self.assertIn("桃源五友", panel)
        self.assertIn("今日剩余挑战：2/2", panel)
        self.assertIn("12000", panel.replace(",", ""))  # 8000*1 + 2000*2

        with patch("random.randint", return_value=300):
            ok, msg = await self.raid.challenge(p1)
        self.assertTrue(ok, msg)
        self.assertIn("造成了 2,250 点伤害", msg)  # 600 + 5*250 + 1*100 + 300
        self.assertIn("今日剩余挑战：1/2", msg)
        raid = json.loads(await self.db.ext.get_system_config(f"brotherhood_raid_{await self.db.ext.get_system_config('brotherhood_of_r1')}"))
        self.assertEqual(raid["max_hp"], 12000)
        self.assertEqual(raid["hp"], 9750)
        self.assertEqual(raid["participants"]["r1"]["damage"], 2250)
        self.assertEqual(raid["participants"]["r1"]["attacks"], 1)
        today = time.strftime("%Y%m%d")
        self.assertEqual(
            await self.db.ext.get_system_config(f"brotherhood_raid_daily_r1_{today}"), "1"
        )

        with patch("random.randint", return_value=0):
            ok, msg = await self.raid.challenge(p1)
        self.assertTrue(ok, msg)
        self.assertIn("造成了 1,950 点伤害", msg)  # 600 + 1250 + 100 + 0
        self.assertIn("今日剩余挑战：0/2", msg)

        with patch("random.randint", return_value=0):
            ok, msg = await self.raid.challenge(p1)
        self.assertFalse(ok)
        self.assertIn("次数已用完", msg)
        raid = json.loads(await self.db.ext.get_system_config(f"brotherhood_raid_{await self.db.ext.get_system_config('brotherhood_of_r1')}"))
        self.assertEqual(raid["participants"]["r1"]["attacks"], 2)
        self.assertEqual(raid["hp"], 7800)

        panel = await self.raid.get_panel(await self._fresh("r1"))
        self.assertIn("今日剩余挑战：0/2", panel)
        self.assertIn("我的伤害：4,200", panel)
        self.assertIn("r1", panel)

    async def test_raid_defeat_claim_rewards_top_bonus_and_rejections(self):
        bh_id = await self._mk_brotherhood(
            leader="r1", members=("r1", "r2", "r3"), level=10,
        )
        # 妖王 HP = 8000*1 + 2000*3 = 14000；每击 600+10*250+100+300 = 3500
        # r1 两击 7000，r2 两击 7000（第 4 击实际伤害 3500）→ 伏诛；r3 未参与
        p1 = await self._fresh("r1")
        p2 = await self._fresh("r2")
        p3 = await self._fresh("r3")
        with patch("random.randint", return_value=300):
            ok, _ = await self.raid.challenge(p1)
            self.assertTrue(ok)
            ok, msg = await self.raid.challenge(p2)
            self.assertTrue(ok)
            ok, _ = await self.raid.challenge(p1)
            self.assertTrue(ok)
            ok, msg = await self.raid.challenge(p2)
            self.assertTrue(ok)
        self.assertIn("妖王伏诛", msg)
        raid = json.loads(await self.db.ext.get_system_config(f"brotherhood_raid_{bh_id}"))
        self.assertEqual(raid["hp"], 0)
        self.assertEqual(raid["status"], "defeated")
        self.assertEqual(raid["participants"]["r1"]["damage"], 7000)
        self.assertEqual(raid["participants"]["r2"]["damage"], 7000)
        self.assertNotIn("r3", raid["participants"])

        # 已伏诛后不可再挑战
        with patch("random.randint", return_value=300):
            ok, msg = await self.raid.challenge(p3)
        self.assertFalse(ok)
        self.assertIn("已被击败", msg)

        # 未参与者不可领奖
        ok, msg = await self.raid.claim(p3)
        self.assertFalse(ok)
        self.assertIn("未参与", msg)

        # 参与者领奖：修为 +8000、灵石 +5000、强化石 x1；伤害榜首额外洗练石 x1
        ok, msg = await self.raid.claim(p1)
        self.assertTrue(ok, msg)
        self.assertIn("洗练石", msg)
        self.assertIn("8,000", msg)
        self.assertIn("5,000", msg)
        fresh1 = await self._fresh("r1")
        self.assertEqual(fresh1.experience, 8000)
        self.assertEqual(fresh1.gold, 13000)  # 创建结义扣 2000 → 8000，再 +5000
        self.assertEqual(fresh1.get_storage_ring_items(), {"强化石": 1, "洗练石": 1})
        # claim 同步玩家对象快照（含奖励增量）
        self.assertEqual(p1.gold, 13000)
        self.assertEqual(p1.experience, 8000)
        self.assertEqual(p1.get_storage_ring_items(), {"强化石": 1, "洗练石": 1})
        # 真实配置物品校验
        self.assertIn("强化石", self.cm.items_data)
        self.assertIn("洗练石", self.cm.items_data)

        # 重复领取拒绝且不重复发奖
        ok, msg = await self.raid.claim(p1)
        self.assertFalse(ok)
        self.assertIn("已领取", msg)
        fresh1 = await self._fresh("r1")
        self.assertEqual(fresh1.gold, 13000)
        self.assertEqual(fresh1.experience, 8000)

        # 非榜首参与者只拿强化石（同为 7000 时仅先达榜首者获额外洗练石）
        ok, msg = await self.raid.claim(p2)
        self.assertTrue(ok, msg)
        self.assertNotIn("洗练石", msg)
        fresh2 = await self._fresh("r2")
        self.assertEqual(fresh2.experience, 8000)
        self.assertEqual(fresh2.gold, 15000)  # 加入结义不扣费：10000 + 5000
        self.assertEqual(fresh2.get_storage_ring_items(), {"强化石": 1})

        # 非榜首参与者只拿强化石
        # （另建一场验证：r2 伤害低于 r1）
        bh2 = await self._mk_brotherhood(leader="q1", name="青云义盟", members=("q1", "q2"), level=0)
        q1 = await self._fresh("q1")
        q2 = await self._fresh("q2")
        with patch("random.randint", return_value=0):
            ok, _ = await self.raid.challenge(q1)
            self.assertTrue(ok)
        # 直接压低妖王血量，由 q2 收尾（q1 伤害更高）
        raid2 = json.loads(await self.db.ext.get_system_config(f"brotherhood_raid_{bh2}"))
        raid2["hp"] = 500
        await self.db.ext.set_system_config(
            f"brotherhood_raid_{bh2}", json.dumps(raid2, ensure_ascii=False)
        )
        with patch("random.randint", return_value=0):
            ok, msg = await self.raid.challenge(q2)
            self.assertTrue(ok)
        self.assertIn("妖王伏诛", msg)
        ok, msg = await self.raid.claim(q2)
        self.assertTrue(ok, msg)
        self.assertNotIn("洗练石", msg)
        self.assertEqual((await self._fresh("q2")).get_storage_ring_items(), {"强化石": 1})

    async def test_raid_weekly_reset_and_claim_before_defeat(self):
        bh_id = await self._mk_brotherhood(leader="w1", name="周常测试", members=("w1", "w2"))
        p1 = await self._fresh("w1")
        panel = await self.raid.get_panel(p1)
        raid = json.loads(await self.db.ext.get_system_config(f"brotherhood_raid_{bh_id}"))
        self.assertEqual(raid["week"], time.strftime("%Y-W%W"))
        self.assertEqual(raid["status"], "active")

        # 未伏诛不可领取
        ok, msg = await self.raid.claim(p1)
        self.assertFalse(ok)
        self.assertIn("尚未伏诛", msg)

        # 伪造旧周已伏诛状态 → 面板自动按当前周重建
        raid["week"] = "2000-W01"
        raid["status"] = "defeated"
        raid["hp"] = 0
        raid["claimed"] = {"w1": 1}
        raid["participants"] = {"w1": {"name": "w1", "damage": 500, "attacks": 1}}
        await self.db.ext.set_system_config(
            f"brotherhood_raid_{bh_id}", json.dumps(raid, ensure_ascii=False)
        )
        panel = await self.raid.get_panel(p1)
        self.assertIn("讨伐中", panel)
        self.assertNotIn("已领取", panel)
        raid_new = json.loads(await self.db.ext.get_system_config(f"brotherhood_raid_{bh_id}"))
        self.assertEqual(raid_new["week"], time.strftime("%Y-W%W"))
        self.assertEqual(raid_new["status"], "active")
        self.assertEqual(raid_new["hp"], raid_new["max_hp"])
        self.assertEqual(raid_new["claimed"], {})
        self.assertEqual(raid_new["participants"], {})

        # 旧周状态下领取应提示本周尚未现世
        await self.db.ext.set_system_config(
            f"brotherhood_raid_{bh_id}", json.dumps(raid, ensure_ascii=False)
        )
        ok, msg = await self.raid.claim(p1)
        self.assertFalse(ok)
        self.assertIn("尚未现世", msg)

    async def test_raid_concurrent_challenge_counts_exactly(self):
        bh_id = await self._mk_brotherhood(leader="c1", name="并发测试", members=("c1", "c2"), level=0)
        p_a = await self._fresh("c1")
        p_b = await self._fresh("c1")
        with patch("random.randint", return_value=0):
            results = await asyncio.gather(
                self.raid.challenge(p_a),
                self.raid.challenge(p_b),
            )
        self.assertEqual(sum(1 for ok, _ in results if ok), 2, results)
        today = time.strftime("%Y%m%d")
        self.assertEqual(
            await self.db.ext.get_system_config(f"brotherhood_raid_daily_c1_{today}"), "2"
        )
        raid = json.loads(await self.db.ext.get_system_config(f"brotherhood_raid_{bh_id}"))
        self.assertEqual(raid["participants"]["c1"]["attacks"], 2)
        self.assertEqual(raid["participants"]["c1"]["damage"], 1400)  # 每击 600+0+100+0
        self.assertEqual(raid["hp"], raid["max_hp"] - 1400)
        with patch("random.randint", return_value=0):
            ok, msg = await self.raid.challenge(await self._fresh("c1"))
        self.assertFalse(ok)
        self.assertIn("次数已用完", msg)

    async def test_raid_handler_parsing(self):
        await self._mk_brotherhood(leader="h1", name="处理器测试", members=("h1",), level=0)
        h = BrotherhoodRaidHandlers(self.db, self.raid)
        ev = FakeEvent("h1", "结义副本")
        async for _ in h.handle_raid(ev, ""):
            pass
        self.assertIn("结义副本", ev.replies[-1])
        self.assertIn("今日剩余挑战：2/2", ev.replies[-1])
        with patch("random.randint", return_value=0):
            ev2 = FakeEvent("h1", "结义副本 挑战")
            async for _ in h.handle_raid(ev2, "挑战"):
                pass
        self.assertIn("造成", ev2.replies[-1])
        ev3 = FakeEvent("h1", "结义副本 领取")
        async for _ in h.handle_raid(ev3, "领取"):
            pass
        self.assertIn("尚未伏诛", ev3.replies[-1])
        ev4 = FakeEvent("h1", "结义副本 乱写")
        async for _ in h.handle_raid(ev4, "乱写"):
            pass
        self.assertIn("用法", ev4.replies[-1])

    # ===== 2. 灵茶会 =====

    async def test_tea_party_requires_group_chat(self):
        p = await self._mk_player("t0", gold=10000)
        for res in (
            await self.tea.get_panel("", p),
            (await self.tea.host("", p, "清心茶"))[1],
            (await self.tea.join("", p))[1],
            (await self.tea.start("", p))[1],
            (await self.tea.leave("", p))[1],
        ):
            self.assertIn("群聊", res)
        h = TeaPartyHandlers(self.db, self.tea)
        ev = FakeEvent("t0", "灵茶会", group_id=None)
        async for _ in h.handle_tea(ev, ""):
            pass
        self.assertIn("群聊", ev.replies[-1])

    async def test_tea_party_host_join_start_rewards(self):
        p1 = await self._mk_player("t1", gold=10000)
        p2 = await self._mk_player("t2", gold=0)
        p3 = await self._mk_player("t3", gold=0)
        panel = await self.tea.get_panel("g1", p1)
        self.assertIn("清心茶", panel)
        self.assertIn("灵芽茶", panel)
        self.assertIn("悟道茶", panel)
        self.assertIn("今日举办剩余：1/1", panel)
        self.assertIn("今日赴会剩余：3/3", panel)

        ok, msg = await self.tea.host("g1", p1, "灵芽茶")
        self.assertTrue(ok, msg)
        self.assertIn("灵芽茶", msg)
        state = json.loads(await self.db.ext.get_system_config("tea_party_g1"))
        self.assertEqual(state["host"], "t1")
        self.assertEqual(state["tea"], "灵芽茶")
        self.assertEqual(len(state["members"]), 1)
        self.assertGreater(state["expires"], int(time.time()))

        # 已有进行中茶会，不能再举办
        ok, msg = await self.tea.host("g1", p2, "清心茶")
        self.assertFalse(ok)
        self.assertIn("已有进行中", msg)

        panel = await self.tea.get_panel("g1", p2)
        self.assertIn("招募中", panel)
        self.assertIn("1/8", panel)

        ok, msg = await self.tea.join("g1", p2)
        self.assertTrue(ok, msg)
        self.assertIn("2/8", msg)
        ok, msg = await self.tea.join("g1", p2)
        self.assertFalse(ok)
        self.assertIn("已在本场", msg)
        ok, msg = await self.tea.join("g1", p3)
        self.assertTrue(ok, msg)
        self.assertIn("3/8", msg)

        # 非举办者不能开始
        ok, msg = await self.tea.start("g1", p2)
        self.assertFalse(ok)
        self.assertIn("只有灵茶会举办者", msg)

        ok, msg = await self.tea.start("g1", p1)
        self.assertTrue(ok, msg)
        self.assertIn("开席", msg)
        self.assertIn("3 人", msg)
        # 3 人：灵石 500+200*3=1100 ×1.5=1650；修为 1000+400*3=2200 ×1.5=3300
        fresh1 = await self._fresh("t1")
        fresh2 = await self._fresh("t2")
        fresh3 = await self._fresh("t3")
        self.assertEqual(fresh1.gold, 10000 - 4000 + 1650)
        self.assertEqual(fresh1.experience, 3300)
        self.assertEqual(fresh1.get_storage_ring_items(), {"强化石": 1, "洗练石": 1})
        self.assertEqual(fresh2.gold, 1650)
        self.assertEqual(fresh2.experience, 3300)
        self.assertEqual(fresh2.get_storage_ring_items(), {"强化石": 1})
        self.assertEqual(fresh3.gold, 1650)
        self.assertEqual(fresh3.experience, 3300)
        self.assertEqual(fresh3.get_storage_ring_items(), {"强化石": 1})
        self.assertIsNone(await self.db.ext.get_system_config("tea_party_g1"))
        today = time.strftime("%Y%m%d")
        self.assertEqual(await self.db.ext.get_system_config(f"tea_party_host_t1_{today}"), "1")
        self.assertEqual(await self.db.ext.get_system_config(f"tea_party_join_t2_{today}"), "1")
        self.assertEqual(await self.db.ext.get_system_config(f"tea_party_join_t3_{today}"), "1")
        self.assertIn("强化石", self.cm.items_data)
        self.assertIn("洗练石", self.cm.items_data)

        # 举办者同日再次举办被拒绝
        ok, msg = await self.tea.host("g1", await self._fresh("t1"), "清心茶")
        self.assertFalse(ok)
        self.assertIn("今日已举办过", msg)
        # 开席后茶会状态已清除
        ok, msg = await self.tea.start("g1", await self._fresh("t1"))
        self.assertFalse(ok)
        self.assertIn("没有进行中", msg)

    async def test_tea_party_default_tea_cancel_and_leave(self):
        p1 = await self._mk_player("t4", gold=10000)
        p2 = await self._mk_player("t5", gold=0)
        p3 = await self._mk_player("t6", gold=0)

        # 默认清心茶；举办者离开取消茶会，未开席不扣茶资、不占举办次数
        ok, msg = await self.tea.host("g2", p1, "")
        self.assertTrue(ok, msg)
        self.assertIn("清心茶", msg)
        ok, msg = await self.tea.join("g2", p2)
        self.assertTrue(ok, msg)
        ok, msg = await self.tea.leave("g2", p3)
        self.assertFalse(ok)
        self.assertIn("不在本场", msg)
        ok, msg = await self.tea.leave("g2", p2)
        self.assertTrue(ok, msg)
        self.assertIn("已离开", msg)
        state = json.loads(await self.db.ext.get_system_config("tea_party_g2"))
        self.assertEqual(list(state["members"].keys()), ["t4"])

        ok, msg = await self.tea.leave("g2", p1)
        self.assertTrue(ok, msg)
        self.assertIn("取消", msg)
        self.assertIsNone(await self.db.ext.get_system_config("tea_party_g2"))
        self.assertEqual((await self._fresh("t4")).gold, 10000)
        today = time.strftime("%Y%m%d")
        self.assertIsNone(await self.db.ext.get_system_config(f"tea_party_host_t4_{today}"))

        # 取消后可重新举办悟道茶
        ok, msg = await self.tea.host("g2", await self._fresh("t4"), "悟道茶")
        self.assertTrue(ok, msg)
        self.assertIn("悟道茶", msg)
        # 仅举办者 1 人时不能开席
        ok, msg = await self.tea.start("g2", await self._fresh("t4"))
        self.assertFalse(ok)
        self.assertIn("至少需要 2 人", msg)
        # 加入后，灵石不足时不能开席，状态保留、次数不消耗
        ok, msg = await self.tea.join("g2", p2)
        self.assertTrue(ok, msg)
        await self.db.update_player_fields("t4", gold=100)
        ok, msg = await self.tea.start("g2", await self._fresh("t4"))
        self.assertFalse(ok)
        self.assertIn("灵石不足", msg)
        self.assertIsNotNone(await self.db.ext.get_system_config("tea_party_g2"))
        self.assertIsNone(await self.db.ext.get_system_config(f"tea_party_host_t4_{today}"))
        self.assertEqual((await self._fresh("t4")).gold, 100)

        # 补足灵石后开席成功，举办者扣 8000、全员按 2 倍结算
        await self.db.update_player_fields("t4", gold=10000)
        ok, msg = await self.tea.start("g2", await self._fresh("t4"))
        self.assertTrue(ok, msg)
        fresh1 = await self._fresh("t4")
        fresh2 = await self._fresh("t5")
        # 2 人：灵石 (500+400)*2=1800；修为 (1000+800)*2=3600
        self.assertEqual(fresh1.gold, 10000 - 8000 + 1800)
        self.assertEqual(fresh1.experience, 3600)
        self.assertEqual(fresh1.get_storage_ring_items(), {"强化石": 1, "洗练石": 1})
        self.assertEqual(fresh2.gold, 1800)
        self.assertEqual(fresh2.experience, 3600)
        self.assertEqual(fresh2.get_storage_ring_items(), {"强化石": 1})

    async def test_tea_party_daily_limits_full_and_expiry(self):
        host = await self._mk_player("t7", gold=100000)
        guest = await self._mk_player("t8", gold=0)
        today = time.strftime("%Y%m%d")

        # 赴会每日 3 次：前三次加入后由举办者取消，第 4 次被拒
        for i in range(3):
            ok, msg = await self.tea.host("g3", await self._fresh("t7"), "清心茶")
            self.assertTrue(ok, msg)
            ok, msg = await self.tea.join("g3", await self._fresh("t8"))
            self.assertTrue(ok, msg)
            ok, msg = await self.tea.leave("g3", await self._fresh("t7"))
            self.assertTrue(ok, msg)
        self.assertEqual(await self.db.ext.get_system_config(f"tea_party_join_t8_{today}"), "3")
        ok, msg = await self.tea.host("g3", await self._fresh("t7"), "清心茶")
        self.assertTrue(ok, msg)
        ok, msg = await self.tea.join("g3", await self._fresh("t8"))
        self.assertFalse(ok)
        self.assertIn("赴会次数已用完", msg)

        # 满员 8 人
        for i in range(7):
            uid = f"tg{i}"
            await self._mk_player(uid, gold=0)
            ok, msg = await self.tea.join("g3", await self._fresh(uid))
            self.assertTrue(ok, msg)
        ok, msg = await self.tea.join("g3", await self._mk_player("tg_extra", gold=0))
        self.assertFalse(ok)
        self.assertIn("已满员", msg)
        await self.tea.leave("g3", await self._fresh("t7"))

        # 未知茶品
        ok, msg = await self.tea.host("g3", await self._fresh("t7"), "神仙茶")
        self.assertFalse(ok)
        self.assertIn("未知茶品", msg)

        # 过期茶会自动清理，不阻塞后续举办
        expired = {
            "group_id": "g4", "host": "t7", "host_name": "t7", "tea": "清心茶",
            "members": {"t7": {"name": "t7"}},
            "created": int(time.time()) - 1000,
            "expires": int(time.time()) - 10,
        }
        await self.db.ext.set_system_config("tea_party_g4", json.dumps(expired, ensure_ascii=False))
        panel = await self.tea.get_panel("g4", await self._fresh("t7"))
        self.assertNotIn("招募中", panel)
        self.assertIsNone(await self.db.ext.get_system_config("tea_party_g4"))
        ok, msg = await self.tea.join("g4", await self._fresh("t7"))
        self.assertFalse(ok)
        self.assertIn("没有进行中", msg)

        # 举办次数日键已用尽（直接写入）→ 拒绝
        await self.db.ext.set_system_config(f"tea_party_host_t7_{today}", "1")
        ok, msg = await self.tea.host("g4", await self._fresh("t7"), "清心茶")
        self.assertFalse(ok)
        self.assertIn("今日已举办过", msg)

    async def test_tea_party_concurrent_host_join_start(self):
        host = await self._mk_player("tc1", gold=100000)
        guest = await self._mk_player("tc2", gold=0)
        guest2 = await self._mk_player("tc3", gold=0)

        # 并发举办：仅 1 个成功
        r_host = await asyncio.gather(
            self.tea.host("gc", await self._fresh("tc1"), "清心茶"),
            self.tea.host("gc", await self._fresh("tc1"), "灵芽茶"),
        )
        self.assertEqual(sum(1 for ok, _ in r_host if ok), 1, r_host)
        state = json.loads(await self.db.ext.get_system_config("tea_party_gc"))
        self.assertEqual(len(state["members"]), 1)

        # 并发加入同一玩家：仅 1 次成功，日键只 +1
        r_join = await asyncio.gather(
            self.tea.join("gc", await self._fresh("tc2")),
            self.tea.join("gc", await self._fresh("tc2")),
        )
        self.assertEqual(sum(1 for ok, _ in r_join if ok), 1, r_join)
        today = time.strftime("%Y%m%d")
        self.assertEqual(await self.db.ext.get_system_config(f"tea_party_join_tc2_{today}"), "1")

        ok, msg = await self.tea.join("gc", await self._fresh("tc3"))
        self.assertTrue(ok, msg)

        # 并发开席：仅 1 次成功，只扣一次茶资、只发一次奖励
        r_start = await asyncio.gather(
            self.tea.start("gc", await self._fresh("tc1")),
            self.tea.start("gc", await self._fresh("tc1")),
        )
        self.assertEqual(sum(1 for ok, _ in r_start if ok), 1, r_start)
        fresh_host = await self._fresh("tc1")
        fresh_guest = await self._fresh("tc2")
        # 3 人清心茶 ×1.0：灵石 1100、修为 2200
        self.assertEqual(fresh_host.gold, 100000 - 2000 + 1100)
        self.assertEqual(fresh_host.experience, 2200)
        self.assertEqual(fresh_guest.gold, 1100)
        self.assertEqual(fresh_guest.experience, 2200)
        self.assertEqual(fresh_guest.get_storage_ring_items(), {"强化石": 1})
        self.assertEqual(await self.db.ext.get_system_config(f"tea_party_host_tc1_{today}"), "1")
        self.assertIsNone(await self.db.ext.get_system_config("tea_party_gc"))

    async def test_tea_party_handler_parsing_and_cleanup(self):
        await self._mk_player("th1", gold=10000)
        await self._mk_player("th2", gold=0)
        h = TeaPartyHandlers(self.db, self.tea)

        ev = FakeEvent("th1", "灵茶会", group_id="gh")
        async for _ in h.handle_tea(ev, ""):
            pass
        self.assertIn("灵茶会", ev.replies[-1])

        ev2 = FakeEvent("th1", "灵茶会 举办 清心茶", group_id="gh")
        async for _ in h.handle_tea(ev2, "举办 清心茶"):
            pass
        self.assertIn("举办了", ev2.replies[-1])

        ev3 = FakeEvent("th2", "灵茶会 加入", group_id="gh")
        async for _ in h.handle_tea(ev3, "加入"):
            pass
        self.assertIn("已加入", ev3.replies[-1])

        ev4 = FakeEvent("th1", "灵茶会 开始", group_id="gh")
        async for _ in h.handle_tea(ev4, "开始"):
            pass
        self.assertIn("开席", ev4.replies[-1])

        ev5 = FakeEvent("th1", "灵茶会 乱写", group_id="gh")
        async for _ in h.handle_tea(ev5, "乱写"):
            pass
        self.assertIn("用法", ev5.replies[-1])

        ev6 = FakeEvent("th1", "灵茶会 离开", group_id="gh")
        async for _ in h.handle_tea(ev6, "离开"):
            pass
        self.assertIn("没有进行中", ev6.replies[-1])

        # 日键清理白名单：旧日键被清理，状态键与结义副本键保留
        await self.db.ext.set_system_config("brotherhood_raid_daily_old_20200101", "1")
        await self.db.ext.set_system_config("tea_party_host_old_20200101", "1")
        await self.db.ext.set_system_config("tea_party_join_old_20200101", "1")
        await self.db.ext.set_system_config("tea_party_12345", "{}")
        await self.db.ext.set_system_config("brotherhood_raid_keep", "{}")
        await self.db.ext.purge_dated_config_keys(days=8)
        self.assertIsNone(await self.db.ext.get_system_config("brotherhood_raid_daily_old_20200101"))
        self.assertIsNone(await self.db.ext.get_system_config("tea_party_host_old_20200101"))
        self.assertIsNone(await self.db.ext.get_system_config("tea_party_join_old_20200101"))
        self.assertIsNotNone(await self.db.ext.get_system_config("tea_party_12345"))
        self.assertIsNotNone(await self.db.ext.get_system_config("brotherhood_raid_keep"))


if __name__ == "__main__":
    unittest.main()
