# tests/test_bugfix_v3_57_1.py
"""v3.57.1 缺陷修复回归测试：天劫/宗门贡献商店/每日任务上限/结义称号/灵田倍率/
WebUI 配置接线/护体符/整行回写/天道盘并发/幽灵物品/护府惩罚/魔潮原子结算/天气 CAS"""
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
ConfigManager = _imp("config_manager").ConfigManager
BreakthroughManager = _imp("core.breakthrough_manager").BreakthroughManager
SectShopManager = _imp("managers.sect_shop_manager").SectShopManager
DailyTaskManager = _imp("managers.daily_task_manager").DailyTaskManager
BrotherhoodManager = _imp("managers.brotherhood_manager").BrotherhoodManager
TitleManager = _imp("managers.title_manager").TitleManager
SpiritFarmManager = _imp("managers.spirit_farm_manager").SpiritFarmManager
_farm_mod = _imp("managers.spirit_farm_manager")
WeatherManager = _imp("managers.weather_manager").WeatherManager
TowerManager = _imp("managers.tower_manager").TowerManager
HuntManager = _imp("managers.hunt_manager").HuntManager
RedPacketManager = _imp("managers.redpacket_manager").RedPacketManager
RootGradeManager = _imp("managers.root_grade_manager").RootGradeManager
CalamityManager = _imp("managers.calamity_manager").CalamityManager
DaoBetManager = _imp("managers.dao_bet_manager").DaoBetManager
PlayerHandler = _imp("handlers.player_handler").PlayerHandler
CombatManager = _imp("managers.combat_manager").CombatManager


