# tests/test_new_gameplay_v3_94_0.py
"""v3.94.0 玩法深化与修正（第三十二批）：幽灵掉落物清理 · 镇妖塔/宗门秘境事务内最新战斗快照"""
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
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
CombatManager = _imp("managers.combat_manager").CombatManager
BossManager = _imp("managers.boss_manager").BossManager
RiftManager = _imp("managers.rift_manager").RiftManager
TowerManager = _imp("managers.tower_manager").TowerManager
SectRaidManager = _imp("managers.sect_raid_manager").SectRaidManager
StorageRingHandler = _imp("handlers.storage_ring_handler").StorageRingHandler
ITEM_CATEGORIES = _imp("handlers.storage_ring_handler").ITEM_CATEGORIES

GHOST_ITEMS = {"混沌精华", "神兽之骨", "远古秘籍", "仙器碎片"}


def _config_item_names():
    """收集 config/*.json 中所有 name 字段，作为真实配置物品/物品名集合"""
    names = set()
    for path in sorted((ROOT / "config").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        stack = [data]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if isinstance(cur.get("name"), str):
                    names.add(cur["name"])
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
    return names


class NewGameplayV3940Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3940.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.tower = TowerManager(self.db, self.cm, self.ring)
        self.raid = SectRaidManager(self.db, self.cm, self.ring)
        self.config_names = _config_item_names()

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=1, sect_id=0):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        p.permanent_bonus = "{}"
        await self.db.create_player(p)
        await self.db.update_player_fields(
            uid, gold=gold, experience=exp, level_index=level,
            sect_id=sect_id, permanent_bonus="{}",
        )
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _setup_raid_boss(self, sect_id, max_hp=5000, name="测试妖王"):
        state = {
            "name": name,
            "max_hp": max_hp,
            "end_ts": int(time.time()) + 3600,
        }
        await self.db.ext.set_system_config(
            self.raid._active_key(sect_id), json.dumps(state, ensure_ascii=False)
        )
        await self.db.ext.set_system_config(self.raid._hp_key(sect_id), str(max_hp))
        return state

    # ===== 1. 世界Boss掉落表只包含真实配置物品 =====

    async def test_boss_drop_table_only_real_config_items(self):
        for tier, table in BossManager.BOSS_DROP_TABLE.items():
            self.assertTrue(table, f"Boss {tier} 掉落表不应为空")
            for entry in table:
                name = entry["name"]
                self.assertNotIn(name, GHOST_ITEMS, f"Boss {tier} 仍引用幽灵物品: {name}")
                self.assertIn(name, self.config_names, f"Boss {tier} 掉落物不存在于配置: {name}")
                self.assertGreater(entry["weight"], 0)
                self.assertLessEqual(entry["min"], entry["max"])

    # ===== 2. 秘境物品/丹药掉落表只包含真实配置物品 =====

    async def test_rift_drop_tables_only_real_config_items(self):
        for level, table in RiftManager.RIFT_DROP_TABLE.items():
            self.assertTrue(table, f"秘境 {level} 掉落表不应为空")
            for entry in table:
                name = entry["name"]
                self.assertNotIn(name, GHOST_ITEMS, f"秘境 {level} 仍引用幽灵物品: {name}")
                self.assertIn(name, self.config_names, f"秘境 {level} 掉落物不存在于配置: {name}")
                self.assertGreater(entry["weight"], 0)
                self.assertLessEqual(entry["min"], entry["max"])
        for level, table in RiftManager.RIFT_PILL_DROP_TABLE.items():
            for entry in table:
                name = entry["name"]
                self.assertIn(name, self.config_names, f"秘境 {level} 丹药不存在于配置: {name}")

    # ===== 3. 储物戒分类关键词清理幽灵物品，新掉落物可正确分类 =====

    async def test_storage_ring_categories_use_real_items_and_categorize_drops(self):
        all_keywords = {kw for keywords in ITEM_CATEGORIES.values() for kw in keywords}
        self.assertTrue(GHOST_ITEMS.isdisjoint(all_keywords),
                        f"储物戒分类仍含幽灵物品关键词: {GHOST_ITEMS & all_keywords}")
        for keyword in ITEM_CATEGORIES["材料"]:
            self.assertIn(keyword, self.config_names,
                          f"储物戒材料分类关键词不是真实配置物品: {keyword}")

        handler = StorageRingHandler.__new__(StorageRingHandler)
        handler.config_manager = self.cm
        categorized = handler._categorize_items({
            "冰火双生花": 1,
            "太虚骨": 2,
            "混元铁": 1,
            "焚天地火功": 1,
            "灵草": 3,
        })
        materials = categorized.get("材料", [])
        techniques = categorized.get("功法", [])
        self.assertIn(("冰火双生花", 1), materials)
        self.assertIn(("太虚骨", 2), materials)
        self.assertIn(("混元铁", 1), materials)
        self.assertIn(("灵草", 3), materials)
        self.assertIn(("焚天地火功", 1), techniques)
        self.assertNotIn("其他", categorized)

    # ===== 4. 镇妖塔：事务内按最新主修功法/洗练词条计算特效与五行 =====

    async def test_tower_challenge_uses_fresh_main_technique_snapshot(self):
        stale = await self._mk_player("tw_fresh_tech", exp=0)
        bonus = json.dumps({"affixes": [{"key": "crit_rate", "value": 7}]}, ensure_ascii=False)
        await self.db.update_player_fields(
            "tw_fresh_tech",
            experience=200000,
            main_technique="青锋功",
            permanent_bonus=bonus,
        )
        captured = {}

        def fake_combat(self_, player_stats, boss_stats):
            captured["stats"] = player_stats
            return {"winner": "tw_fresh_tech", "rounds": 1}

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_combat):
            ok, msg, _ = await self.tower.challenge(stale)
        self.assertTrue(ok, msg)
        stats = captured["stats"]
        self.assertEqual(stats.exp, 200000, "应使用事务内最新修为")
        self.assertEqual(stats.hp, CombatManager().calculate_hp_mp(200000)[0],
                         "应使用事务内最新气血")
        self.assertEqual(stats.element, "金", "应读取最新主修功法的配置五行")
        self.assertEqual(stats.effects["crit_rate"], 22, "功法特效与洗练词条应按最新快照合计")
        self.assertEqual(stats.effects["combo_rate"], 10)

    # ===== 5. 镇妖塔：事务内按最新武器计算五行 =====

    async def test_tower_challenge_uses_fresh_weapon_snapshot(self):
        stale = await self._mk_player("tw_fresh_weapon", exp=100000)
        await self.db.update_player_fields("tw_fresh_weapon", weapon="赤焰灵剑")
        captured = {}

        def fake_combat(self_, player_stats, boss_stats):
            captured["stats"] = player_stats
            return {"winner": "tw_fresh_weapon", "rounds": 1}

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_combat):
            ok, msg, _ = await self.tower.challenge(stale)
        self.assertTrue(ok, msg)
        self.assertEqual(captured["stats"].element, "火", "应读取最新武器的配置五行")

    # ===== 6. 宗门秘境：事务内按最新修为/功法/词条计算战斗属性 =====

    async def test_sect_raid_challenge_uses_fresh_snapshot_stats(self):
        stale = await self._mk_player("sr_fresh", exp=0, level=30, sect_id=4)
        await self._setup_raid_boss(4, max_hp=5000)
        bonus = json.dumps({"affixes": [{"key": "crit_rate", "value": 7}]}, ensure_ascii=False)
        await self.db.update_player_fields(
            "sr_fresh",
            experience=50000,
            main_technique="青锋功",
            permanent_bonus=bonus,
        )
        captured = {}

        def fake_combat(self_, player_stats, boss_stats):
            captured["stats"] = player_stats
            return {"damage_to_boss": 10}

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", fake_combat):
            ok, msg, killed = await self.raid.challenge(stale, 4)
        self.assertTrue(ok, msg)
        self.assertFalse(killed)
        stats = captured["stats"]
        self.assertEqual(stats.exp, 50000, "应使用事务内最新修为")
        self.assertEqual(stats.hp, CombatManager().calculate_hp_mp(50000)[0],
                         "应使用事务内最新气血")
        self.assertEqual(stats.element, "金", "应读取最新主修功法的配置五行")
        self.assertEqual(stats.effects["crit_rate"], 22, "功法特效与洗练词条应按最新快照合计")
        self.assertEqual(stats.effects["combo_rate"], 10)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.raid._hp_key(4)), 4990)


if __name__ == "__main__":
    unittest.main()
