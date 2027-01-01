# handlers/combat_handlers.py
import re
import time
from astrbot.api.event import AstrMessageEvent
from astrbot.api.all import At  # v3.52.7：星号导入改为显式导入（仅用到 At）
from ..managers.combat_manager import CombatManager, CombatStats
from ..data.data_manager import DataBase
from ..core import EquipmentManager, PillManager

DUEL_COOLDOWN = 300
SPAR_COOLDOWN = 60

class CombatHandlers:
    def __init__(self, db: DataBase, combat_mgr: CombatManager, config_manager=None, ladder_mgr=None):
        self.db = db
        self.combat_mgr = combat_mgr
        self.config_manager = config_manager
        self.ladder_mgr = ladder_mgr  # v3.30.0 段位天梯
        self.equipment_mgr = EquipmentManager(db, config_manager)
        self.pill_mgr = PillManager(db, config_manager)
        # 按 user_id 记录战斗结果：并发对战时互相独立，防止 A 的结果覆盖 B 导致任务记错人
        self.last_duel_result = {}
        self.last_spar_fought = {}

    async def _record_ladder(self, user_id: str, winner_id, duel: bool) -> str:
        """v3.30.0：结算天梯积分（发起方），返回附加提示（异常安全）"""
        if not self.ladder_mgr:
            return ""
        try:
            # v3.56.0 修复：平局时 combat_manager 返回的 winner 是字符串"平局"而非 None，
            # 原判断只认 None，导致平局被误记为 lose 扣天梯分
            if winner_id is None or winner_id == "平局":
                outcome = "draw"
            elif winner_id == user_id:
                outcome = "win"
            else:
                outcome = "lose"
            return await self.ladder_mgr.record(user_id, outcome, duel)
        except Exception:
            return ""
    
    async def _get_combat_cooldown(self, user_id: str) -> dict:
        try:
            async with self.db.conn.execute("SELECT last_duel_time, last_spar_time FROM combat_cooldowns WHERE user_id = ?", (user_id,)) as cursor:
                row = await cursor.fetchone()
                if row: return {"last_duel_time": row[0], "last_spar_time": row[1]}
        except Exception as e:
            # 冷却读取失败若静默按"无冷却"处理，防刷机制即失效；必须留痕
            from astrbot.api import logger
            logger.error(f"读取战斗冷却失败（按无冷却降级）: {e}")
        return {"last_duel_time": 0, "last_spar_time": 0}

    async def _update_combat_cooldown(self, user_id: str, combat_type: str):
        now = int(time.time())
        try:
            if combat_type == "duel":
                await self.db.conn.execute("INSERT INTO combat_cooldowns (user_id, last_duel_time, last_spar_time) VALUES (?, ?, 0) ON CONFLICT(user_id) DO UPDATE SET last_duel_time = ?", (user_id, now, now))
            else:
                await self.db.conn.execute("INSERT INTO combat_cooldowns (user_id, last_duel_time, last_spar_time) VALUES (?, 0, ?) ON CONFLICT(user_id) DO UPDATE SET last_spar_time = ?", (user_id, now, now))
            await self.db.conn.commit()
        except Exception as e:
            from astrbot.api import logger
            logger.error(f"写入战斗冷却失败: {e}")

    async def _get_target_id(self, event: AstrMessageEvent, arg: str) -> str:
        """解析目标ID（终极修复）"""
        sender_id = str(event.get_sender_id())
        self_id = ""
        try:
            if hasattr(event, "get_self_id"): self_id = str(event.get_self_id())
            elif hasattr(event, "message_obj") and hasattr(event.message_obj, "self_id"): self_id = str(event.message_obj.self_id)
        except Exception: pass

        message_chain = []
        if hasattr(event, "message_obj") and event.message_obj:
            message_chain = getattr(event.message_obj, "message", []) or []

        valid_at_ids = []
        for component in message_chain:
            candidate_str = ""
            if isinstance(component, At):
                for attr in ("qq", "target", "uin", "user_id"):
                    val = getattr(component, attr, None)
                    if val:
                        candidate_str = str(val).lstrip("@")
                        break
            elif isinstance(component, str) and "[CQ:at,qq=" in component:
                m = re.search(r"\[CQ:at,qq=(\d+)\]", component)
                if m: candidate_str = m.group(1)

            if candidate_str and candidate_str.isdigit():
                if candidate_str != sender_id and candidate_str != self_id:
                    valid_at_ids.append(candidate_str)

        if valid_at_ids: return valid_at_ids[-1]
        if arg:
            cleaned = arg.strip().lstrip("@")
            if cleaned.isdigit() and cleaned != sender_id and cleaned != self_id: return cleaned
        
        message_text = ""
        if hasattr(event, "message_str"): message_text = event.message_str or ""
        numbers = re.findall(r'\d{5,}', message_text)
        for num in numbers:
            if num != sender_id and num != self_id: return num
                
        return None

    def _calculate_equipment_bonus(self, player) -> dict:
        bonus = {"atk": 0, "defense": 0}
        if not self.config_manager: return bonus
        # v3.57.2 修复：武器/防具兼容 weapons.json 与 items.json（原实现只查 weapons_data，
        # 导致 items.json 中数百件法器武器在 PVP/心魔面板攻击加成恒为 0）
        if player.weapon:
            data = (self.config_manager.weapons_data.get(player.weapon)
                    or self.config_manager.items_data.get(player.weapon))
            if data:
                bonus["atk"] += (data.get("atk", 0) or 0) + (data.get("physical_damage", 0) or 0) + (data.get("magic_damage", 0) or 0)
                bonus["defense"] += (data.get("physical_defense", 0) or 0) + (data.get("magic_defense", 0) or 0)
        if player.armor:
            data = (self.config_manager.items_data.get(player.armor)
                    or self.config_manager.weapons_data.get(player.armor))
            if data:
                bonus["defense"] += (data.get("physical_defense", 0) or 0) + (data.get("magic_defense", 0) or 0)
                bonus["atk"] += (data.get("atk", 0) or 0) + (data.get("physical_damage", 0) or 0) + (data.get("magic_damage", 0) or 0)
        return bonus

    async def _prepare_combat_stats(self, user_id: str, include_sect_tech: bool = True) -> CombatStats:
        player = await self.db.get_player_by_id(user_id)
        if not player: return None
        
        await self.pill_mgr.update_temporary_effects(player)
        pill_multipliers = self.pill_mgr.calculate_pill_attribute_effects(player)
        
        impart_info = await self.db.ext.get_impart_info(user_id)
        hp_buff = impart_info.impart_hp_per if impart_info else 0.0
        mp_buff = impart_info.impart_mp_per if impart_info else 0.0
        atk_buff = impart_info.impart_atk_per if impart_info else 0.0
        
        base_hp, base_mp = self.combat_mgr.calculate_hp_mp(player.experience, hp_buff, mp_buff)
        # v3.57.2 修复：攻击丹药倍率此前被错误乘到气血；且防御减益被 max(物防,法防) 掩盖
        hp = base_hp
        mp = base_mp
        is_body = getattr(player, "cultivation_type", "灵修") == "体修"
        dmg_key = "physical_damage" if is_body else "magic_damage"
        def_key = "physical_defense" if is_body else "magic_defense"
        try:
            atk_pill_mult = float(pill_multipliers.get(dmg_key, 1.0) or 1.0)
        except (TypeError, ValueError):
            atk_pill_mult = 1.0
        try:
            def_pill_mult = float(pill_multipliers.get(def_key, 1.0) or 1.0)
        except (TypeError, ValueError):
            def_pill_mult = 1.0
        
        base_atk = self.combat_mgr.calculate_atk(player.experience, player.atkpractice, atk_buff, player.physical_damage, player.magic_damage, player.cultivation_type)
        base_atk = int(base_atk * max(0.0, atk_pill_mult))
        
        equip_bonus = self._calculate_equipment_bonus(player)
        final_atk = base_atk + equip_bonus["atk"]
        
        effects = self.equipment_mgr.get_combat_effects(player)

        title_magic = 0
        title_def_bonus = 0
        try:
            from ..managers.title_manager import TitleManager
            tm = TitleManager(self.db)
            tstats = tm.get_active_bonus(player)
            if tstats:
                final_atk += int(tstats.get("atk", 0))
                title_magic = int(tstats.get("magic", 0))
                title_def_bonus = int(tstats.get("phys_def", 0)) + int(tstats.get("magic_def", 0))
                effects["crit_rate"] = effects.get("crit_rate", 0) + int(tstats.get("crit", 0))
                effects["lifesteal"] = effects.get("lifesteal", 0) + int(tstats.get("lifesteal", 0))
        except Exception: pass

        # v3.57.2：装备套装固定攻防加成生效
        try:
            from ..managers.enhance_systems import EquipSetManager
            for entry in EquipSetManager(self.db).match_sets(player):
                st = entry.get("stats") or {}
                final_atk += int(st.get("atk", 0) or 0) + int(st.get("magic", 0) or 0)
                title_def_bonus += int(st.get("phys_def", 0) or 0) + int(st.get("magic_def", 0) or 0)
        except Exception:
            pass

        from ..managers.pet_manager import PetManager
        pet_mgr = PetManager(self.db)
        pet = await pet_mgr.get_pet(user_id)
        if pet:
            pet_effects = pet_mgr.get_pet_combat_effects(pet)
            for k, v in pet_effects.items(): effects[k] = effects.get(k, 0) + v
            try:
                coop_rate, coop_mult = await pet_mgr.get_coop_profile(pet, user_id=user_id)
                if coop_rate > 0 and coop_mult > 0:
                    effects["pet_damage_mult"] = coop_mult
                    effects["pet_coop_rate"] = coop_rate
            except Exception:
                pass
                
        final_defense = int(equip_bonus["defense"] * max(0.0, def_pill_mult))
        final_defense += title_def_bonus
        final_atk += title_magic

        # 宗门科技·玄壁阵：宗门成员 PVP 防御 +2%/级（满 10%）
        if include_sect_tech and getattr(player, "sect_id", 0):
            try:
                from ..managers.sect_tech_manager import SectTechManager
                sect_def_bonus = await SectTechManager(self.db).get_defense_bonus(int(player.sect_id))
                if sect_def_bonus > 0:
                    final_defense += int(final_defense * sect_def_bonus)
            except Exception:
                pass

        player.hp = hp
        player.mp = mp
        player.atk = final_atk
        await self.db.update_player_fields(player.user_id, hp=player.hp, mp=player.mp, atk=player.atk)

        return CombatStats(
            user_id=user_id, name=player.user_name if player.user_name else f"道友{user_id}",
            hp=hp, max_hp=hp, mp=mp, max_mp=mp, atk=final_atk, defense=final_defense,
            exp=player.experience, effects=effects,
            element=(self._get_element_of(player.main_technique) or self._get_element_of(player.weapon))
        )

    def _get_element_of(self, item_name: str) -> str:
        if not item_name: return ""
        if self.config_manager and hasattr(self.config_manager, "get_item_element"):
            explicit = self.config_manager.get_item_element(item_name)
            if explicit: return explicit
        return self.combat_mgr.get_element_from_name(item_name)

    async def handle_duel(self, event: AstrMessageEvent, target: str):
        user_id = event.get_sender_id()
        target_id = await self._get_target_id(event, target)
        if not target_id:
            yield event.plain_result("❌ 未识别到对手！请 @对方 或输入对方QQ号。\n用法：/决斗 @道友")
            return
        if user_id == target_id:
            yield event.plain_result("❌ 不能和自己决斗。")
            return

        cooldowns = await self._get_combat_cooldown(user_id)
        now = int(time.time())
        remaining_cd = DUEL_COOLDOWN - (now - cooldowns["last_duel_time"])
        if cooldowns["last_duel_time"] and remaining_cd > 0:
            yield event.plain_result(f"❌ 决斗调息中，请 {remaining_cd // 60} 分 {remaining_cd % 60} 秒后再战。")
            return
        # 同对手30分钟冷却（防轮换对手刷称号）
        duo_key = f"duel_pair_{user_id}_{target_id}"
        duo_val = await self.db.ext.get_system_config(duo_key)
        if duo_val and duo_val.isdigit() and now < int(duo_val):
            remain = int(duo_val) - now
            yield event.plain_result(
                f"❌ 你与该对手刚刚交过手（{remain // 60} 分 {remain % 60} 秒后可再战）。\n"
                f"💡 换个对手，或等冷却结束。"
            )
            return

        target_player = await self.db.get_player_by_id(target_id)
        if not target_player:
            yield event.plain_result(f"❌ 对方（识别到ID: {target_id}）尚未踏入仙途，请先发送 /我要修仙。")
            return

        p1_stats = await self._prepare_combat_stats(user_id)
        p2_stats = await self._prepare_combat_stats(target_id)
        if not p1_stats or not p2_stats:
            yield event.plain_result("❌ 战斗状态准备失败，请重试。")
            return

        result = self.combat_mgr.player_vs_player(p1_stats, p2_stats, combat_type=2)
        self.last_duel_result[user_id] = result
        
        await self.db.ext.update_player_hp_mp(user_id, p1_stats.max_hp, p1_stats.max_mp)
        await self.db.ext.update_player_hp_mp(target_id, p2_stats.max_hp, p2_stats.max_mp)
        await self._update_combat_cooldown(user_id, "duel")
        await self.db.ext.set_system_config(f"duel_pair_{user_id}_{target_id}", str(now + 1800))
        
        log_lines = result['combat_log']
        final_log = "\n".join(log_lines)
        
        # 计算真实的剩余血量百分比
        p1_hp_pct = int(result["player1_real_hp"] / p1_stats.max_hp * 100) if p1_stats.max_hp else 0
        p2_hp_pct = int(result["player2_real_hp"] / p2_stats.max_hp * 100) if p2_stats.max_hp else 0

        if result['winner'] == user_id:
            final_log += f"\n\n🏆 决斗结束，{p1_stats.name} 获胜！\n(剩余血量: {p1_hp_pct}% vs {p2_hp_pct}%)"
        elif result['winner'] == target_id:
            final_log += f"\n\n🏆 决斗结束，{p2_stats.name} 获胜！\n(剩余血量: {p1_hp_pct}% vs {p2_hp_pct}%)"
        else:
            final_log += f"\n\n🏆 决斗结束，平局！\n(剩余血量: {p1_hp_pct}% vs {p2_hp_pct}%)"

        # v3.30.0 段位天梯：决斗积分（发起方结算）
        final_log += await self._record_ladder(user_id, result['winner'], duel=True)
        # v3.49.0 周报记录
        try:
            import time as _t
            wk = _t.strftime('%G-W%V')
            if result['winner'] == user_id:
                await self.db.ext.syscfg_adjust_number(f"weekly_duel_win_{user_id}_{wk}", 1)
            elif result['winner'] and result['winner'] != "平局":
                # v3.56.0 修复：平局（winner="平局"）不再被误记入败场
                await self.db.ext.syscfg_adjust_number(f"weekly_duel_lose_{user_id}_{wk}", 1)
        except Exception:
            pass

        yield event.plain_result(final_log)

    async def handle_spar(self, event: AstrMessageEvent, target: str):
        user_id = event.get_sender_id()
        target_id = await self._get_target_id(event, target)
        if not target_id:
            yield event.plain_result("❌ 未识别到对手！请 @对方 或输入对方QQ号。\n用法：/切磋 @道友")
            return
        if user_id == target_id:
            yield event.plain_result("❌ 不能和自己切磋。")
            return

        cooldowns = await self._get_combat_cooldown(user_id)
        now = int(time.time())
        remaining_cd = SPAR_COOLDOWN - (now - cooldowns["last_spar_time"])
        if cooldowns["last_spar_time"] and remaining_cd > 0:
            yield event.plain_result(f"❌ 切磋调息中，请 {remaining_cd // 60} 分 {remaining_cd % 60} 秒后再战。")
            return

        target_player = await self.db.get_player_by_id(target_id)
        if not target_player:
            yield event.plain_result(f"❌ 对方（识别到ID: {target_id}）尚未踏入仙途，请先发送 /我要修仙。")
            return

        p1_stats = await self._prepare_combat_stats(user_id)
        p2_stats = await self._prepare_combat_stats(target_id)
        if not p1_stats or not p2_stats:
            yield event.plain_result("❌ 战斗状态准备失败，请重试。")
            return

        result = self.combat_mgr.player_vs_player(p1_stats, p2_stats, combat_type=1)
        self.last_spar_fought[user_id] = True
        
        await self.db.ext.update_player_hp_mp(user_id, p1_stats.max_hp, p1_stats.max_mp)
        await self.db.ext.update_player_hp_mp(target_id, p2_stats.max_hp, p2_stats.max_mp)
        await self._update_combat_cooldown(user_id, "spar")
        
        log_lines = result['combat_log']
        final_log = "\n".join(log_lines)
        
        # 计算真实的剩余血量百分比
        p1_hp_pct = int(result["player1_real_hp"] / p1_stats.max_hp * 100) if p1_stats.max_hp else 0
        p2_hp_pct = int(result["player2_real_hp"] / p2_stats.max_hp * 100) if p2_stats.max_hp else 0

        if result['winner'] == user_id:
            final_log += f"\n\n🏆 切磋结束，{p1_stats.name} 获胜！\n(剩余血量: {p1_hp_pct}% vs {p2_hp_pct}%)"
        elif result['winner'] == target_id:
            final_log += f"\n\n🏆 切磋结束，{p2_stats.name} 获胜！\n(剩余血量: {p1_hp_pct}% vs {p2_hp_pct}%)"
        else:
            final_log += f"\n\n🏆 切磋结束，平局！\n(剩余血量: {p1_hp_pct}% vs {p2_hp_pct}%)"

        # v3.30.0 段位天梯：切磋积分（发起方结算）
        final_log += await self._record_ladder(user_id, result['winner'], duel=False)
        # v3.49.0 周报记录
        try:
            import time as _t
            await self.db.ext.syscfg_adjust_number(f"weekly_spar_{user_id}_{_t.strftime('%G-W%V')}", 1)
        except Exception:
            pass

        yield event.plain_result(final_log)
    # ===== v3.55.0 心魔挑战 =====

    async def handle_xinmo(self, event: AstrMessageEvent):
        """/心魔挑战：以自身面板生成心魔复制体，每日 1 次，胜得修为败损修行"""
        user_id = event.get_sender_id()
        xinmo_mgr = getattr(self, "xinmo_mgr", None)
        if xinmo_mgr is None:
            yield event.plain_result("🧠 心魔挑战暂未开启。")
            return

        stats = await self._prepare_combat_stats(user_id, include_sect_tech=False)
        if not stats:
            yield event.plain_result("❌ 道友尚未踏入仙途，请先发送 /我要修仙。")
            return

        player = await self.db.get_player_by_id(user_id)
        if not player:
            yield event.plain_result("❌ 道友尚未踏入仙途，请先发送 /我要修仙。")
            return

        ok, msg = await xinmo_mgr.challenge(player, stats)
        yield event.plain_result(msg)

    async def handle_xinmo_board(self, event: AstrMessageEvent):
        """/心魔榜：全服降魔排行"""
        xinmo_mgr = getattr(self, "xinmo_mgr", None)
        if xinmo_mgr is None:
            yield event.plain_result("🧠 心魔榜暂未开启。")
            return
        player = await self.db.get_player_by_id(event.get_sender_id())
        text = await xinmo_mgr.get_board(player)
        yield event.plain_result(text)
