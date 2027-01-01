# tests/test_bugfix_v3_57_2.py
"""v3.57.2 缺陷修复回归测试：迁移/清理白名单/埋点/悬赏过期/罗盘并发/封号台/
称号补发/套装属性/丹药说明/洞天公式/登仙台/宗门秘境/群灵园/指令参数"""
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
_mig = _imp("data.migration")
MigrationManager = _mig.MigrationManager
ConfigManager = _imp("config_manager").ConfigManager
GameStore = _imp("managers.game_store").GameStore
PlayerBountyManager = _imp("managers.player_bounty_manager").PlayerBountyManager
BountyManager = _imp("managers.bounty_manager").BountyManager
LuckyWheelManager = _imp("managers.lucky_wheel_manager").LuckyWheelManager
TitleAuctionManager = _imp("managers.title_auction_manager").TitleAuctionManager
TitleManager = _imp("managers.title_manager").TitleManager
BlessedLandManager = _imp("managers.blessed_land_manager").BlessedLandManager
AscensionProjectManager = _imp("managers.ascension_project_manager").AscensionProjectManager
SectRaidManager = _imp("managers.sect_raid_manager").SectRaidManager
GroupGardenManager = _imp("managers.group_garden_manager").GroupGardenManager
PillHandler = _imp("handlers.pill_handler").PillHandler
PlayerHandler = _imp("handlers.player_handler").PlayerHandler
_utils = _imp("handlers.utils")


class _FakeAt:
    def __init__(self, qq):
        self.qq = qq


class FakeEvent:
    def __init__(self, uid, text="", self_id="99999", ats=None):
        self._uid = str(uid)
        self._self_id = str(self_id)
        self.message_str = text
        self.message_obj = SimpleNamespace(message=[_FakeAt(x) for x in (ats or [])])

    def get_sender_id(self):
        return self._uid

    def get_self_id(self):
        return self._self_id

    def get_message_str(self):
        return self.message_str


