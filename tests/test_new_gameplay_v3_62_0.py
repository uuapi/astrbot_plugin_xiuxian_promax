# tests/test_new_gameplay_v3_62_0.py
"""v3.62.0 新玩法回归测试：宗门联盟"""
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
SectAllianceManager = _imp("managers.sect_alliance_manager").SectAllianceManager
SectAllianceHandlers = _imp("handlers.sect_alliance_handlers").SectAllianceHandlers


class FakeEvent:
    def __init__(self, uid, text=""):
        self._uid = str(uid)
        self.message_str = text
        self.replies = []
        self.message_obj = SimpleNamespace(message_str=text, message=[])

    def get_sender_id(self):
        return self._uid

    def get_self_id(self):
        return "bot"

    def get_message_str(self):
        return self.message_str

    def plain_result(self, msg):
        self.replies.append(str(msg))
        return str(msg)


class NewGameplayV3620Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3620.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        await self.db.ensure_performance_indexes()
        self.cm = ConfigManager(ROOT)
        self.alliance = SectAllianceManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, items=None, sect_id=0, sect_position=4):
        p = Player(
            user_id=uid, user_name=uid, level_index=0, gold=gold,
            experience=exp, hp=1000, sect_id=sect_id, sect_position=sect_position,
        )
        p.atk = 100
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_sect(self, name, owner, funds=5000):
        cur = await self.db.conn.execute(
            "INSERT INTO sects (sect_name, sect_owner, sect_scale, sect_used_stone, "
            "sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level, buildings) "
            "VALUES (?, ?, 100, ?, 0, 100, '0', '0', 0, '{}')",
            (name, owner, funds),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    async def _mk_leader(self, uid, sect_name, funds=5000, gold=0):
        sid = await self._mk_sect(sect_name, uid, funds)
        p = await self._mk_player(uid, gold=gold, sect_id=sid, sect_position=0)
        return sid, p

    async def _mk_member(self, uid, sect_id, position=4, gold=0):
        return await self._mk_player(uid, gold=gold, sect_id=sect_id, sect_position=position)

    async def _sect_funds(self, sid):
        sect = await self.db.ext.get_sect_by_id(sid)
        return int(sect.sect_used_stone or 0)

    async def _state(self, aid):
        raw = await self.db.ext.get_system_config(f"sect_alliance_{aid}")
        return json.loads(raw) if raw else None

    async def _aid_of(self, sid):
        return await self.db.ext.get_system_config(f"sect_alliance_of_{sid}")

    async def _set_exp(self, aid, exp):
        data = await self._state(aid)
        data["exp"] = exp
        await self.db.ext.set_system_config(
            f"sect_alliance_{aid}", json.dumps(data, ensure_ascii=False)
        )

    async def _make_alliance(self, leader_uid="a1", sect_name="青云宗", alliance_name="仙道同盟", funds=5000):
        sid, leader = await self._mk_leader(leader_uid, sect_name, funds=funds)
        ok, msg = await self.alliance.create_alliance(leader, alliance_name)
        self.assertTrue(ok, msg)
        aid = await self._aid_of(sid)
        return aid, sid, leader

    async def _join_sect_to_alliance(self, aid, leader, uid, sect_name, funds=5000):
        sid, new_leader = await self._mk_leader(uid, sect_name, funds=funds)
        ok, msg = await self.alliance.apply(new_leader, (await self._state(aid))["name"])
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.approve(leader, sect_name)
        self.assertTrue(ok, msg)
        return sid, new_leader

    # ===== 1. 基础校验与创建 =====

    async def test_alliance_requires_sect_and_leader_and_create_cost(self):
        lone = await self._mk_player("lone", gold=10000)
        self.assertIn("尚未加入宗门", await self.alliance.get_panel(lone))
        ok, msg = await self.alliance.create_alliance(lone, "仙道同盟")
        self.assertFalse(ok)
        self.assertIn("尚未加入宗门", msg)
        ok, msg = await self.alliance.apply(lone, "仙道同盟")
        self.assertFalse(ok)
        self.assertIn("尚未加入宗门", msg)
        ok, msg = await self.alliance.donate(lone, 100)
        self.assertFalse(ok)
        self.assertIn("尚未加入宗门", msg)
        ok, msg = await self.alliance.claim_daily(lone)
        self.assertFalse(ok)
        self.assertIn("尚未加入宗门", msg)

        sid, leader = await self._mk_leader("a1", "青云宗", funds=3000)
        member = await self._mk_member("a1m", sid, position=4)
        ok, msg = await self.alliance.create_alliance(member, "仙道同盟")
        self.assertFalse(ok)
        self.assertIn("只有宗主", msg)
        ok, msg = await self.alliance.apply(member, "仙道同盟")
        self.assertFalse(ok)
        self.assertIn("只有宗主", msg)

        # 名称校验
        for bad in ("", "仙", "仙道 同盟", "管理员联盟"):
            ok, msg = await self.alliance.create_alliance(leader, bad)
            self.assertFalse(ok, bad)
        # 宗门资金不足，不扣款不落键
        ok, msg = await self.alliance.create_alliance(leader, "仙道同盟")
        self.assertFalse(ok)
        self.assertIn("本宗当前仅 3,000 灵石", msg)
        self.assertEqual(await self._sect_funds(sid), 3000)
        self.assertIsNone(await self._aid_of(sid))
        self.assertIsNone(await self.db.ext.get_system_config("sect_alliance_name_仙道同盟"))

        await self.db.conn.execute("UPDATE sects SET sect_used_stone = 6000 WHERE sect_id = ?", (sid,))
        await self.db.conn.commit()
        ok, msg = await self.alliance.create_alliance(await self._fresh("a1"), "仙道同盟")
        self.assertTrue(ok, msg)
        self.assertIn("创立成功", msg)
        self.assertIn("5,000", msg)
        self.assertEqual(await self._sect_funds(sid), 1000)
        aid = await self._aid_of(sid)
        self.assertTrue(aid and aid.isdigit())
        data = await self._state(aid)
        self.assertEqual(data["name"], "仙道同盟")
        self.assertEqual(data["leader_sect"], sid)
        self.assertEqual(data["leader_uid"], "a1")
        self.assertEqual(list(data["sects"].keys()), [str(sid)])
        self.assertEqual(await self.db.ext.get_system_config("sect_alliance_name_仙道同盟"), aid)
        self.assertEqual(await self.db.ext.get_system_config(f"sect_alliance_of_{sid}"), aid)

        panel = await self.alliance.get_panel(await self._fresh("a1"))
        self.assertIn("仙道同盟", panel)
        self.assertIn("Lv.1/10", panel)
        self.assertIn("1/4", panel)
        self.assertIn("青云宗", panel)
        self.assertIn("1,200 灵石 + 2,300 修为 + 强化石x1", panel)
        self.assertIn("可领取", panel)
        lst = await self.alliance.get_list_text()
        self.assertIn("仙道同盟", lst)
        self.assertIn("青云宗", lst)

        # 同名联盟不可重复创建（另一宗主）
        sid2, leader2 = await self._mk_leader("a2", "天剑门", funds=8000)
        ok, msg = await self.alliance.create_alliance(leader2, "仙道同盟")
        self.assertFalse(ok)
        self.assertIn("已被占用", msg)
        self.assertEqual(await self._sect_funds(sid2), 8000)
        self.assertIsNone(await self._aid_of(sid2))

    # ===== 2. 申请 / 审批 / 满员 / 失效申请 =====

    async def test_alliance_apply_approve_reject_full_and_stale(self):
        aid, sid_a, leader_a = await self._make_alliance(funds=10000)
        sid_b, leader_b = await self._mk_leader("b1", "天剑门")
        sid_c, leader_c = await self._mk_leader("c1", "丹霞谷")
        sid_d, leader_d = await self._mk_leader("d1", "百兽庄")
        member_a = await self._mk_member("a1m", sid_a, position=4)

        ok, msg = await self.alliance.apply(leader_b, "不存在的联盟")
        self.assertFalse(ok)
        self.assertIn("未找到", msg)
        ok, msg = await self.alliance.apply(leader_b, "仙道同盟")
        self.assertTrue(ok, msg)
        self.assertIn("提交入盟申请", msg)
        ok, msg = await self.alliance.apply(leader_b, "仙道同盟")
        self.assertFalse(ok)
        self.assertIn("已向该联盟提交申请", msg)
        ok, msg = await self.alliance.apply(leader_c, "仙道同盟")
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.apply(leader_d, "仙道同盟")
        self.assertTrue(ok, msg)

        # 非盟主宗主/普通成员不能审批
        ok, msg = await self.alliance.approve(member_a, "天剑门")
        self.assertFalse(ok)
        self.assertIn("只有宗主", msg)
        ok, msg = await self.alliance.approve(leader_b, "丹霞谷")
        self.assertFalse(ok)
        self.assertIn("尚未加入宗门联盟", msg)

        panel_a = await self.alliance.get_panel(await self._fresh("a1"))
        self.assertIn("待审批申请（3）", panel_a)
        self.assertIn("天剑门", panel_a)
        panel_b = await self.alliance.get_panel(leader_b)
        self.assertNotIn("待审批申请（3）", panel_b)
        self.assertIn("仙道同盟", panel_b)

        # 拒绝
        ok, msg = await self.alliance.reject(leader_a, "丹霞谷")
        self.assertTrue(ok, msg)
        self.assertIn("已拒绝", msg)
        self.assertIsNone(await self._aid_of(sid_c))
        ok, msg = await self.alliance.reject(leader_a, "丹霞谷")
        self.assertFalse(ok)
        self.assertIn("未找到", msg)

        # 批准天剑门
        ok, msg = await self.alliance.approve(leader_a, "天剑门")
        self.assertTrue(ok, msg)
        self.assertIn("已加入宗门联盟", msg)
        self.assertEqual(await self._aid_of(sid_b), aid)
        data = await self._state(aid)
        self.assertIn(str(sid_b), data["sects"])
        self.assertNotIn(str(sid_b), data["applications"])
        panel_b = await self.alliance.get_panel(await self._fresh("b1"))
        self.assertIn("仙道同盟", panel_b)
        self.assertIn("2/4", panel_b)
        ok, msg = await self.alliance.approve(leader_a, "天剑门")
        self.assertFalse(ok)
        self.assertIn("未找到", msg)
        # 成员宗门宗主不能审批
        ok, msg = await self.alliance.approve(await self._fresh("b1"), "百兽庄")
        self.assertFalse(ok)
        self.assertIn("只有联盟盟主宗门", msg)
        ok, msg = await self.alliance.reject(await self._fresh("b1"), "百兽庄")
        self.assertFalse(ok)
        self.assertIn("只有联盟盟主宗门", msg)

        # 百兽庄申请后宗主变更 → 审批失效并清理申请
        await self.db.conn.execute("UPDATE sects SET sect_owner = 'newd' WHERE sect_id = ?", (sid_d,))
        await self.db.conn.commit()
        ok, msg = await self.alliance.approve(leader_a, "百兽庄")
        self.assertFalse(ok)
        self.assertIn("宗主已变更", msg)
        data = await self._state(aid)
        self.assertNotIn(str(sid_d), data["applications"])

        # 百兽庄重新申请后自己另建联盟 → 审批失效
        await self.db.conn.execute("UPDATE sects SET sect_owner = 'd1' WHERE sect_id = ?", (sid_d,))
        await self.db.conn.commit()
        ok, msg = await self.alliance.apply(await self._fresh("d1"), "仙道同盟")
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.create_alliance(await self._fresh("d1"), "百兽联盟")
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.approve(leader_a, "百兽庄")
        self.assertFalse(ok)
        self.assertIn("已加入其他联盟", msg)
        data = await self._state(aid)
        self.assertNotIn(str(sid_d), data["applications"])

        # 填满 4 个成员宗门：A + B + 丹霞谷 + 灵药谷
        ok, msg = await self.alliance.apply(leader_c, "仙道同盟")
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.approve(leader_a, "丹霞谷")
        self.assertTrue(ok, msg)
        sid_e, leader_e = await self._mk_leader("e1", "灵药谷")
        ok, msg = await self.alliance.apply(leader_e, "仙道同盟")
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.approve(leader_a, "灵药谷")
        self.assertTrue(ok, msg)
        data = await self._state(aid)
        self.assertEqual(len(data["sects"]), 4)
        sid_f, leader_f = await self._mk_leader("f1", "落霞阁")
        ok, msg = await self.alliance.apply(leader_f, "仙道同盟")
        self.assertFalse(ok)
        self.assertIn("已满员", msg)
        self.assertIsNone(await self._aid_of(sid_f))

    # ===== 3. 捐献 / 等级 / 每日福利 =====

    async def test_alliance_donate_level_and_daily_claim_rewards(self):
        aid, sid_a, leader_a = await self._make_alliance(funds=5000)
        sid_b, leader_b = await self._join_sect_to_alliance(aid, leader_a, "b1", "天剑门")
        member_b = await self._mk_member("b1m", sid_b, position=4, gold=20000)

        ok, msg = await self.alliance.donate(member_b, 99)
        self.assertFalse(ok)
        self.assertIn("至少", msg)
        ok, msg = await self.alliance.donate(member_b, 100)
        self.assertTrue(ok, msg)
        self.assertIn("联盟经验 +10", msg)
        fresh_m = await self._fresh("b1m")
        self.assertEqual(fresh_m.gold, 19900)
        self.assertEqual(member_b.gold, 19900)
        data = await self._state(aid)
        self.assertEqual(data["funds"], 100)
        self.assertEqual(data["exp"], 10)

        ok, msg = await self.alliance.donate(await self._fresh("b1m"), 10000)
        self.assertTrue(ok, msg)
        self.assertIn("Lv.2", msg)
        self.assertEqual((await self._fresh("b1m")).gold, 9900)
        data = await self._state(aid)
        self.assertEqual(data["funds"], 10100)
        self.assertEqual(data["exp"], 1010)
        self.assertEqual(SectAllianceManager.level_of(1010), 2)

        # 灵石不足不扣款不加经验
        ok, msg = await self.alliance.donate(await self._fresh("b1m"), 999999)
        self.assertFalse(ok)
        self.assertIn("灵石不足", msg)
        data = await self._state(aid)
        self.assertEqual(data["funds"], 10100)
        self.assertEqual(data["exp"], 1010)

        # Lv.2 每日福利：灵石 1600、修为 3100、强化石x1
        p_before = await self._fresh("b1m")
        ok, msg = await self.alliance.claim_daily(p_before)
        self.assertTrue(ok, msg)
        self.assertIn("Lv.2", msg)
        self.assertIn("1,600", msg)
        self.assertIn("3,100", msg)
        fresh_m = await self._fresh("b1m")
        self.assertEqual(fresh_m.gold, 9900 + 1600)
        self.assertEqual(fresh_m.experience, 3100)
        self.assertEqual(fresh_m.get_storage_ring_items(), {"强化石": 1})
        # claim 同步玩家对象快照
        self.assertEqual(p_before.gold, 11500)
        self.assertEqual(p_before.experience, 3100)
        self.assertEqual(p_before.get_storage_ring_items(), {"强化石": 1})
        today = time.strftime("%Y%m%d")
        self.assertEqual(
            await self.db.ext.get_system_config(f"sect_alliance_daily_b1m_{today}"), "1"
        )
        # 重复领取拒绝且不重复发奖
        ok, msg = await self.alliance.claim_daily(await self._fresh("b1m"))
        self.assertFalse(ok)
        self.assertIn("已领取", msg)
        fresh_m = await self._fresh("b1m")
        self.assertEqual(fresh_m.gold, 11500)
        self.assertEqual(fresh_m.experience, 3100)

        # 同宗/同联盟其他成员可独立领取
        ok, msg = await self.alliance.claim_daily(await self._fresh("b1"))
        self.assertTrue(ok, msg)
        fresh_b = await self._fresh("b1")
        self.assertEqual(fresh_b.gold, 1600)
        self.assertEqual(fresh_b.experience, 3100)
        self.assertEqual(fresh_b.get_storage_ring_items(), {"强化石": 1})

        # Lv.5 起额外洗练石：exp=4000 → Lv.5；福利 2,800 灵石 + 5,500 修为 + 强化石 + 洗练石
        await self._set_exp(aid, 4000)
        member_a = await self._mk_member("a1m", sid_a, position=4, gold=0)
        ok, msg = await self.alliance.claim_daily(member_a)
        self.assertTrue(ok, msg)
        self.assertIn("Lv.5", msg)
        fresh_a = await self._fresh("a1m")
        self.assertEqual(fresh_a.gold, 2800)
        self.assertEqual(fresh_a.experience, 5500)
        self.assertEqual(fresh_a.get_storage_ring_items(), {"强化石": 1, "洗练石": 1})
        self.assertIn("强化石", self.cm.items_data)
        self.assertIn("洗练石", self.cm.items_data)

        # 等级上限与奖励纯函数
        self.assertEqual(SectAllianceManager.level_of(999999), 10)
        self.assertIsNone(SectAllianceManager.next_threshold(9000))
        self.assertEqual(SectAllianceManager.next_threshold(1010), 2000)
        g10, e10, items10 = SectAllianceManager.claim_reward(10)
        self.assertEqual((g10, e10), (4800, 9500))
        self.assertEqual(items10, {"强化石": 1, "洗练石": 1})

    # ===== 4. 退出传位 / 解散 =====

    async def test_alliance_leader_leave_transfer_and_pending_apps(self):
        aid, sid_a, leader_a = await self._make_alliance(funds=5000)
        sid_b, leader_b = await self._join_sect_to_alliance(aid, leader_a, "b1", "天剑门")
        sid_c, leader_c = await self._join_sect_to_alliance(aid, leader_a, "c1", "丹霞谷")
        # 固定加入时间：B 早于 C
        data = await self._state(aid)
        data["sects"][str(sid_b)]["joined"] = 100
        data["sects"][str(sid_c)]["joined"] = 200
        await self.db.ext.set_system_config(
            f"sect_alliance_{aid}", json.dumps(data, ensure_ascii=False)
        )
        # 外部宗门提交申请，盟主退出后申请应保留给新盟主
        sid_d, leader_d = await self._mk_leader("d1", "百兽庄")
        ok, msg = await self.alliance.apply(leader_d, "仙道同盟")
        self.assertTrue(ok, msg)

        # 普通成员不能退出联盟（仅宗主）
        member_b = await self._mk_member("b1m", sid_b, position=4)
        ok, msg = await self.alliance.leave_alliance(member_b)
        self.assertFalse(ok)
        self.assertIn("只有宗主", msg)

        # 盟主退出：B 最早加入 → 接任盟主；C 保留；外部申请保留
        ok, msg = await self.alliance.leave_alliance(await self._fresh("a1"))
        self.assertTrue(ok, msg)
        self.assertIn("天剑门", msg)
        self.assertIn("接任", msg)
        self.assertIsNone(await self._aid_of(sid_a))
        data = await self._state(aid)
        self.assertEqual(data["leader_sect"], sid_b)
        self.assertEqual(data["leader_uid"], "b1")
        self.assertNotIn(str(sid_a), data["sects"])
        self.assertEqual(set(data["sects"].keys()), {str(sid_b), str(sid_c)})
        self.assertIn(str(sid_d), data["applications"])
        # 新盟主可审批保留的申请
        ok, msg = await self.alliance.approve(await self._fresh("b1"), "百兽庄")
        self.assertTrue(ok, msg)
        self.assertEqual(await self._aid_of(sid_d), aid)

        # 普通成员宗门退出（丹霞谷）
        ok, msg = await self.alliance.leave_alliance(await self._fresh("c1"))
        self.assertTrue(ok, msg)
        self.assertIn("已退出", msg)
        self.assertIsNone(await self._aid_of(sid_c))
        data = await self._state(aid)
        self.assertNotIn(str(sid_c), data["sects"])
        self.assertEqual(data["leader_sect"], sid_b)

        # 盟主退出后仍有百兽庄 → 传位百兽庄
        ok, msg = await self.alliance.leave_alliance(await self._fresh("b1"))
        self.assertTrue(ok, msg)
        self.assertIn("百兽庄", msg)
        data = await self._state(aid)
        self.assertEqual(data["leader_sect"], sid_d)
        self.assertEqual(data["leader_uid"], "d1")

        # 最后一人退出 → 联盟自动解散
        ok, msg = await self.alliance.leave_alliance(await self._fresh("d1"))
        self.assertTrue(ok, msg)
        self.assertIn("自动解散", msg)
        self.assertIsNone(await self._state(aid))
        self.assertIsNone(await self.db.ext.get_system_config("sect_alliance_name_仙道同盟"))
        self.assertIsNone(await self._aid_of(sid_d))

    async def test_alliance_disband_confirm_and_reuse_name(self):
        aid, sid_a, leader_a = await self._make_alliance(funds=5000)
        sid_b, leader_b = await self._join_sect_to_alliance(aid, leader_a, "b1", "天剑门")
        member_a = await self._mk_member("a1m", sid_a, position=4)

        ok, msg = await self.alliance.disband_alliance(member_a, True)
        self.assertFalse(ok)
        self.assertIn("只有宗主", msg)
        ok, msg = await self.alliance.disband_alliance(await self._fresh("b1"), True)
        self.assertFalse(ok)
        self.assertIn("只有联盟盟主宗门", msg)
        ok, msg = await self.alliance.disband_alliance(await self._fresh("a1"), False)
        self.assertFalse(ok)
        self.assertIn("确认", msg)
        self.assertIsNotNone(await self._state(aid))
        self.assertEqual(await self._aid_of(sid_b), aid)

        ok, msg = await self.alliance.disband_alliance(await self._fresh("a1"), True)
        self.assertTrue(ok, msg)
        self.assertIn("已解散", msg)
        self.assertIsNone(await self._state(aid))
        self.assertIsNone(await self.db.ext.get_system_config("sect_alliance_name_仙道同盟"))
        self.assertIsNone(await self._aid_of(sid_a))
        self.assertIsNone(await self._aid_of(sid_b))
        # 解散后名称释放，可重新创建
        await self.db.conn.execute("UPDATE sects SET sect_used_stone = 5000 WHERE sect_id = ?", (sid_a,))
        await self.db.conn.commit()
        ok, msg = await self.alliance.create_alliance(await self._fresh("a1"), "仙道同盟")
        self.assertTrue(ok, msg)

    # ===== 5. 并发 =====

    async def test_alliance_concurrent_create_donate_apply_claim(self):
        sid_a, leader_a = await self._mk_leader("ca1", "青云宗", funds=10000, gold=5000)
        sid_b, leader_b = await self._mk_leader("cb1", "天剑门", funds=10000)
        results = await asyncio.gather(
            self.alliance.create_alliance(leader_a, "仙道同盟"),
            self.alliance.create_alliance(leader_b, "仙道同盟"),
        )
        self.assertEqual(sum(1 for ok, _ in results if ok), 1, results)
        aid_a = await self._aid_of(sid_a)
        aid_b = await self._aid_of(sid_b)
        self.assertEqual((aid_a is not None) + (aid_b is not None), 1)
        winner_sid = sid_a if aid_a else sid_b
        loser_sid = sid_b if aid_a else sid_a
        self.assertEqual(await self._sect_funds(winner_sid), 5000)
        self.assertEqual(await self._sect_funds(loser_sid), 10000)
        aid = aid_a or aid_b

        # 并发重复申请：仅 1 条申请
        if winner_sid == sid_a:
            applicant_uid, applicant_sect_name = "cb1", "天剑门"
            leader_uid = "ca1"
        else:
            applicant_uid, applicant_sect_name = "ca1", "青云宗"
            leader_uid = "cb1"
        r_apply = await asyncio.gather(
            self.alliance.apply(await self._fresh(applicant_uid), "仙道同盟"),
            self.alliance.apply(await self._fresh(applicant_uid), "仙道同盟"),
        )
        self.assertEqual(sum(1 for ok, _ in r_apply if ok), 1, r_apply)
        data = await self._state(aid)
        self.assertEqual(len(data["applications"]), 1)

        # 并发审批同一申请：仅 1 次成功
        r_approve = await asyncio.gather(
            self.alliance.approve(await self._fresh(leader_uid), applicant_sect_name),
            self.alliance.approve(await self._fresh(leader_uid), applicant_sect_name),
        )
        self.assertEqual(sum(1 for ok, _ in r_approve if ok), 1, r_approve)
        data = await self._state(aid)
        self.assertEqual(len(data["sects"]), 2)
        self.assertEqual(len(data["applications"]), 0)

        # 并发捐献：双方都成功且累加正确（同一玩家两次 1000）
        await self._mk_member("ca1m", winner_sid, position=4, gold=5000)
        member = await self._fresh("ca1m")
        r_donate = await asyncio.gather(
            self.alliance.donate(await self._fresh("ca1m"), 1000),
            self.alliance.donate(await self._fresh("ca1m"), 1000),
        )
        self.assertEqual(sum(1 for ok, _ in r_donate if ok), 2, r_donate)
        self.assertEqual((await self._fresh("ca1m")).gold, 3000)
        data = await self._state(aid)
        self.assertEqual(data["funds"], 2000)
        self.assertEqual(data["exp"], 200)

        # 并发领取同一玩家：仅 1 次成功
        r_claim = await asyncio.gather(
            self.alliance.claim_daily(await self._fresh("ca1m")),
            self.alliance.claim_daily(await self._fresh("ca1m")),
        )
        self.assertEqual(sum(1 for ok, _ in r_claim if ok), 1, r_claim)
        fresh_m = await self._fresh("ca1m")
        # 联盟经验 200 → Lv.1：灵石 1200、修为 2300
        self.assertEqual(fresh_m.gold, 3000 + 1200)
        self.assertEqual(fresh_m.experience, 2300)
        self.assertEqual(fresh_m.get_storage_ring_items(), {"强化石": 1})

    async def test_alliance_edge_cases_and_stale_sect_cleanup(self):
        # 无联盟时列表提示
        self.assertIn("尚无宗门联盟", await self.alliance.get_list_text())

        # 宗主无宗门资金列表预览（尚未创建联盟）
        sid_a, leader_a = await self._mk_leader("ea1", "青云宗", funds=10000)
        sid_b, leader_b = await self._mk_leader("eb1", "天剑门", funds=10000)
        member_b = await self._mk_member("eb1m", sid_b, position=4, gold=5000)
        panel_a = await self.alliance.get_panel(leader_a)
        self.assertIn("尚未加入联盟", panel_a)
        self.assertIn("目前尚无宗门联盟", panel_a)

        ok, msg = await self.alliance.create_alliance(leader_a, "仙道同盟")
        self.assertTrue(ok, msg)
        aid = await self._aid_of(sid_a)
        # 已有联盟后，未入盟宗主面板可看到现有联盟预览
        panel_b = await self.alliance.get_panel(leader_b)
        self.assertIn("仙道同盟", panel_b)
        self.assertIn("青云宗", panel_b)
        self.assertIn("成员 1/4", panel_b)

        # 未入盟宗门成员不能捐献/领取
        ok, msg = await self.alliance.donate(member_b, 1000)
        self.assertFalse(ok)
        self.assertIn("本宗尚未加入宗门联盟", msg)
        ok, msg = await self.alliance.claim_daily(member_b)
        self.assertFalse(ok)
        self.assertIn("本宗尚未加入宗门联盟", msg)
        self.assertEqual((await self._fresh("eb1m")).gold, 5000)

        # 已入盟宗门不能再创建/申请其他联盟
        ok, msg = await self.alliance.create_alliance(await self._fresh("ea1"), "第二联盟")
        self.assertFalse(ok)
        self.assertIn("本宗已加入宗门联盟", msg)
        sid_c, leader_c = await self._mk_leader("ec1", "丹霞谷", funds=10000)
        ok, msg = await self.alliance.create_alliance(leader_c, "丹霞联盟")
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.apply(await self._fresh("ea1"), "丹霞联盟")
        self.assertFalse(ok)
        self.assertIn("本宗已加入宗门联盟", msg)

        # 申请后联盟满员 → 审批被拒且不落成员关系
        ok, msg = await self.alliance.apply(leader_b, "仙道同盟")
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.approve(await self._fresh("ea1"), "天剑门")
        self.assertTrue(ok, msg)
        sid_d, leader_d = await self._mk_leader("ed1", "百兽庄")
        sid_e, leader_e = await self._mk_leader("ee1", "灵药谷")
        # 丹霞谷已在丹霞联盟中，先让其退出再加入仙道同盟（此时 3/4）
        ok, msg = await self.alliance.leave_alliance(await self._fresh("ec1"))
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.apply(await self._fresh("ec1"), "仙道同盟")
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.approve(await self._fresh("ea1"), "丹霞谷")
        self.assertTrue(ok, msg)
        # 灵药谷在 3/4 时提交申请
        ok, msg = await self.alliance.apply(leader_e, "仙道同盟")
        self.assertTrue(ok, msg)
        # 百兽庄加入后满员 4/4，再审批灵药谷应被拒且不落成员关系
        ok, msg = await self.alliance.apply(leader_d, "仙道同盟")
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.approve(await self._fresh("ea1"), "百兽庄")
        self.assertTrue(ok, msg)
        data_before = await self._state(aid)
        self.assertEqual(len(data_before["sects"]), 4, data_before)
        ok, msg = await self.alliance.approve(await self._fresh("ea1"), "灵药谷")
        self.assertFalse(ok)
        self.assertIn("已满员", msg)
        data = await self._state(aid)
        self.assertEqual(len(data["sects"]), 4)
        self.assertIsNone(await self._aid_of(sid_e))
        self.assertIn(str(sid_e), data["applications"])

        # 盟主宗门退出时，其余成员宗门均已不存在 → 自动解散并清理索引
        await self.db.conn.execute("DELETE FROM sects WHERE sect_id IN (?, ?, ?)", (sid_b, sid_c, sid_d))
        await self.db.conn.commit()
        ok, msg = await self.alliance.leave_alliance(await self._fresh("ea1"))
        self.assertTrue(ok, msg)
        self.assertIn("自动解散", msg)
        self.assertIsNone(await self._state(aid))
        self.assertIsNone(await self.db.ext.get_system_config("sect_alliance_name_仙道同盟"))
        self.assertIsNone(await self._aid_of(sid_a))
        self.assertIsNone(await self._aid_of(sid_b))

    # ===== 6. 指令解析与清理白名单 =====

    async def test_alliance_handler_parsing_and_cleanup(self):
        sid_a, leader_a = await self._mk_leader("ha1", "青云宗", funds=10000, gold=5000)
        sid_b, leader_b = await self._mk_leader("hb1", "天剑门", funds=5000, gold=5000)
        member_a = await self._mk_member("ha1m", sid_a, position=4, gold=5000)
        h = SectAllianceHandlers(self.db, self.alliance)

        ev = FakeEvent("ha1", "宗门联盟")
        async for _ in h.handle_alliance(ev, ""):
            pass
        self.assertIn("尚未加入联盟", ev.replies[-1])
        self.assertIn("目前尚无宗门联盟", ev.replies[-1])

        ev2 = FakeEvent("ha1", "宗门联盟 创建 仙道同盟")
        async for _ in h.handle_alliance(ev2, "创建 仙道同盟"):
            pass
        self.assertIn("创立成功", ev2.replies[-1])

        ev3 = FakeEvent("ha1", "宗门联盟 列表")
        async for _ in h.handle_alliance(ev3, "列表"):
            pass
        self.assertIn("仙道同盟", ev3.replies[-1])

        ev4 = FakeEvent("hb1", "宗门联盟 申请 仙道同盟")
        async for _ in h.handle_alliance(ev4, "申请 仙道同盟"):
            pass
        self.assertIn("提交入盟申请", ev4.replies[-1])

        ev5 = FakeEvent("ha1", "宗门联盟 同意 天剑门")
        async for _ in h.handle_alliance(ev5, "同意 天剑门"):
            pass
        self.assertIn("已加入宗门联盟", ev5.replies[-1])

        ev6 = FakeEvent("ha1m", "宗门联盟 捐献 1000")
        async for _ in h.handle_alliance(ev6, "捐献 1000"):
            pass
        self.assertIn("捐献了 1,000 灵石", ev6.replies[-1])

        ev7 = FakeEvent("ha1m", "宗门联盟 领取")
        async for _ in h.handle_alliance(ev7, "领取"):
            pass
        self.assertIn("福利领取成功", ev7.replies[-1])

        ev8 = FakeEvent("ha1m", "宗门联盟 乱写")
        async for _ in h.handle_alliance(ev8, "乱写"):
            pass
        self.assertIn("用法", ev8.replies[-1])

        ev9 = FakeEvent("ha1", "宗门联盟 创建")
        async for _ in h.handle_alliance(ev9, "创建"):
            pass
        self.assertIn("用法", ev9.replies[-1])

        ev10 = FakeEvent("ha1", "宗门联盟 捐献 abc")
        async for _ in h.handle_alliance(ev10, "捐献 abc"):
            pass
        self.assertIn("用法", ev10.replies[-1])

        ev11 = FakeEvent("ha1", "宗门联盟 解散")
        async for _ in h.handle_alliance(ev11, "解散"):
            pass
        self.assertIn("确认", ev11.replies[-1])

        ev12 = FakeEvent("ha1", "宗门联盟 解散 确认")
        async for _ in h.handle_alliance(ev12, "解散 确认"):
            pass
        self.assertIn("已解散", ev12.replies[-1])

        # 日键清理白名单：旧日键被清理，联盟状态/索引键保留
        await self.db.ext.set_system_config("sect_alliance_daily_old_20200101", "1")
        await self.db.ext.set_system_config("sect_alliance_12345", "{}")
        await self.db.ext.set_system_config("sect_alliance_of_1", "12345")
        await self.db.ext.set_system_config("sect_alliance_name_保留", "12345")
        await self.db.ext.purge_dated_config_keys(days=8)
        self.assertIsNone(await self.db.ext.get_system_config("sect_alliance_daily_old_20200101"))
        self.assertIsNotNone(await self.db.ext.get_system_config("sect_alliance_12345"))
        self.assertIsNotNone(await self.db.ext.get_system_config("sect_alliance_of_1"))
        self.assertIsNotNone(await self.db.ext.get_system_config("sect_alliance_name_保留"))


if __name__ == "__main__":
    unittest.main()
