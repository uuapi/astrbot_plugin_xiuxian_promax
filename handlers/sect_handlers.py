# handlers/sect_handlers.py
import time
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from ..managers.sect_manager import SectManager
from ..data.data_manager import DataBase
from ..models_extended import UserStatus
from .utils import extract_at_target, extract_command_args

class SectHandlers:
    def __init__(self, db: DataBase, sect_mgr: SectManager, config_manager=None):
        self.db = db
        self.sect_mgr = sect_mgr
        # v3.25.5 修复：EquipmentManager 需要真正的 ConfigManager（sect_mgr.config 只是 dict，
        # 传入后会因缺少 techniques_data 等属性导致装备玩家大比切磋必崩）
        self.config_manager = config_manager

    async def handle_create_sect(self, event: AstrMessageEvent, name: str):
        """创建宗门"""
        user_id = event.get_sender_id()
        user_cd = await self.db.ext.get_user_cd(user_id)
        if user_cd and user_cd.type != UserStatus.IDLE:
            current_status = UserStatus.get_name(user_cd.type)
            yield event.plain_result(f"❌ 你当前正{current_status}，无法进行此操作！")
            return
        success, msg = await self.sect_mgr.create_sect(user_id, name)
        yield event.plain_result(msg)

    async def handle_join_sect(self, event: AstrMessageEvent, name: str):
        """加入宗门"""
        user_id = event.get_sender_id()
        user_cd = await self.db.ext.get_user_cd(user_id)
        if user_cd and user_cd.type != UserStatus.IDLE:
            current_status = UserStatus.get_name(user_cd.type)
            yield event.plain_result(f"❌ 你当前正{current_status}，无法进行此操作！")
            return
        success, msg = await self.sect_mgr.join_sect(user_id, name)
        yield event.plain_result(msg)
    
    async def handle_leave_sect(self, event: AstrMessageEvent):
        """退出宗门"""
        user_id = event.get_sender_id()
        user_cd = await self.db.ext.get_user_cd(user_id)
        if user_cd and user_cd.type != UserStatus.IDLE:
            current_status = UserStatus.get_name(user_cd.type)
            yield event.plain_result(f"❌ 你当前正{current_status}，无法进行此操作！")
            return
        success, msg = await self.sect_mgr.leave_sect(user_id)
        yield event.plain_result(msg)

    async def handle_my_sect(self, event: AstrMessageEvent):
        """我的宗门"""
        user_id = event.get_sender_id()
        success, msg, info = await self.sect_mgr.get_sect_info(user_id)

        # ===== v3.52.5 图片卡片：成功且开关开启时优先发卡，失败/关闭降级文本 =====
        card_path = None
        if success and info:
            try:
                from ..utils.image_generator import render_card_async, card_enabled
                if card_enabled("CARD_SECT"):
                    sect = info["sect"]
                    owner = await self.db.get_player_by_id(sect.sect_owner)
                    owner_name = (owner.user_name if owner and owner.user_name else str(sect.sect_owner))
                    positions = self.sect_mgr.POSITIONS
                    card_path = await render_card_async(
                        "sect",
                        f"【{sect.sect_name}】",
                        f"宗门 ID: {sect.sect_id}",
                        sections=[
                            {"name": "宗门概况", "rows": [
                                ("宗主", owner_name),
                                ("成员数量", f"{info['member_count']}人"),
                                ("建设度", f"{sect.sect_scale:,}"),
                            ]},
                            {"name": "宗门资源", "rows": [
                                ("宗门灵石", f"{sect.sect_used_stone:,}"),
                                ("宗门资材", f"{sect.sect_materials:,}"),
                                ("丹房等级", f"Lv.{sect.elixir_room_level}"),
                            ]},
                            {"name": "我的身份", "rows": [
                                ("职位", positions.get(info["player_position"], "未知")),
                                ("我的贡献", f"{info['player_contribution']:,}"),
                            ]},
                        ],
                        footer="模拟修仙 · /宗门捐献 提升建设度",
                    )
            except Exception as e:
                from astrbot.api import logger
                logger.warning(f"我的宗门卡片生成失败（已降级为文本）: {e}")
                card_path = None

        if card_path:
            yield event.image_result(card_path)
        else:
            yield event.plain_result(msg)
    
    async def handle_sect_list(self, event: AstrMessageEvent):
        """宗门列表"""
        success, msg = await self.sect_mgr.list_all_sects()
        yield event.plain_result(msg)
    
    async def handle_donate(self, event: AstrMessageEvent, amount: int):
        """宗门捐献"""
        user_id = event.get_sender_id()
        user_cd = await self.db.ext.get_user_cd(user_id)
        if user_cd and user_cd.type != UserStatus.IDLE:
            current_status = UserStatus.get_name(user_cd.type)
            yield event.plain_result(f"❌ 你当前正{current_status}，无法进行此操作！")
            return
        success, msg = await self.sect_mgr.donate_to_sect(user_id, amount)
        yield event.plain_result(msg)
        
    async def handle_kick_member(self, event: AstrMessageEvent, target: str):
        """踢出宗门成员"""
        user_id = event.get_sender_id()
        target_id = extract_at_target(event, target)
        if not target_id and target.isdigit():
            target_id = target
        
        if not target_id:
            yield event.plain_result("❌ 请指定要踢出的成员（At或输入ID）")
            return

        success, msg = await self.sect_mgr.kick_member(user_id, target_id)
        yield event.plain_result(msg)

    async def handle_transfer(self, event: AstrMessageEvent, target: str):
        """宗主传位"""
        user_id = event.get_sender_id()
        target_id = extract_at_target(event, target)
        if not target_id and target.isdigit():
            target_id = target
        if not target_id:
            yield event.plain_result("❌ 请指定传位目标（At或输入ID）")
            return

        success, msg = await self.sect_mgr.transfer_ownership(user_id, target_id)
        yield event.plain_result(msg)

    async def handle_position_change(self, event: AstrMessageEvent, target: str, position: int):
        """职位变更"""
        user_id = event.get_sender_id()
        target_id = extract_at_target(event, target)
        if not target_id and target.isdigit():
            target_id = target
        if not target_id:
            yield event.plain_result("❌ 请指定目标（At或输入ID）")
            return

        # 职位范围校验（0宗主 1副宗主 2长老 3内门 4外门）
        if position < 0 or position > 4:
            yield event.plain_result("❌ 职位编号需为 0-4（0宗主 1副宗主 2长老 3内门 4外门）。")
            return

        success, msg = await self.sect_mgr.change_position(user_id, target_id, position)
        yield event.plain_result(msg)

    async def handle_sect_task(self, event: AstrMessageEvent):
        """执行宗门任务"""
        user_id = event.get_sender_id()
        success, msg = await self.sect_mgr.perform_sect_task(user_id)
        yield event.plain_result(msg)

    async def handle_finish_sect_task(self, event: AstrMessageEvent):
        """完成宗门任务（解决卡住的情况）"""
        user_id = event.get_sender_id()
        success, msg = await self.sect_mgr.finish_sect_task(user_id)
        yield event.plain_result(msg)

    async def handle_sect_battle(self, event: AstrMessageEvent, target: str = ""):
        """宗门大比切磋（受天道压制 + 限制次数与冷却）
        v3.98.0：次数/冷却/完整战斗属性/战果结算合并单事务，失败整体回滚。"""
        user_id = event.get_sender_id()
        await self.db.ext.ensure_system_config_table()
        is_active = await self.db.ext.get_system_config("sect_battle_active")
        if is_active != "1":
            yield event.plain_result("❌ 当前没有宗门大比活动。")
            return

        target_id = extract_at_target(event, target)
        if not target_id or target_id == user_id:
            yield event.plain_result("❌ 请使用 @某人 指定你的对手，且不能挑战自己。")
            return

        now = int(time.time())
        cooldown_key = f"sect_battle_cd_{user_id}"
        last_time_str = await self.db.ext.get_system_config(cooldown_key)
        if last_time_str and last_time_str.isdigit():
            last_time = int(last_time_str)
            if now - last_time < 300:
                remain = 300 - (now - last_time)
                yield event.plain_result(f"❌ 大比调息中，请 {remain // 60} 分 {remain % 60} 秒后再战。")
                return

        today_str = time.strftime('%Y%m%d', time.localtime(now))
        daily_key = f"sect_battle_daily_{user_id}_{today_str}"
        count = await self.db.ext.syscfg_get_number(daily_key)
        if count >= 3:
            yield event.plain_result("❌ 你今日的大比切磋次数已达上限（3次），请明日再来。")
            return

        from ..managers.combat_manager import CombatManager
        from ..managers.combat_snapshot import build_player_combat_stats

        cm = CombatManager()

        async def claim_slot(key: str, limit: int):
            await self.db.conn.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, '0', ?) "
                "ON CONFLICT(key) DO NOTHING",
                (key, now),
            )
            cursor = await self.db.conn.execute(
                "UPDATE system_config SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT), "
                "updated_at = ? WHERE key = ? AND CAST(value AS INTEGER) < ?",
                (now, key, limit),
            )
            if cursor.rowcount <= 0:
                return None
            async with self.db.conn.execute(
                "SELECT value FROM system_config WHERE key = ?", (key,)
            ) as cur:
                row = await cur.fetchone()
            return int(row[0]) if row and str(row[0]).lstrip('-').isdigit() else 0

        await self.db.begin_immediate()
        try:
            # 事务内复核冷却与次数，避免并发连发绕过限制
            last_time_str = await self.db.ext.get_system_config(cooldown_key)
            if last_time_str and last_time_str.isdigit():
                last_time = int(last_time_str)
                if now - last_time < 300:
                    remain = 300 - (now - last_time)
                    await self.db.conn.rollback()
                    yield event.plain_result(f"❌ 大比调息中，请 {remain // 60} 分 {remain % 60} 秒后再战。")
                    return

            count = await claim_slot(daily_key, 3)
            if count is None:
                await self.db.conn.rollback()
                yield event.plain_result("❌ 你今日的大比切磋次数已达上限（3次），请明日再来。")
                return
            await self.db.ext.set_system_config(cooldown_key, str(now), commit=False)

            p1 = await self.db.get_player_by_id(user_id)
            p2 = await self.db.get_player_by_id(target_id)
            if not p1 or not p2:
                await self.db.conn.rollback()
                yield event.plain_result("❌ 双方都必须是已踏入仙途的修士。")
                return

            # v3.98.0：统一完整战斗属性口径（传承/装备固定攻防/功法特效/称号/套装/灵兽/配置五行/宗门玄壁阵）
            p1_stats = await build_player_combat_stats(
                self.db, p1, cm, self.config_manager, include_sect_defense=True
            )
            p2_stats = await build_player_combat_stats(
                self.db, p2, cm, self.config_manager, include_sect_defense=True
            )

            # ===== v6.16 盲选换职业（大比特色）：发起者可带参数盲选职业，战斗以所选职业倍率计算 =====
            CLASS_MULT = {"剑修": 1.5, "魔修": 1.3, "佛修": 0.6}
            note_msg = ""
            _full_args = extract_command_args(event, target, "大比切磋")
            _tokens = _full_args.split()
            picked = _tokens[-1] if _tokens and _tokens[-1] in ("剑修", "剑", "魔修", "魔", "佛修", "佛") else (target or "").strip()
            if picked in ("剑修", "剑", "魔修", "魔", "佛修", "佛"):
                picked = {"剑": "剑修", "魔": "魔修", "佛": "佛修"}.get(picked, picked)
                base1 = cm.calculate_atk(p1_stats.exp, 0, 0, 0, 0, "灵修")
                base2 = cm.calculate_atk(p2_stats.exp, 0, 0, 0, 0, "灵修")
                p1_stats.atk = int(base1 * CLASS_MULT.get(picked, 1.0)) + 300
                p2_stats.atk = int(base2 * 1.0) + 300  # 防守方不盲选，保持常倍
                note_msg = f"\n🎯 你盲选了【{picked}】出战！（对方不知情，攻击倍率已按 {picked} 计算）"

            result = cm.player_vs_player_balanced(p1_stats, p2_stats)
            log = "\n".join(result['combat_log'])
            if note_msg:
                log = note_msg + "\n\n" + log

            if result["winner"] == user_id:
                extra_msg = await self.sect_mgr._apply_battle_result_in_tx(user_id, is_winner=True, now=now)
                await self.sect_mgr._apply_battle_result_in_tx(target_id, is_winner=False, now=now)
                reply = f"{log}\n\n🏆 你赢下了这场大比！{extra_msg}\n(今日剩余次数：{3 - count})"
            elif result["winner"] == target_id:
                def_key = f"sect_battle_def_{target_id}_{today_str}"
                if await claim_slot(def_key, 3) is not None:
                    extra_msg = await self.sect_mgr._apply_battle_result_in_tx(target_id, is_winner=True, now=now)
                else:
                    extra_msg = "\n（对方今日防守奖励已达上限）"
                await self.sect_mgr._apply_battle_result_in_tx(user_id, is_winner=False, now=now)
                reply = f"{log}\n\n💀 你输掉了这场大比...对方获得了荣誉。{extra_msg}\n(今日剩余次数：{3 - count})"
            else:
                await self.sect_mgr._apply_battle_result_in_tx(user_id, is_winner=False, now=now)
                await self.sect_mgr._apply_battle_result_in_tx(target_id, is_winner=False, now=now)
                reply = f"{log}\n\n⚖️ 平局！双方各获得一份参与奖。\n(今日剩余次数：{3 - count})"

            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.warning(f"[宗门大比] 切磋结算异常，已回滚次数与冷却: {e}")
            yield event.plain_result("❌ 大比切磋失败，本次次数与冷却未扣除，请稍后再试。")
            return

        yield event.plain_result(reply)