class BugfixV3572Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "fix.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        await self.db.ensure_performance_indexes()
        self.cm = ConfigManager(ROOT)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid="u1", **kw):
        kw.setdefault("user_name", uid)
        kw.setdefault("experience", 0)
        kw.setdefault("gold", 0)
        kw.setdefault("hp", 1000)
        p = Player(user_id=uid, **kw)
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 数据迁移 =====

    async def test_migration_v1_to_latest_preserves_old_player(self):
        import aiosqlite
        path = os.path.join(self._tmp.name, "v1.db")
        conn = await aiosqlite.connect(path)
        await conn.execute("CREATE TABLE db_info (version INTEGER NOT NULL)")
        await conn.execute("""
            CREATE TABLE players (
                user_id TEXT PRIMARY KEY, level_index INTEGER NOT NULL DEFAULT 0,
                spiritual_root TEXT NOT NULL DEFAULT '未知', experience INTEGER NOT NULL DEFAULT 0,
                gold INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT '空闲',
                hp INTEGER NOT NULL DEFAULT 100, max_hp INTEGER NOT NULL DEFAULT 100,
                attack INTEGER NOT NULL DEFAULT 10, defense INTEGER NOT NULL DEFAULT 5,
                spiritual_power INTEGER NOT NULL DEFAULT 50, mental_power INTEGER NOT NULL DEFAULT 50
            )
        """)
        await conn.execute("INSERT INTO db_info (version) VALUES (1)")
        await conn.execute(
            "INSERT INTO players (user_id, level_index, experience, gold, hp, mental_power) VALUES (?, ?, ?, ?, ?, ?)",
            ("old_user", 3, 1234, 5678, 88, 77),
        )
        await conn.commit()
        await conn.close()

        db2 = DataBase(path)
        await db2.connect()
        try:
            await MigrationManager(db2.conn, None).migrate()
            p = await db2.get_player_by_id("old_user")
            self.assertIsNotNone(p, "v1 老玩家升级后必须保留")
            self.assertEqual(p.level_index, 3)
            self.assertEqual(p.experience, 1234)
            self.assertEqual(p.gold, 5678)
            self.assertEqual(p.hp, 88)
            self.assertEqual(p.mental_power, 77)
        finally:
            await db2.close()

    async def test_migration_v10_keeps_user_name_and_hp(self):
        import aiosqlite
        path = os.path.join(self._tmp.name, "v10.db")
        conn = await aiosqlite.connect(path)
        try:
            await _mig._create_all_tables_v2(conn)
            await conn.execute(
                "INSERT INTO players (user_id, user_name, hp, level_index, experience, gold) VALUES (?, ?, ?, ?, ?, ?)",
                ("u10", "张三", 777, 5, 1000, 2000),
            )
            await conn.execute("ALTER TABLE players ADD COLUMN legacy_col TEXT DEFAULT ''")
            await conn.commit()
            await _mig._migrate_to_v10(conn, None)
            await conn.commit()
            async with conn.execute("SELECT user_name, hp FROM players WHERE user_id = 'u10'") as cur:
                row = await cur.fetchone()
            self.assertEqual(row[0], "张三", "v10 重建不得丢失 user_name")
            self.assertEqual(row[1], 777, "v10 重建不得丢失 hp")
        finally:
            await conn.close()

    async def test_fresh_install_seeds_three_spirit_eyes(self):
        async with self.db.conn.execute("SELECT COUNT(*) FROM spirit_eyes") as cur:
            cnt = (await cur.fetchone())[0]
        self.assertEqual(cnt, 3, "全新安装应预置 3 个初始灵眼")

    # ===== 2. 日键清理白名单 =====

    async def test_purge_dated_keys_whitelist_and_mid_date(self):
        now = int(time.time())
        old_day = time.strftime("%Y%m%d", time.localtime(now - 30 * 86400))
        old_seed = (now - 30 * 86400) // 7200
        should_delete = [
            f"stats_cmd_x_{old_day}",
            f"sweep_123_{old_day}_1",
            f"brotherhood_tx_9_{old_day}_u1",
            f"wmerch_{old_seed}_u1_1",
        ]
        should_keep = [
            f"admin_ban_{old_day}",
            f"escort_cd_{old_day}",
            f"firstweek_{old_day}",
            f"season_exp_1_{old_day}",
            f"title_cnt_cultivate_count_{old_day}",
            "not_dated_key",
        ]
        for k in should_delete + should_keep:
            await self.db.ext.set_system_config(k, "1")
        n = await self.db.ext.purge_dated_config_keys(8)
        self.assertGreaterEqual(n, len(should_delete))
        for k in should_delete:
            self.assertIsNone(await self.db.ext.get_system_config(k), f"过期日键 {k} 应被清理")
        for k in should_keep:
            self.assertIsNotNone(await self.db.ext.get_system_config(k), f"状态键 {k} 不得被误删")

    # ===== 3. 埋点 / 悬赏表事务 =====

    async def test_game_store_note_call_awaited_and_prefix(self):
        store = GameStore(self.db)
        n = await store.note_call("测试指令")
        self.assertEqual(n, 1)
        today = time.strftime("%Y%m%d")
        self.assertEqual(await self.db.ext.get_system_config(f"stats_cmd_测试指令_{today}"), "1")
        stats = await store.get_stats("测试指令", days=1)
        self.assertEqual(stats[0][1], 1)

    async def test_ensure_bounty_tables_does_not_break_outer_tx(self):
        self.db.ext._bounty_tables_ensured = False
        await self.db.begin_immediate()
        await self.db.conn.execute(
            "INSERT INTO system_config (key, value, updated_at) VALUES ('tx_probe', '1', 0)"
        )
        await self.db.ext.get_active_bounty("nobody")
        await self.db.conn.rollback()
        self.assertIsNone(await self.db.ext.get_system_config("tx_probe"),
                          "ensure_bounty_tables 不得提前提交外层事务")

    # ===== 4. 指令参数与 @ 解析 =====

    async def test_extract_command_args_and_at_skip_bot(self):
        ev = FakeEvent("10001", "/进攻灵脉 1 1000", self_id="99999")
        self.assertEqual(_utils.extract_command_args(ev, "1", "进攻灵脉"), "1 1000")
        ev2 = FakeEvent("10001", "罗盘 抽 3")
        self.assertEqual(_utils.extract_command_args(ev2, "抽", "罗盘"), "抽 3")
        # 无完整文本时回退原参数
        ev3 = FakeEvent("10001", "")
        self.assertEqual(_utils.extract_command_args(ev3, "1", "进攻灵脉"), "1")

        old_at = _all.At
        try:
            _all.At = _FakeAt
            bot_only = FakeEvent("10001", "", self_id="99999", ats=["99999"])
            self.assertEqual(_utils.extract_at_target(bot_only), "", "不得把机器人自身当作目标")
            self_only = FakeEvent("10001", "", self_id="99999", ats=["10001"])
            self.assertEqual(_utils.extract_at_target(self_only), "", "不得把发送者自己当作目标")
            other = FakeEvent("10001", "", self_id="99999", ats=["99999", "20002"])
            self.assertEqual(_utils.extract_at_target(other), "20002")
        finally:
            _all.At = old_at

    # ===== 5. 群灵园成熟后禁止覆盖 =====

    async def test_group_garden_ready_cannot_be_overwritten(self):
        p = await self._mk_player("gd1")
        mgr = GroupGardenManager(self.db)
        ready = {
            "crop": "青凝草", "planted_at": int(time.time()) - 100,
            "planted_by": "gd1", "planted_name": "gd1",
            "contributors": {"gd1": 20}, "ready": True,
        }
        await self.db.ext.set_system_config("garden_12345", json.dumps(ready, ensure_ascii=False))
        ok, msg = await mgr.plant("12345", p, "紫霄莲")
        self.assertFalse(ok)
        self.assertIn("成熟", msg)
        garden = await mgr.get_garden("12345")
        self.assertEqual(garden["crop"], "青凝草")

    # ===== 6. 洞天修为公式 =====

    async def test_blessed_land_collect_exp_formula(self):
        p = await self._mk_player("bl1", experience=100000, gold=0)
        now = int(time.time())
        await self.db.conn.execute(
            "INSERT INTO blessed_lands (user_id, land_type, land_name, level, exp_bonus, gold_per_hour, last_collect_time) "
            "VALUES (?, 1, '小洞天', 1, 0.05, 100, ?)",
            ("bl1", now - 3600),
        )
        await self.db.conn.commit()
        mgr = BlessedLandManager(self.db)
        ok, msg = await mgr.collect_income(p)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("bl1")
        self.assertEqual(fresh.experience, 105000, "100000 修为 × 5% × 1 小时 = 5000")
        self.assertEqual(fresh.gold, 100)

    # ===== 7. 登仙台首次进阶 =====

    async def test_ascension_first_donate_advances_stage(self):
        p = await self._mk_player("asc1", gold=60000)
        mgr = AscensionProjectManager(self.db)
        ok, msg = await mgr.donate(p, 50000)
        self.assertTrue(ok, msg)
        self.assertEqual(await self.db.ext.syscfg_get_number("ascension_stage"), 1)
        self.assertEqual(await self.db.ext.syscfg_get_number("ascension_funds"), 50000)
        fresh = await self._fresh("asc1")
        self.assertEqual(fresh.gold, 60000 - 50000 + 300, "首阶全服奖励 300 灵石")
        self.assertEqual(fresh.experience, 500)

    # ===== 8. 玩家悬赏过期 =====

    async def test_player_bounty_expiry_take_and_verify(self):
        await self._mk_player("pb1")
        p2 = await self._mk_player("pb2")
        mgr = PlayerBountyManager(self.db)
        now = int(time.time())
        pool = [
            {"id": 1, "poster_id": "pb1", "poster_name": "pb1", "desc": "过期单", "reward": 1000,
             "taken_by": None, "taken_name": None, "taken_at": 0, "created_at": now - 80 * 3600},
            {"id": 2, "poster_id": "pb1", "poster_name": "pb1", "desc": "超时单", "reward": 1000,
             "taken_by": "pb2", "taken_name": "pb2", "taken_at": now - 25 * 3600, "created_at": now - 30 * 3600},
        ]
        await self.db.ext.set_system_config("pblty_pool", json.dumps(pool, ensure_ascii=False))
        ok, msg = await mgr.take(p2, 1)
        self.assertFalse(ok)
        self.assertIn("72 小时", msg)
        self.assertEqual((await self._fresh("pb1")).gold, 2000, "两条过期悬赏赏金应一并退回发布者")
        await self.db.ext.set_system_config("pblty_pool", json.dumps([pool[1]], ensure_ascii=False))
        ok2, msg2 = await mgr.verify_and_pay(p2, 2)
        self.assertFalse(ok2)
        self.assertIn("24 小时", msg2)
        self.assertEqual((await self._fresh("pb1")).gold, 3000, "接单超时应退回发布者")
        self.assertEqual((await self._fresh("pb2")).gold, 0, "接单超时不得发放赏金")

    # ===== 9. 幸运罗盘并发扣款 =====

    async def test_lucky_wheel_paid_concurrent_single_charge(self):
        p = await self._mk_player("wh1", gold=1000)
        mgr = LuckyWheelManager(self.db)
        # 固定抽中谢谢参与，避免首抽返现 >=1000 时第二抽合法成功导致断言抖动
        with patch("random.choices", return_value=[LuckyWheelManager.SLOTS[0]]):
            results = await asyncio.gather(mgr.spin(p, True), mgr.spin(p, True))
        self.assertEqual(sum(1 for ok, _ in results if ok), 1, "仅一次付费抽取应成功")
        paid_key = mgr._paid_key("wh1")
        self.assertEqual(await self.db.ext.syscfg_get_number(paid_key), 1, "失败方必须释放次数占用")
        fresh = await self._fresh("wh1")
        self.assertGreaterEqual(fresh.gold, 0)
        self.assertLessEqual(fresh.gold, 10000)

    # ===== 10. 封号台事务 + 封号佩戴 =====

    async def test_title_auction_bid_and_equip_display(self):
        p1 = await self._mk_player("ta1", gold=500000)
        p2 = await self._mk_player("ta2", gold=500000)
        mgr = TitleAuctionManager(self.db)
        target = mgr._goods()[0]
        ok, msg = await mgr.bid(p1, target["idx"])
        self.assertTrue(ok, msg)
        fresh1 = await self._fresh("ta1")
        self.assertEqual(fresh1.gold, 500000 - target["price"])
        self.assertEqual(json.loads(fresh1.permanent_bonus).get("auction_title"), target["name"])
        ok2, msg2 = await mgr.bid(p2, target["idx"])
        self.assertFalse(ok2)
        self.assertEqual((await self._fresh("ta2")).gold, 500000, "竞拍失败不得扣款")
        tm = TitleManager(self.db)
        ok3, msg3 = tm.equip_display(fresh1, target["name"])
        self.assertTrue(ok3, msg3)
        self.assertEqual(fresh1.title, target["name"])

    # ===== 11. 称号图鉴值型补发 =====

    async def test_title_sync_value_counters(self):
        p = await self._mk_player("tt1")
        await self.db.ext.set_system_config("tower_best_tt1", "10")
        await self.db.ext.set_system_config("hunt_total_tt1", "50")
        await self.db.ext.set_system_config("ladder_pts_tt1", "30")
        tm = TitleManager(self.db)
        msg = await tm.sync_missing_titles(p)
        self.assertIn("补发", msg)
        fresh = await self._fresh("tt1")
        owned = json.loads(fresh.permanent_bonus).get("titles", {})
        self.assertIn("破阵先锋", owned)
        self.assertIn("降妖伏魔", owned)
        self.assertIn("初入天梯", owned)

    # ===== 12. 套装属性生效 =====

    async def test_equip_set_bonus_in_total_attributes(self):
        p = Player(user_id="set1", physical_damage=10, magic_damage=10,
                   physical_defense=10, magic_defense=10, mental_power=100)
        p.weapon = "天罡道刀"
        p.armor = "天罡帝符"
        total = p.get_total_attributes([])
        self.assertEqual(total["physical_damage"], 110, "天罡 2 件套应 +100 物伤")

    # ===== 13. 丹药信息效果说明 =====

    async def test_pill_info_effect_descriptions(self):
        ph = PillHandler(self.db, self.cm)
        bt = ph.pill_manager.get_pill_by_name("筑基丹")
        self.assertIsNotNone(bt)
        desc_bt = ph._get_effect_description(bt)
        self.assertIn("突破成功率", desc_bt)
        legacy = self.cm.items_data.get("幽冥丹")
        self.assertIsNotNone(legacy)
        desc_legacy = ph._get_effect_description(legacy)
        self.assertIn("增加修为", desc_legacy)

    # ===== 14. 节日物品均为真实配置 =====

    async def test_festival_items_are_real(self):
        ph = PlayerHandler(self.db, {}, self.cm)
        allowed = set(self.cm.items_data) | set(self.cm.pills_data) | set(self.cm.exp_pills_data) | set(self.cm.utility_pills_data)
        for md, fest in ph.FESTIVALS.items():
            item = fest.get("item")
            if item:
                self.assertIn(item, allowed, f"{md} 节日物品 {item} 不存在于配置")
        self.assertEqual(ph.FESTIVALS["08-15"]["item"], "空间石")
        self.assertEqual(ph.FESTIVALS["12-22"]["item"], "护体符")

    # ===== 15. 宗门秘境过期清理 =====

    async def test_sect_raid_expired_cleanup_glob(self):
        mgr = SectRaidManager(self.db)
        await self.db.ext.set_system_config(
            "sectboss_active_1", json.dumps({"name": "测试妖王", "max_hp": 100, "end_ts": int(time.time()) - 10})
        )
        await self.db.ext.set_system_config("sectboss_hp_1", "100")
        await self.db.ext.set_system_config("sectboss_dmg_1_u1", "10")
        await self.db.ext.set_system_config("sectboss_dmg_10_u1", "20")
        self.assertTrue(await mgr._clear_expired(1))
        self.assertIsNone(await self.db.ext.get_system_config("sectboss_active_1"))
        self.assertIsNone(await self.db.ext.get_system_config("sectboss_hp_1"))
        self.assertIsNone(await self.db.ext.get_system_config("sectboss_dmg_1_u1"))
        self.assertEqual(await self.db.ext.get_system_config("sectboss_dmg_10_u1"), "20",
                         "GLOB 前缀清理不得误删其他宗门伤害键")

    # ===== 16. 悬赏难度按配置 min_level =====

    async def test_bounty_difficulty_plan_reads_config(self):
        mgr = BountyManager(self.db)
        self.assertEqual(mgr._get_difficulty_plan(0), ["easy"])
        self.assertIn("normal", mgr._get_difficulty_plan(3))
        self.assertNotIn("hard", mgr._get_difficulty_plan(3))
        self.assertIn("hard", mgr._get_difficulty_plan(7))
        self.assertIn("elite", mgr._get_difficulty_plan(12))


if __name__ == "__main__":
    unittest.main()
