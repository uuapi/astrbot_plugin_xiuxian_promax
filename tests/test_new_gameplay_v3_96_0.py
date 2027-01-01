# tests/test_new_gameplay_v3_96_0.py
"""v3.96.0 玩法深化与修正（第三十四批）：秘境幽影战斗快照 · 押镖劫镖事务内最新PVP · 常规Boss新鲜快照 · 储物戒分类与批量取出事务"""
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
UserStatus = _imp("models_extended").UserStatus
DataBase = _imp("data.data_manager").DataBase
MigrationManager = _imp("data.migration").MigrationManager
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
CombatManager = _imp("managers.combat_manager").CombatManager
BossManager = _imp("managers.boss_manager").BossManager
RiftManager = _imp("managers.rift_manager").RiftManager
EscortManager = _imp("managers.escort_manager").EscortManager
StorageRingHandler = _imp("handlers.storage_ring_handler").StorageRingHandler


class FakeEvent:
    def __init__(self, uid: str):
        self._uid = uid
        self.replies = []

    def get_sender_id(self):
        return self._uid

    def get_sender_name(self):
        return self._uid

    def get_message_str(self):
        return ""

    def plain_result(self, text):
        self.replies.append(text)
        return text


class NewGameplayV3960Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3960.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.combat = CombatManager()
        self.boss = BossManager(self.db, self.combat, self.cm, self.ring)
        self.rift = RiftManager(self.db, self.cm, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(
        self, uid, gold=0, exp=0, hp=1000, level=5, items=None,
        main_technique="", weapon="", permanent_bonus="{}",
    ):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=hp, weapon=weapon,
            main_technique=main_technique, permanent_bonus=permanent_bonus,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        await self.db.update_player_fields(
            uid, gold=gold, experience=exp, level_index=level, hp=hp,
            weapon=weapon, main_technique=main_technique,
            permanent_bonus=permanent_bonus,
        )
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_boss(self, name="测试妖王", hp=100, max_hp=100, reward=500):
        cur = await self.db.conn.execute(
            "INSERT INTO boss (boss_name, boss_level, hp, max_hp, atk, defense, stone_reward, create_time, status) "
            "VALUES (?, '练气', ?, ?, 10, 0, ?, ?, 1)",
            (name, hp, max_hp, reward, int(time.time())),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    async def _set_escort(self, uid, escort_gold=5000, escort_exp=1000):
        await self.db.ext.set_user_busy(
            uid, UserStatus.DELIVERING, int(time.time()) + 1800,
            {"escort_gold": escort_gold, "escort_exp": escort_exp},
        )

    @staticmethod
    def _affix_bonus(crit=7):
        return json.dumps({"affixes": [{"key": "crit_rate", "value": crit}]}, ensure_ascii=False)

    # ===== 1. 秘境幽影：事务内最新快照 + 装备/功法特效 + 配置五行 =====

    async def test_rift_shadow_uses_fresh_effects_and_config_element(self):
        stale = await self._mk_player("sh1", exp=10000, level=5)
        await self.db.update_player_fields(
            "sh1", experience=200000, main_technique="青锋功",
            permanent_bonus=self._affix_bonus(),
        )
        captured = {}

        def fake_battle(self_, p_stats, boss_stats):
            captured["stats"] = p_stats
            return {"winner": "sh1", "rounds": 1}

        with patch("random.random", side_effect=[0.0, 0.5]), \
                patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_battle):
            msg = await self.rift._shadow_encounter("sh1", stale, 1)
        self.assertIn("幽影", msg)
        stats = captured["stats"]
        self.assertEqual(stats.exp, 200000, "幽影战应使用最新修为快照")
        self.assertEqual(stats.hp, CombatManager().calculate_hp_mp(200000)[0],
                         "幽影战应使用最新修为计算气血")
        self.assertEqual(stats.element, "金", "应读取最新主修功法的配置五行")
        self.assertEqual(stats.effects["crit_rate"], 22, "功法特效与洗练词条应合计生效")
        self.assertEqual(stats.effects["combo_rate"], 10)
        fresh = await self._fresh("sh1")
        self.assertEqual(fresh.experience, 200000 + 300)

    async def test_rift_shadow_reward_rolls_back_on_storage_failure(self):
        stale = await self._mk_player("sh2", exp=10000, level=5)

        def fake_battle(self_, p_stats, boss_stats):
            return {"winner": "sh2", "rounds": 1}

        with patch("random.random", side_effect=[0.0, 0.05]), \
                patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_battle), \
                patch.object(self.ring, "store_item",
                             new=AsyncMock(side_effect=RuntimeError("ring boom"))):
            with self.assertRaises(RuntimeError):
                await self.rift._shadow_encounter("sh2", stale, 1)
        fresh = await self._fresh("sh2")
        self.assertEqual(fresh.experience, 10000, "幽影奖励入库异常必须整体回滚修为")
        self.assertEqual(fresh.get_storage_ring_items(), {})

    # ===== 2. 劫镖：事务内重读双方最新属性并计入特效/五行，过期快照不生效 =====

    async def test_rob_escort_uses_fresh_combat_snapshots(self):
        await self._mk_player("rt1", level=5, exp=1000)
        await self._mk_player("ra1", level=5, exp=1000, items={"迷神香": 1})
        stale_attacker = await self._fresh("ra1")
        await self._set_escort("rt1", 5000)
        mgr = EscortManager(self.db, self.combat, self.ring, self.cm)
        captured = {}
        orig_begin = self.db.begin_immediate
        bonus = self._affix_bonus()

        async def update_then_begin(*args, **kwargs):
            await self.db.conn.execute(
                "UPDATE players SET experience = ?, main_technique = ?, permanent_bonus = ? WHERE user_id = ?",
                (200000, "青锋功", bonus, "ra1"),
            )
            await self.db.conn.execute(
                "UPDATE players SET experience = ?, main_technique = ?, permanent_bonus = ? WHERE user_id = ?",
                (150000, "青锋功", bonus, "rt1"),
            )
            await self.db.conn.commit()
            return await orig_begin(*args, **kwargs)

        def fake_pvp(self_, p1, p2, combat_type=1):
            captured["p1"] = p1
            captured["p2"] = p2
            return {"winner": "ra1", "combat_log": ["战斗日志"]}

        with patch.object(self.db, "begin_immediate", side_effect=update_then_begin), \
                patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_player", fake_pvp):
            ok, msg = await mgr.rob_escort(stale_attacker, "rt1")
        self.assertTrue(ok, msg)
        self.assertEqual(captured["p1"].exp, 200000, "劫镖者应使用事务内最新修为快照")
        self.assertEqual(captured["p2"].exp, 150000, "押镖人应使用事务内最新修为快照")
        self.assertEqual(captured["p1"].element, "金")
        self.assertEqual(captured["p2"].element, "金")
        self.assertEqual(captured["p1"].effects["crit_rate"], 22)
        self.assertEqual(captured["p2"].effects["crit_rate"], 22)
        fresh = await self._fresh("ra1")
        self.assertEqual(fresh.gold, 1500)
        self.assertEqual(fresh.get_storage_ring_items().get("迷神香", 0), 0)

    async def test_rob_escort_rechecks_level_with_fresh_attacker(self):
        await self._mk_player("rt2", level=5, exp=1000)
        await self._mk_player("ra2", level=5, exp=1000, items={"迷神香": 1})
        stale = await self._fresh("ra2")  # 调用方快照仍为 5 级
        await self.db.update_player_fields("ra2", level_index=1)
        await self._set_escort("rt2", 5000)
        mgr = EscortManager(self.db, self.combat, self.ring, self.cm)

        def fake_pvp(self_, p1, p2, combat_type=1):
            return {"winner": "ra2", "combat_log": ["战斗日志"]}

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_player", fake_pvp):
            ok, msg = await mgr.rob_escort(stale, "rt2")
        self.assertFalse(ok)
        self.assertIn("境界等级", msg)
        fresh = await self._fresh("ra2")
        self.assertEqual(fresh.get_storage_ring_items().get("迷神香"), 1,
                         "境界不足不得消耗迷神香")
        self.assertIsNone(await self.db.ext.get_system_config("escort_rob_cd_ra2"),
                          "境界不足不得占用劫镖冷却")
        cd = await self.db.ext.get_user_cd("rt2")
        self.assertEqual(cd.get_extra_data()["escort_gold"], 5000)

    async def test_rob_escort_combat_exception_rolls_back_state(self):
        await self._mk_player("rt3", level=5, exp=1000)
        await self._mk_player("ra3", level=5, exp=1000, items={"迷神香": 1})
        attacker = await self._fresh("ra3")
        await self._set_escort("rt3", 5000)
        mgr = EscortManager(self.db, self.combat, self.ring, self.cm)

        def boom(self_, p1, p2, combat_type=1):
            raise RuntimeError("pvp boom")

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_player", boom):
            with self.assertRaises(RuntimeError):
                await mgr.rob_escort(attacker, "rt3")
        fresh = await self._fresh("ra3")
        self.assertEqual(fresh.get_storage_ring_items().get("迷神香"), 1,
                         "战斗异常必须回滚迷神香扣除")
        self.assertIsNone(await self.db.ext.get_system_config("escort_rob_cd_ra3"),
                          "战斗异常必须回滚劫镖冷却")
        cd = await self.db.ext.get_user_cd("rt3")
        self.assertEqual(cd.get_extra_data()["escort_gold"], 5000)

    # ===== 3. 常规Boss：战斗前重读最新玩家快照并计入装备/功法特效 =====

    async def test_boss_challenge_uses_fresh_snapshot_and_effects(self):
        boss_id = await self._mk_boss(hp=100, max_hp=100, reward=500)
        await self._mk_player("bc1", gold=100, exp=10000, hp=1000, level=5)
        orig_get_impart = self.db.ext.get_impart_info
        bonus = self._affix_bonus()

        async def update_then_impart(uid):
            await self.db.conn.execute(
                "UPDATE players SET experience = ?, main_technique = ?, permanent_bonus = ? WHERE user_id = ?",
                (200000, "青锋功", bonus, "bc1"),
            )
            await self.db.conn.commit()
            return await orig_get_impart(uid)

        captured = {}

        def fake_battle(self_, p_stats, boss_stats):
            captured["stats"] = p_stats
            return {
                "winner": "bc1", "reward": 500, "rounds": 2,
                "player_final_hp": 500, "player_final_mp": 200,
                "boss_final_hp": 0, "combat_log": ["你击败了Boss"],
            }

        with patch.object(self.db.ext, "get_impart_info", new=update_then_impart), \
                patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_battle):
            ok, msg, result = await self.boss.challenge_boss("bc1")
        self.assertTrue(ok, msg)
        self.assertIsNotNone(result)
        stats = captured["stats"]
        self.assertEqual(stats.exp, 200000, "挑战Boss应使用战斗前重读的最新修为快照")
        self.assertEqual(stats.hp, CombatManager().calculate_hp_mp(200000)[0])
        self.assertEqual(stats.element, "金", "应读取最新主修功法的配置五行")
        self.assertEqual(stats.effects["crit_rate"], 22)
        self.assertEqual(stats.effects["combo_rate"], 10)
        fresh = await self._fresh("bc1")
        self.assertEqual(fresh.gold, 600)
        self.assertEqual((await self.db.ext.get_boss_by_id(boss_id)).status, 0)

    # ===== 4. 储物戒：按配置类型正确分类，批量取出单事务且使用最新快照 =====

    async def test_storage_ring_categorize_by_config_type(self):
        handler = StorageRingHandler(self.db, self.cm)
        items = {
            "乾坤伞": 1,          # 法器·武器 -> 装备
            "噬魂袍": 1,          # 法器·防具 -> 装备
            "青铜剑": 1,          # weapons.json type=weapon -> 装备
            "九天谱": 1,          # 功法 -> 功法
            "九天精铁诀": 1,      # 功法名含精铁 -> 功法
            "灵草": 2,            # 材料 -> 材料
            "幽冥玄铁剑": 1,      # 法器武器名含玄铁 -> 装备
            "八卦精铁符": 1,      # 符箓名含精铁 -> 其他
            "万古精铁液": 1,      # 丹药名含精铁 -> 其他
        }
        cat = handler._categorize_items(items)
        for name in ("乾坤伞", "噬魂袍", "青铜剑", "幽冥玄铁剑"):
            self.assertIn((name, 1), cat.get("装备", []), f"{name} 应归入装备")
        for name in ("九天谱", "九天精铁诀"):
            self.assertIn((name, 1), cat.get("功法", []), f"{name} 应归入功法")
        self.assertEqual({n for n, _ in cat.get("材料", [])}, {"灵草"})
        for name in ("八卦精铁符", "万古精铁液"):
            self.assertIn((name, 1), cat.get("其他", []), f"{name} 应归入其他")

    async def test_storage_ring_batch_retrieve_uses_fresh_snapshot_and_syncs(self):
        await self._mk_player("sr1", items={"乾坤伞": 1, "青铜剑": 1, "灵草": 2})
        handler = StorageRingHandler(self.db, self.cm)
        stale = await self._fresh("sr1")
        stale.set_storage_ring_items({})  # 调用方持有过期空快照
        event = FakeEvent("sr1")
        async for _ in handler.handle_retrieve_all.__wrapped__(handler, stale, event, "装备"):
            pass
        self.assertTrue(event.replies, "应返回批量取出结果")
        reply = event.replies[0]
        self.assertIn("已取出", reply)
        self.assertIn("乾坤伞×1", reply)
        self.assertIn("青铜剑×1", reply)
        fresh = await self._fresh("sr1")
        self.assertEqual(fresh.get_storage_ring_items(), {"灵草": 2})
        self.assertEqual(stale.get_storage_ring_items(), {"灵草": 2},
                         "批量取出后应同步调用方储物戒")

    async def test_storage_ring_batch_retrieve_rolls_back_on_midway_failure(self):
        await self._mk_player("sr2", items={"灵草": 2, "玄铁": 1, "乾坤伞": 1})
        handler = StorageRingHandler(self.db, self.cm)
        player = await self._fresh("sr2")
        event = FakeEvent("sr2")
        orig_retrieve = handler.storage_ring_manager.retrieve_item
        calls = {"n": 0}

        async def fail_second(p, item_name, count=1, external_transaction=False):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("retrieve boom")
            return await orig_retrieve(
                p, item_name, count, external_transaction=external_transaction
            )

        with patch.object(handler.storage_ring_manager, "retrieve_item", new=fail_second):
            with self.assertRaises(RuntimeError):
                async for _ in handler.handle_retrieve_all.__wrapped__(
                    handler, player, event, "材料"
                ):
                    pass
        fresh = await self._fresh("sr2")
        self.assertEqual(
            fresh.get_storage_ring_items(),
            {"灵草": 2, "玄铁": 1, "乾坤伞": 1},
            "批量取出中途异常必须整体回滚，不得半取出",
        )

    async def test_storage_ring_all_config_items_map_to_expected_categories(self):
        handler = StorageRingHandler(self.db, self.cm)
        items = {}
        expected = {}
        for cfg in self.cm.items_data.values():
            if not isinstance(cfg, dict):
                continue
            name = cfg.get("name")
            if not name:
                continue
            items[name] = 1
            item_type = cfg.get("type", "")
            if item_type in ("法器", "武器", "防具"):
                expected[name] = "装备"
            elif item_type in ("功法", "心法"):
                expected[name] = "功法"
            elif item_type == "材料":
                expected[name] = "材料"
            else:
                expected[name] = "其他"
        cat = handler._categorize_items(items)
        actual = {name: category for category, arr in cat.items() for name, _ in arr}
        wrong = {
            name: (expected[name], actual.get(name))
            for name in expected if actual.get(name) != expected[name]
        }
        self.assertEqual(wrong, {}, "全部配置物品应按类型归入正确分类")


if __name__ == "__main__":
    unittest.main()