class BugfixV3571Test(unittest.IsolatedAsyncioTestCase):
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

    # ===== 1. 天劫 =====

    async def test_tribulation_failure_keeps_old_realm_and_attributes(self):
        p = await self._mk_player(
            "tj1", level_index=11, experience=1_000_000, gold=1_000_000,
            hp=5000, lifespan=1000, physical_damage=100, magic_damage=100,
            physical_defense=100, magic_defense=100, max_blood_qi=100,
            blood_qi=100, max_spiritual_qi=1000, spiritual_qi=1000,
            mental_power=100,
        )
        cfg = {"TRIBULATION_CONFIG": {
            "MAJOR_REALM_BOUNDARIES": [12],
            "BASE_SURVIVE_RATE": 0.0,
            "TRIB_FAIL_EXP_LOSS": 0.2,
        }}
        mgr = BreakthroughManager(self.db, self.cm, cfg)
        with patch("random.random", return_value=0.0):
            ok, msg, _died = await mgr.execute_breakthrough(p)
        self.assertFalse(ok, "天劫失败不应返回突破成功")
        self.assertIn("天劫失败", msg)
        self.assertIn("境界突破中止", msg)
        fresh = await self._fresh("tj1")
        self.assertEqual(fresh.level_index, 11, "天劫失败不得提升境界")
        self.assertEqual(fresh.physical_damage, 100, "天劫失败不得保留属性增益")
        self.assertEqual(fresh.magic_damage, 100)
        self.assertEqual(fresh.physical_defense, 100)
        self.assertEqual(fresh.max_spiritual_qi, 1000)
        self.assertEqual(fresh.lifespan, 1000)
        self.assertEqual(fresh.experience, 1_000_000 - int(1_000_000 * 0.2))
        self.assertEqual(fresh.hp, 1000, "天劫失败气血 hp//5")

    async def test_tribulation_boundaries_config_wired(self):
        p = await self._mk_player("tj2", level_index=11, experience=1_000_000, gold=1_000_000)
        cfg = {"TRIBULATION_CONFIG": {"MAJOR_REALM_BOUNDARIES": [99]}}
        mgr = BreakthroughManager(self.db, self.cm, cfg)
        with patch("random.random", return_value=0.0):
            ok, msg, _died = await mgr.execute_breakthrough(p)
        self.assertTrue(ok, msg)
        self.assertNotIn("天劫降临", msg)
        fresh = await self._fresh("tj2")
        self.assertEqual(fresh.level_index, 12)

    async def test_tribulation_auto_pass_keeps_talismans(self):
        p = await self._mk_player(
            "tj4", level_index=11, experience=1_000_000, gold=1_000_000,
            permanent_bonus=json.dumps({"daoyun_guarantee": 1}),
            storage_ring_items=json.dumps({"护体符": 2}),
        )
        cfg = {"TRIBULATION_CONFIG": {"MAJOR_REALM_BOUNDARIES": [12]}}
        mgr = BreakthroughManager(self.db, self.cm, cfg)
        with patch("random.random", return_value=0.0):
            ok, msg, _died = await mgr.execute_breakthrough(p)
        self.assertTrue(ok, msg)
        self.assertIn("天劫降临", msg)
        fresh = await self._fresh("tj4")
        self.assertEqual(fresh.level_index, 12)
        self.assertEqual(json.loads(fresh.storage_ring_items).get("护体符"), 2,
                         "道韵必成自动通过天劫不应消耗护体符")

    async def test_karma_bonus_not_dropped_by_pill(self):
        p = await self._mk_player("tj3", level_index=9, experience=1_000_000)
        mgr = BreakthroughManager(self.db, self.cm, {})
        rate0, _ = await mgr.calculate_breakthrough_success_rate(p, "筑基丹")
        p.karma = -5
        rate1, info = await mgr.calculate_breakthrough_success_rate(p, "筑基丹")
        self.assertAlmostEqual(rate1, rate0 - 0.05, places=6,
                               msg="破境丹分支必须保留功德/业力修正")
        self.assertIn("业力缠身", info)

    # ===== 2. 宗门贡献商店 =====

    async def test_sect_shop_pill_redeem_and_disabled(self):
        p = await self._mk_player("ss1", sect_contribution=2000)
        sect = SimpleNamespace(sect_name="青云宗", buildings=json.dumps({"炼丹房": 3}))
        mgr = SectShopManager(self.db, None, config={"SECT_SHOP_CONFIG": {"ENABLED": True}})
        # 商品表中的丹药必须是真实存在的丹药
        for name, gtype, _cost, _desc, _lv in mgr.SHOP:
            if gtype == "pill":
                pill_name = name.split(" x")[0]
                self.assertTrue(
                    pill_name in self.cm.pills_data or pill_name in self.cm.exp_pills_data,
                    f"商品丹药 {pill_name} 不存在于丹药配置",
                )
        idx = next(i for i, row in enumerate(mgr.SHOP, 1) if "筑基丹" in row[0])
        ok, msg = await mgr.redeem(p, sect, idx)
        self.assertTrue(ok, msg)
        self.assertIn("丹药背包", msg)
        fresh = await self._fresh("ss1")
        self.assertEqual(fresh.sect_contribution, 500)
        self.assertEqual(fresh.get_pills_inventory().get("筑基丹"), 1)

        # 并发兑换同一丹药：两次扣贡献、两颗都到账（事务串行化背包读改写）
        p_conc = await self._mk_player("ss2", sect_contribution=5000)
        mgr_conc = SectShopManager(self.db, None, config={"SECT_SHOP_CONFIG": {"ENABLED": True}})
        results = await asyncio.gather(
            mgr_conc.redeem(p_conc, sect, idx),
            mgr_conc.redeem(p_conc, sect, idx),
        )
        self.assertTrue(all(ok for ok, _ in results), results)
        fresh_conc = await self._fresh("ss2")
        self.assertEqual(fresh_conc.sect_contribution, 5000 - 1500 * 2)
        self.assertEqual(fresh_conc.get_pills_inventory().get("筑基丹"), 2)

        mgr_off = SectShopManager(self.db, None, config={"SECT_SHOP_CONFIG": {"ENABLED": False}})
        self.assertIn("暂未开放", await mgr_off.get_panel(fresh, sect))
        ok2, msg2 = await mgr_off.redeem(fresh, sect, idx)
        self.assertFalse(ok2)
        self.assertIn("暂未开放", msg2)

        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('CMD_SECT_SHOP = "贡献商店"', main_src)
        self.assertIn('CMD_SECT_REDEEM = "贡献兑换"', main_src)
        self.assertIn("@filter.command(CMD_SECT_SHOP", main_src)
        self.assertIn("@filter.command(CMD_SECT_REDEEM", main_src)

    # ===== 3. 每日任务上限 =====

    async def test_daily_task_accept_limit_blocks_repeat_farming(self):
        p = await self._mk_player("dt1", level_index=0)
        mgr = DailyTaskManager(self.db)
        for i in range(5):
            ok, msg = await mgr.generate_task(p, "黄")
            self.assertTrue(ok, f"第 {i + 1} 次接取应成功: {msg}")
            await self.db.conn.execute(
                "UPDATE daily_tasks SET status = 2 WHERE user_id = ? AND status = 1", ("dt1",)
            )
            await self.db.conn.commit()
            ok_claim, msg_claim, _items = await mgr.claim_rewards(p)
            self.assertTrue(ok_claim, msg_claim)
        ok, msg = await mgr.generate_task(p, "黄")
        self.assertFalse(ok, "领奖后继续接取应受每日次数上限限制")
        self.assertIn("次数已用尽", msg)
        date = time.strftime("%Y%m%d")
        used = await self.db.ext.syscfg_get_number(f"task_accept_dt1_黄_{date}")
        self.assertEqual(used, 5)
        mats = mgr._scale_reward(p, "天")["materials"]
        for m in mats:
            self.assertIn(m["name"], self.cm.items_data, f"任务材料 {m['name']} 应为真实物品")
        # 任务榜应展示已完成待领取任务
        await self.db.ext.set_system_config(
            "task_board_probe", "1"
        )
        await self.db.conn.execute(
            "INSERT INTO daily_tasks (user_id, task_level, title, target_type, target_count, current_progress, status, rewards_json, expire_time) "
            "VALUES (?, '黄', '晨钟暮鼓', 'check_in', 1, 1, 2, '{}', ?)",
            ("dt1", int(time.time()) + 3600),
        )
        await self.db.conn.commit()
        board = await mgr.show_board(p)
        self.assertIn("已完成待领取", board)

    # ===== 4. 结义称号/自愈/ID =====

    async def test_brotherhood_all_members_title_and_sync_and_leave(self):
        p1 = await self._mk_player("bh1", gold=10000)
        p2 = await self._mk_player("bh2", gold=5000)
        mgr = BrotherhoodManager(self.db)
        ok, msg = await mgr.create_brotherhood(p1, "桃源五友")
        self.assertTrue(ok, msg)
        ok, msg = await mgr.join_brotherhood(p2, "桃源五友")
        self.assertTrue(ok, msg)
        bh_key = "brotherhood_data_" + await self.db.ext.get_system_config("brotherhood_of_bh1")
        data = json.loads(await self.db.ext.get_system_config(bh_key))
        data["yixi"] = 180
        await self.db.ext.set_system_config(bh_key, json.dumps(data, ensure_ascii=False))
        ok, msg = await mgr.contribute(await self._fresh("bh1"))
        self.assertTrue(ok, msg)
        self.assertIn("升至 Lv.3", msg)
        for uid in ("bh1", "bh2"):
            fresh = await self._fresh(uid)
            bonus = json.loads(fresh.permanent_bonus or "{}")
            self.assertIn("义结金兰", (bonus.get("titles") or {}), f"{uid} 应同步获得结义称号")

        # 历史遗漏自愈：等级已到 8，sync_missing_titles 应补发两个结义称号
        p3 = await self._mk_player("bh3", gold=10000)
        ok, msg = await mgr.create_brotherhood(p3, "桃园四友")
        self.assertTrue(ok, msg)
        bh_key3 = "brotherhood_data_" + await self.db.ext.get_system_config("brotherhood_of_bh3")
        data3 = json.loads(await self.db.ext.get_system_config(bh_key3))
        data3["yixi"] = 700
        await self.db.ext.set_system_config(bh_key3, json.dumps(data3, ensure_ascii=False))
        tm = TitleManager(self.db)
        sync_msg = await tm.sync_missing_titles(await self._fresh("bh3"))
        self.assertIn("补发", sync_msg)
        bonus3 = json.loads((await self._fresh("bh3")).permanent_bonus or "{}")
        owned = bonus3.get("titles") or {}
        self.assertIn("义结金兰", owned)
        self.assertIn("生死之交", owned)

        # 退会再加入另一个结义，同日不得重复领取同心奖励
        p5 = await self._mk_player("bh5", gold=10000)
        ok, msg = await mgr.create_brotherhood(p5, "甲会")
        self.assertTrue(ok, msg)
        ok, msg = await mgr.contribute(await self._fresh("bh5"))
        self.assertTrue(ok, msg)
        ok, msg = await mgr.leave_brotherhood(await self._fresh("bh5"))
        self.assertTrue(ok, msg)
        ok, msg = await mgr.create_brotherhood(await self._fresh("bh5"), "乙会")
        self.assertTrue(ok, msg)
        ok, msg = await mgr.contribute(await self._fresh("bh5"))
        self.assertFalse(ok, "同一玩家每日只能同心一次，退会换结义不可重领")
        self.assertIn("今日同心已聚", msg)

        # 异常分支自愈：结义数据缺失时退出应真正解除绑定（提交删除）
        p4 = await self._mk_player("bh4")
        await self.db.ext.set_system_config("brotherhood_of_bh4", "missing_id")
        ok, msg = await mgr.leave_brotherhood(p4)
        self.assertFalse(ok)
        self.assertIn("解除绑定", msg)
        self.assertIsNone(await self.db.ext.get_system_config("brotherhood_of_bh4"))

    # ===== 5. 灵田倍率与护府惩罚 =====

    async def test_farm_weather_almanac_and_shield(self):
        today = time.strftime("%Y%m%d")
        await self.db.ext.set_system_config(
            f"weather_today_{today}",
            json.dumps({"key": "rain", "name": "灵雨", "icon": "🌧️", "desc": "",
                        "effects": {"farm": 2.0}, "date": today}, ensure_ascii=False),
        )
        await self.db.ext.set_system_config(
            f"almanac_{today}",
            json.dumps({"effects": {"farm": 1.5}, "date": today}, ensure_ascii=False),
        )
        mgr = SpiritFarmManager(self.db)
        now = int(time.time())
        crops = json.dumps([{"name": "灵草", "planted_time": now - 7200, "mature_time": now - 3600}])
        season_mult = _farm_mod.get_season_yield_mult()
        expected = int(500 * (1.0 * season_mult * 2.0 * 1.5))

        p = await self._mk_player("fm1", gold=20000)
        ok, msg = await mgr.create_farm(p)
        self.assertTrue(ok, msg)
        await self.db.conn.execute("UPDATE spirit_farms SET crops = ? WHERE user_id = ?", (crops, "fm1"))
        await self.db.conn.commit()
        ok, msg = await mgr.harvest(await self._fresh("fm1"))
        self.assertTrue(ok, msg)
        fresh = await self._fresh("fm1")
        self.assertEqual(fresh.experience, expected, "天象/黄历 farm 倍率必须生效")
        self.assertIn("今日天象生效", msg)
        self.assertIn("今日黄历生效", msg)

        p2 = await self._mk_player("fm2", gold=20000)
        ok, msg = await mgr.create_farm(p2)
        self.assertTrue(ok, msg)
        await self.db.conn.execute("UPDATE spirit_farms SET crops = ? WHERE user_id = ?", (crops, "fm2"))
        await self.db.conn.execute(
            "UPDATE players SET shield_expire_time = ? WHERE user_id = ?", (now + 3600, "fm2")
        )
        await self.db.conn.commit()
        ok, msg = await mgr.harvest(await self._fresh("fm2"))
        self.assertTrue(ok, msg)
        fresh2 = await self._fresh("fm2")
        self.assertEqual(fresh2.experience, int(expected * 0.8), "护府大阵应降低灵田产出 20%")
        self.assertIn("护府大阵", msg)

    # ===== 6. WebUI 配置接线 =====

    async def test_webui_configs_wired(self):
        p = await self._mk_player("cfg1", experience=1000)
        tower = TowerManager(self.db, self.cm, None, {
            "TOWER_CONFIG": {"DAILY_CHALLENGES": 4, "DAILY_SWEEPS": 1, "SWEEP_RATE": 0.5}
        })
        self.assertEqual(tower.DAILY_CHALLENGES, 4)
        self.assertEqual(tower.DAILY_SWEEPS, 1)
        self.assertEqual(tower.SWEEP_RATE, 0.5)
        await self.db.ext.set_system_config("tower_best_cfg1", "1")
        ok, msg = await tower.sweep(p)
        self.assertTrue(ok, msg)
        self.assertIn("50%收益", msg)
        self.assertTrue(tower._sweep_key("cfg1").endswith(time.strftime("%Y%m%d")),
                        "扫荡次数键应带日期，跨天重置")
        self.assertEqual(
            (await self._fresh("cfg1")).experience,
            1000 + int(TowerManager._floor_rewards(1)[0] * 0.5),
        )
        ok, msg = await tower.sweep(p)
        self.assertFalse(ok)
        self.assertIn("扫荡次数已用尽", msg)

        hunt = HuntManager(self.db, self.cm, None, {
            "HUNT_CONFIG": {"DAILY_HUNTS": 2, "FRAG_DROP_HUNT": 0.0},
            "BESTIARY_CONFIG": {"COMPLETION_REWARD": 12345},
        })
        self.assertEqual(hunt.DAILY_HUNTS, 2)
        self.assertEqual(hunt.FRAG_DROP_HUNT, 0.0)
        self.assertEqual(hunt.BESTIARY_REWARD, 12345)
        self.assertIn("/2", await hunt.get_panel(p))
        await self.db.ext.set_system_config(
            "bestiary_cfg1", json.dumps(HuntManager.BODIES, ensure_ascii=False)
        )
        before_gold = (await self._fresh("cfg1")).gold
        reward_msg = await hunt.maybe_claim_bestiary(p)
        self.assertIn("12,345", reward_msg)
        self.assertEqual((await self._fresh("cfg1")).gold, before_gold + 12345)

        rp = RedPacketManager(self.db, {
            "RED_PACKET_CONFIG": {"MAX_TOTAL": 500, "MAX_COUNT": 3, "EXPIRE_SECONDS": 120}
        })
        self.assertEqual(rp.MAX_TOTAL, 500)
        self.assertEqual(rp.MAX_COUNT, 3)
        self.assertEqual(rp.EXPIRE_SECONDS, 120)
        ok, msg = await rp.send(p, 600, 1)
        self.assertFalse(ok)
        self.assertIn("500", msg)

        rg = RootGradeManager(self.db, {"ROOT_GRADE_CONFIG": {"COST_BASE": 123}})
        self.assertEqual(rg._cost(0), 123)
        self.assertIn("123", await rg.get_panel(p))

    async def test_hunt_loss_records_species(self):
        p = await self._mk_player("hn1", hp=100)
        hunt = HuntManager(self.db, self.cm, None, {})
        with patch.object(CombatManager, "player_vs_boss",
                          return_value={"winner": "hunt", "rounds": 1}):
            ok, msg, win = await hunt.hunt(p)
        self.assertTrue(ok)
        self.assertFalse(win)
        self.assertIn("图鉴收录新物种", msg)
        seen = json.loads(await self.db.ext.get_system_config(hunt._bestiary_key("hn1")) or "[]")
        self.assertEqual(len(seen), 1, "战败也应收录遭遇的妖兽物种")

    # ===== 7. 护体符产出 =====

    async def test_huti_talisman_obtainable(self):
        item = self.cm.items_data.get("护体符")
        self.assertIsNotNone(item, "护体符必须加入 items.json")
        self.assertGreater(item.get("price", 0), 0)
        self.assertGreater(item.get("shop_weight", 0), 0)

    # ===== 8. 幽灵物品 =====

    async def test_no_ghost_rewards(self):
        ph = PlayerHandler(self.db, {}, self.cm)
        allowed = set(self.cm.items_data) | set(self.cm.pills_data) | set(self.cm.exp_pills_data) \
            | set(self.cm.utility_pills_data) | set(_farm_mod.SPIRIT_HERBS) | {"天阶·混元道果"}
        for md, fest in ph.FESTIVALS.items():
            self.assertNotIn(fest.get("item"), ("极品洗练石", "天外陨铁"), f"{md} 仍含幽灵物品")
            if fest.get("item"):
                self.assertIn(fest["item"], allowed, f"{md} 节日物品 {fest['item']} 无配置")
        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("update_player(player)", main_src, "main.py 不应再有整行回写")
        self.assertIn("last_check_in_date != ?", main_src, "一键日常签到应条件原子占位")

    # ===== 9. 天道盘 CAS 复核 =====

    async def test_dao_bet_cas_side_conflict_refunds(self):
        p = await self._mk_player("db1", gold=10000)
        mgr = DaoBetManager(self.db)
        date = mgr._today()
        seeded = {
            "date": date, "red_pool": 100, "blue_pool": 0, "settled": False,
            "bets": {"db1": {"side": "red", "amount": 100, "name": "db1"}},
        }
        await self.db.ext.set_system_config(mgr._key(date), json.dumps(seeded, ensure_ascii=False))
        stale = {"date": date, "red_pool": 0, "blue_pool": 0, "bets": {}, "settled": False}
        with patch.object(mgr, "_get_or_create", new=AsyncMock(return_value=(date, stale))):
            ok, msg = await mgr.bet(p, "玄", 100)
        self.assertFalse(ok)
        self.assertIn("三心二意", msg)
        self.assertEqual((await self._fresh("db1")).gold, 10000, "CAS 复核冲突必须原路退款")

    # ===== 10. 天气 CAS 并发 =====

    async def test_weather_ensure_today_concurrent_cas(self):
        wm = WeatherManager(self.db)
        results = await asyncio.gather(*[wm.ensure_today() for _ in range(5)])
        self.assertTrue(all(r == results[0] for r in results), "并发首掷只能产生一份天象")
        raw = await self.db.ext.get_system_config(wm._today_key())
        self.assertEqual(json.loads(raw), results[0])

    # ===== 11. 魔潮原子结算 =====

    async def test_calamity_settle_and_expire_atomic(self):
        await self._mk_player("cl1", gold=0)
        await self._mk_player("cl2", gold=0)
        mgr = CalamityManager(self.db)
        await self.db.ext.set_system_config(mgr.KEY_ACTIVE, "1")
        await self.db.ext.set_system_config("tide_contrib_cl1", "1000")
        await self.db.ext.set_system_config("tide_contrib_cl2", "2000")
        ok, msg = await mgr._settle_success()
        self.assertTrue(ok, msg)
        ok2, _ = await mgr._settle_success()
        self.assertFalse(ok2, "重复结算应被拒绝")
        self.assertEqual((await self._fresh("cl1")).gold, 3150)
        self.assertEqual((await self._fresh("cl2")).gold, 3300)
        self.assertIsNone(await self.db.ext.get_system_config("tide_contrib_cl1"))
        self.assertIsNotNone(await self.db.ext.get_system_config("tide_bless_cl1"))
        self.assertEqual(await self.db.ext.get_system_config(mgr.KEY_ACTIVE), "0")

        await self.db.ext.set_system_config(mgr.KEY_ACTIVE, "1")
        await self.db.ext.set_system_config(mgr.KEY_END, str(int(time.time()) - 10))
        await self.db.ext.set_system_config(mgr.KEY_TARGET, "100")
        await self.db.ext.set_system_config(mgr.KEY_PROGRESS, "0")
        await self.db.ext.set_system_config("tide_contrib_cl1", "500")
        ok3, msg3 = await mgr.check_and_expire()
        self.assertTrue(ok3, msg3)
        self.assertEqual(await self.db.ext.get_system_config(mgr.KEY_ACTIVE), "0")
        self.assertIsNotNone(await self.db.ext.get_system_config(mgr.KEY_AFTERMATH))
        self.assertIsNone(await self.db.ext.get_system_config("tide_contrib_cl1"))


if __name__ == "__main__":
    unittest.main()
