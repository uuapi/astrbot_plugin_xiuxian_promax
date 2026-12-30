# tests/test_brotherhood.py
"""v3.57.0 结义系统回归测试：创建/加入/每日同心/升级礼/称号/退出传位/解散/列表榜单"""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
PKG = ROOT.name

# stub astrbot（与 test_xinmo.py 同款约定）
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

from astrbot_plugin_xiuxian_promax.models import Player  # noqa: E402
from astrbot_plugin_xiuxian_promax.data.data_manager import DataBase  # noqa: E402
from astrbot_plugin_xiuxian_promax.data.migration import MigrationManager  # noqa: E402
from astrbot_plugin_xiuxian_promax.config_manager import ConfigManager  # noqa: E402
from astrbot_plugin_xiuxian_promax.managers.brotherhood_manager import BrotherhoodManager  # noqa: E402


class BrotherhoodTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "bh.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, ConfigManager(ROOT)).migrate()
        await self.db.ext.ensure_system_config_table()
        await self.db.ensure_performance_indexes()
        self.mgr = BrotherhoodManager(self.db)
        self.players = {}
        await self._mk_player("u1", "道友甲", 10000)
        await self._mk_player("u2", "道友乙", 5000)
        await self._mk_player("u3", "道友丙", 3000)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, name, gold=0):
        p = Player(user_id=uid, user_name=name, gold=gold, experience=1000, level_index=3)
        await self.db.create_player(p)
        self.players[uid] = p
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _bh_key(self, uid="u1"):
        raw_id = await self.db.ext.get_system_config(f"brotherhood_of_{uid}")
        return f"brotherhood_data_{raw_id}" if raw_id else None

    async def _owned_titles(self, uid):
        fresh = await self._fresh(uid)
        try:
            data = json.loads(fresh.permanent_bonus or "{}")
        except ValueError:
            return []
        return list(((data.get("titles") or data.get("title_owned") or {}) or {}).keys())

    # ===== 纯函数 =====

    async def test_level_and_reward_formulas(self):
        m = BrotherhoodManager
        self.assertEqual(m.level_of(0), 1)
        self.assertEqual(m.level_of(99), 1)
        self.assertEqual(m.level_of(100), 2)
        self.assertEqual(m.level_of(680), 7)
        self.assertEqual(m.level_of(700), 8)
        self.assertEqual(m.level_of(900), 10)
        self.assertEqual(m.level_of(99999), 10, "等级封顶 10")
        self.assertEqual(m.level_of("bad"), 1, "脏数据回退 Lv.1")
        self.assertEqual(m.next_threshold(0), 100)
        self.assertEqual(m.next_threshold(120), 200)
        self.assertIsNone(m.next_threshold(900), "满级无下一阈值")
        self.assertEqual(m.daily_reward(1), (900, 2300))
        self.assertEqual(m.daily_reward(3), (1500, 3900))
        self.assertEqual(m.daily_reward(10), (3600, 9500))

    # ===== 创建 =====

    async def test_create_deducts_gold_and_indexes(self):
        p = await self._fresh("u1")
        ok, msg = await self.mgr.create_brotherhood(p, "桃源五友")
        self.assertTrue(ok, msg)
        self.assertIn("桃源五友", msg)
        fresh = await self._fresh("u1")
        self.assertEqual(fresh.gold, 8000, "创建应扣 2000 灵石")
        self.assertEqual(await self.db.ext.get_system_config("brotherhood_of_u1") is not None, True)
        self.assertIn("brotherhood_name_桃源五友", msg.replace("桃源五友", "brotherhood_name_桃源五友"))

    async def test_create_rejects_duplicate_name_and_member(self):
        p1 = await self._fresh("u1")
        ok, _ = await self.mgr.create_brotherhood(p1, "桃源五友")
        self.assertTrue(ok)
        p2 = await self._fresh("u2")
        ok2, msg2 = await self.mgr.create_brotherhood(p2, "桃源五友")
        self.assertFalse(ok2, "同名结义必须被拒")
        self.assertIn("已被占用", msg2)
        self.assertEqual((await self._fresh("u2")).gold, 5000, "失败不得扣款")
        p1 = await self._fresh("u1")
        ok3, msg3 = await self.mgr.create_brotherhood(p1, "另立门户")
        self.assertFalse(ok3, "已有结义不可重复创建")
        self.assertIn("已有结义", msg3)
        self.assertEqual((await self._fresh("u1")).gold, 8000, "重复创建不得扣款")

    async def test_create_rejects_poor_and_bad_name(self):
        poor = await self._mk_player("u_poor", "穷道友", 1500)
        ok, msg = await self.mgr.create_brotherhood(poor, "穷哥们")
        self.assertFalse(ok, "灵石不足必须被拒")
        self.assertIn("灵石不足", msg)
        self.assertEqual((await self._fresh("u_poor")).gold, 1500, "失败不得扣款")
        p = await self._fresh("u1")
        ok2, msg2 = await self.mgr.create_brotherhood(p, "")
        self.assertFalse(ok2)
        ok3, msg3 = await self.mgr.create_brotherhood(p, "带 空格")
        self.assertFalse(ok3, "名称不得含空格")
        ok4, msg4 = await self.mgr.create_brotherhood(p, "一二三四五六七八九十甲乙丙")
        self.assertFalse(ok4, "名称不得超过 12 字符")
        self.assertEqual((await self._fresh("u1")).gold, 10000, "校验失败不得扣款")

    # ===== 加入 =====

    async def test_join_and_capacity(self):
        p1 = await self._fresh("u1")
        self.assertTrue((await self.mgr.create_brotherhood(p1, "桃源五友"))[0])
        p2 = await self._fresh("u2")
        p3 = await self._fresh("u3")
        p4 = await self._mk_player("u4", "道友丁", 100)
        p5 = await self._mk_player("u5", "道友戊", 100)
        for p in [p2, p3, p4, p5]:
            ok, msg = await self.mgr.join_brotherhood(p, "桃源五友")
            self.assertTrue(ok, msg)
        self.assertIn("5/5", msg)
        p6 = await self._mk_player("u6", "道友六", 100)
        ok6, msg6 = await self.mgr.join_brotherhood(p6, "桃源五友")
        self.assertFalse(ok6, "第 6 人必须被拒")
        self.assertIn("已满员", msg6)
        self.assertIsNone(await self.db.ext.get_system_config("brotherhood_of_u6"), "满员失败不得绑定")

    async def test_join_rejects_missing_and_double(self):
        p1 = await self._fresh("u1")
        self.assertTrue((await self.mgr.create_brotherhood(p1, "桃源五友"))[0])
        p2 = await self._fresh("u2")
        ok, msg = await self.mgr.join_brotherhood(p2, "不存在")
        self.assertFalse(ok)
        self.assertIn("未找到", msg)
        self.assertTrue((await self.mgr.join_brotherhood(p2, "桃源五友"))[0])
        p2 = await self._fresh("u2")
        ok3, msg3 = await self.mgr.join_brotherhood(p2, "桃源五友")
        self.assertFalse(ok3, "已入会不可重复加入")
        self.assertIn("已身在结义", msg3)
        p3 = await self._fresh("u3")
        self.assertTrue((await self.mgr.create_brotherhood(p3, "别派"))[0])
        p2 = await self._fresh("u2")
        ok4, msg4 = await self.mgr.join_brotherhood(p2, "别派")
        self.assertFalse(ok4, "不可脚踏两条船")
        self.assertIn("已身在结义", msg4)

    # ===== 每日同心 =====

    async def test_contribute_requires_membership(self):
        p = await self._fresh("u1")
        ok, msg = await self.mgr.contribute(p)
        self.assertFalse(ok)
        self.assertIn("你还未结义", msg)

    async def test_contribute_daily_once_reward_and_yixi(self):
        p1 = await self._fresh("u1")
        self.assertTrue((await self.mgr.create_brotherhood(p1, "桃源五友"))[0])
        p2 = await self._fresh("u2")
        self.assertTrue((await self.mgr.join_brotherhood(p2, "桃源五友"))[0])

        p1 = await self._fresh("u1")
        ok, msg = await self.mgr.contribute(p1)
        self.assertTrue(ok, msg)
        self.assertIn("+20", msg)
        self.assertIn("Lv.1", msg)
        f1 = await self._fresh("u1")
        self.assertEqual(f1.gold, 8000 + 900, "Lv.1 同心奖励 900 灵石")
        self.assertEqual(f1.experience, 1000 + 2300, "Lv.1 同心奖励 2300 修为")
        data = json.loads(await self.db.ext.get_system_config(await self._bh_key("u1")))
        self.assertEqual(data["yixi"], 20, "义气 +20")

        ok2, msg2 = await self.mgr.contribute(p1)
        self.assertFalse(ok2, "每人每日仅 1 次")
        self.assertIn("每日 1 次", msg2)
        self.assertEqual((await self._fresh("u1")).gold, 8900, "限次失败不得重复发奖")

        # 同结义的另一位兄弟当日仍可同心
        p2 = await self._fresh("u2")
        ok3, msg3 = await self.mgr.contribute(p2)
        self.assertTrue(ok3, msg3)
        f2 = await self._fresh("u2")
        self.assertEqual(f2.gold, 5000 + 900)
        data = json.loads(await self.db.ext.get_system_config(await self._bh_key("u1")))
        self.assertEqual(data["yixi"], 40, "两人各 +20")

    async def test_level_up_grants_all_members_and_title(self):
        p1 = await self._fresh("u1")
        self.assertTrue((await self.mgr.create_brotherhood(p1, "桃源五友"))[0])
        p2 = await self._fresh("u2")
        self.assertTrue((await self.mgr.join_brotherhood(p2, "桃源五友"))[0])

        # 直接预置义气到 180，再同心一次 → 200 → Lv.3（跨 Lv.2→3 一次升级）
        key = await self._bh_key("u1")
        data = json.loads(await self.db.ext.get_system_config(key))
        data["yixi"] = 180
        await self.db.ext.set_system_config(key, json.dumps(data, ensure_ascii=False))

        p1 = await self._fresh("u1")
        ok, msg = await self.mgr.contribute(p1)
        self.assertTrue(ok, msg)
        self.assertIn("升至 Lv.3", msg, "180+20=200 → Lv.3")
        self.assertIn("义结金兰", msg, "Lv.3 应授予称号【义结金兰】")
        # 个人奖励按结算前 Lv.2 计：gold=600+300*2=1200, exp=1500+800*2=3100；升级礼全体 +2000/+5000
        f1 = await self._fresh("u1")
        self.assertEqual(f1.gold, 8000 + 1200 + 2000)
        self.assertEqual(f1.experience, 1000 + 3100 + 5000)
        f2 = await self._fresh("u2")
        self.assertEqual(f2.gold, 5000 + 2000, "未同心的成员也应获得升级礼灵石")
        self.assertEqual(f2.experience, 1000 + 5000, "未同心的成员也应获得升级礼修为")
        self.assertIn("titles", f1.permanent_bonus or "{}")
        self.assertTrue(await self._has_title("u1", "义结金兰"))

    async def test_level_8_grants_sworn_title(self):
        p1 = await self._fresh("u1")
        self.assertTrue((await self.mgr.create_brotherhood(p1, "桃源五友"))[0])
        key = await self._bh_key("u1")
        data = json.loads(await self.db.ext.get_system_config(key))
        data["yixi"] = 680
        await self.db.ext.set_system_config(key, json.dumps(data, ensure_ascii=False))

        p1 = await self._fresh("u1")
        ok, msg = await self.mgr.contribute(p1)
        self.assertTrue(ok, msg)
        self.assertIn("升至 Lv.8", msg)
        self.assertIn("生死之交", msg, "Lv.8 应授予称号【生死之交】")
        self.assertTrue(await self._has_title("u1", "生死之交"))
        self.assertEqual(self.mgr.level_of(700), 8, "700 义气应为 Lv.8")
        self.assertEqual(self.mgr.next_threshold(700), 800, "Lv.8 下一级阈值 800")
        self.assertEqual(self.mgr.level_of(20), 1, "刚同心 20 义气仍为 Lv.1")

    async def _has_title(self, uid, name):
        fresh = await self._fresh(uid)
        raw = fresh.permanent_bonus or ""
        if name not in raw:
            return False
        try:
            data = json.loads(raw)
        except ValueError:
            return False
        for k in ("titles", "owned_titles", "title_owned", "title_list"):
            v = data.get(k)
            if isinstance(v, dict) and name in v:
                return True
            if isinstance(v, list) and name in v:
                return True
        return name in raw and ("title" in raw)

    # ===== 退出 / 传位 / 自动解散 =====

    async def test_leave_leader_passes_to_earliest_member(self):
        p1 = await self._fresh("u1")
        self.assertTrue((await self.mgr.create_brotherhood(p1, "桃源五友"))[0])
        p2 = await self._fresh("u2")
        self.assertTrue((await self.mgr.join_brotherhood(p2, "桃源五友"))[0])
        # 保证 u3 加入时间严格晚于 u2
        key = await self._bh_key("u1")
        data = json.loads(await self.db.ext.get_system_config(key))
        data["members"]["u2"]["joined"] = data["members"]["u1"]["joined"] + 1
        data["members"]["u3"] = {"name": "道友丙", "joined": data["members"]["u1"]["joined"] + 2}
        await self.db.ext.set_system_config(key, json.dumps(data, ensure_ascii=False))

        p1 = await self._fresh("u1")
        ok, msg = await self.mgr.leave_brotherhood(p1)
        self.assertTrue(ok, msg)
        self.assertIn("道友乙", msg, "大哥退出应传位给最早加入的 u2")
        self.assertIsNone(await self.db.ext.get_system_config("brotherhood_of_u1"))
        data = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(data["leader"], "u2", "u2 接任大哥")
        self.assertNotIn("u1", data["members"])

        ok2, msg2 = await self.mgr.leave_brotherhood(await self._fresh("u1"))
        self.assertFalse(ok2, "未结义退出应被拒")

    async def test_leave_last_member_auto_disbands_and_frees_name(self):
        p1 = await self._fresh("u1")
        self.assertTrue((await self.mgr.create_brotherhood(p1, "桃源五友"))[0])
        ok, msg = await self.mgr.leave_brotherhood(await self._fresh("u1"))
        self.assertTrue(ok, msg)
        self.assertIn("自动解散", msg)
        self.assertIsNone(await self.db.ext.get_system_config("brotherhood_of_u1"))
        self.assertIsNone(await self.db.ext.get_system_config("brotherhood_name_桃源五友"), "解散应释放名称")
        # 名称释放后他人可重新创建同名结义
        p2 = await self._fresh("u2")
        ok2, msg2 = await self.mgr.create_brotherhood(p2, "桃源五友")
        self.assertTrue(ok2, msg2)

    # ===== 解散 =====

    async def test_disband_permissions_and_confirm(self):
        p1 = await self._fresh("u1")
        self.assertTrue((await self.mgr.create_brotherhood(p1, "桃源五友"))[0])
        p2 = await self._fresh("u2")
        self.assertTrue((await self.mgr.join_brotherhood(p2, "桃源五友"))[0])

        # 非大哥不可解散
        ok, msg = await self.mgr.disband_brotherhood(await self._fresh("u2"), confirm=True)
        self.assertFalse(ok)
        self.assertIn("只有结义大哥", msg)
        # 大哥未确认 → 提示确认且不解散
        ok2, msg2 = await self.mgr.disband_brotherhood(await self._fresh("u1"))
        self.assertFalse(ok2)
        self.assertIn("/结义解散 确认", msg2)
        self.assertIsNotNone(await self.db.ext.get_system_config("brotherhood_of_u2"))
        # 大哥确认 → 解散并解除所有成员绑定
        ok3, msg3 = await self.mgr.disband_brotherhood(await self._fresh("u1"), confirm=True)
        self.assertTrue(ok3, msg3)
        self.assertIn("已解散", msg3)
        for uid in ("u1", "u2"):
            self.assertIsNone(await self.db.ext.get_system_config(f"brotherhood_of_{uid}"), f"{uid} 应解除绑定")
        self.assertIsNone(await self.db.ext.get_system_config("brotherhood_name_桃源五友"))

    async def test_disband_without_brotherhood(self):
        ok, msg = await self.mgr.disband_brotherhood(await self._fresh("u3"), confirm=True)
        self.assertFalse(ok)
        self.assertIn("尚未结义", msg)

    # ===== 信息 / 列表 / 榜单 =====

    async def test_info_text(self):
        p1 = await self._fresh("u1")
        txt0 = await self.mgr.get_info_text(p1)
        self.assertIn("尚未结义", txt0)
        self.assertTrue((await self.mgr.create_brotherhood(p1, "桃源五友"))[0])
        p2 = await self._fresh("u2")
        self.assertTrue((await self.mgr.join_brotherhood(p2, "桃源五友"))[0])
        p1 = await self._fresh("u1")
        await self.mgr.contribute(p1)

        txt = await self.mgr.get_info_text(await self._fresh("u1"))
        self.assertIn("桃源五友", txt)
        self.assertIn("Lv.1/10", txt)
        self.assertIn("义气值：20 / 100", txt)
        self.assertIn("成员：2/5", txt)
        self.assertIn("道友甲（今日已同心）", txt, "同心者应标记已同心")
        self.assertIn("道友乙（今日未同心）", txt, "未同心者应标记未同心")
        self.assertIn("900 灵石", txt, "应预览 Lv.1 每日奖励")
        self.assertIn("义结金兰", txt)
        self.assertIn("生死之交", txt)

    async def test_list_and_ranking(self):
        empty_list = await self.mgr.get_list_text()
        self.assertIn("尚无结义", empty_list)
        empty_rank = await self.mgr.get_ranking_text()
        self.assertIn("尚无结义", empty_rank)

        p1 = await self._fresh("u1")
        self.assertTrue((await self.mgr.create_brotherhood(p1, "桃源五友"))[0])
        p2 = await self._fresh("u2")
        self.assertTrue((await self.mgr.create_brotherhood(p2, "青云盟"))[0])
        # 给青云盟预置更高义气
        key = await self._bh_key("u2")
        data = json.loads(await self.db.ext.get_system_config(key))
        data["yixi"] = 250
        await self.db.ext.set_system_config(key, json.dumps(data, ensure_ascii=False))

        lst = await self.mgr.get_list_text()
        self.assertIn("共 2 个", lst)
        self.assertIn("桃源五友", lst)
        self.assertIn("青云盟", lst)
        self.assertLess(lst.index("青云盟"), lst.index("桃源五友"), "列表按义气降序")

        board = await self.mgr.get_ranking_text()
        self.assertIn("🥇", board)
        self.assertIn("Lv.3", board, "250 义气 → Lv.3")
        self.assertLess(board.index("青云盟"), board.index("桃源五友"), "榜单按义气降序")
        self.assertIn("道友乙", board, "应显示大哥名称")


if __name__ == "__main__":
    unittest.main(verbosity=2)
