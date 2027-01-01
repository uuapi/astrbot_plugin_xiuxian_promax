# managers/sect_manager.py
"""
宗门系统管理器 - 处理宗门创建、管理、捐献、任务等逻辑
"""

import json
import random
import time
from typing import Tuple, Optional, Dict
from astrbot.api import logger
from ..data.data_manager import DataBase
from ..models_extended import Sect, UserStatus

__all__ = ["SectManager", "SECT_NAME_MIN_LENGTH", "SECT_NAME_MAX_LENGTH", "SECT_NAME_FORBIDDEN"]

SECT_NAME_MIN_LENGTH = 2
SECT_NAME_MAX_LENGTH = 12
SECT_NAME_FORBIDDEN = ["管理员", "系统", "官方", "GM", "admin"]

# 宗门建筑配置：消耗宗门资金升级，给全宗提供被动
SECT_BUILDINGS: Dict[str, dict] = {
    "藏经阁": {"max_level": 5, "base_cost": 5000, "desc": "全宗闭关收益+3%/级"},
    "演武场": {"max_level": 5, "base_cost": 5000, "desc": "宗门任务奖励+10%/级"},
    "炼丹房": {"max_level": 5, "base_cost": 8000, "desc": "全宗炼丹成功率+2%/级"},
}


class SectManager:
    """宗门系统管理器"""
    
    POSITIONS = {
        0: "宗主", 1: "长老", 2: "亲传弟子", 3: "内门弟子", 4: "外门弟子"
    }
    
    POSITION_PERMISSIONS = {
        0: ["manage_all", "kick", "position_change", "build", "search_skill"],
        1: ["kick_outer", "build"],
        2: ["learn_skill"],
        3: ["learn_skill"],
        4: []
    }
    
    def __init__(self, db: DataBase, config_manager=None):
        self.db = db
        self.config = config_manager.sect_config if config_manager else {}
    
    def _validate_sect_name(self, name: str) -> Tuple[bool, str]:
        """验证宗门名称"""
        if len(name) < SECT_NAME_MIN_LENGTH or len(name) > SECT_NAME_MAX_LENGTH:
            return False, f"❌ 宗门名称长度需在{SECT_NAME_MIN_LENGTH}-{SECT_NAME_MAX_LENGTH}字之间！"
        for forbidden in SECT_NAME_FORBIDDEN:
            if forbidden.lower() in name.lower():
                return False, "❌ 宗门名称包含禁用词汇！"
        return True, ""
    
    def get_buildings(self, sect: Sect) -> Dict[str, int]:
        """读取宗门建筑等级"""
        try:
            data = json.loads(sect.buildings) if getattr(sect, "buildings", None) else {}
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get_building_level(self, sect: Sect, name: str) -> int:
        return int(self.get_buildings(sect).get(name, 0))

    async def get_sect_building_bonus(self, user_id: str, name: str) -> int:
        """获取某玩家所在宗门指定建筑的等级（无宗门返回0）"""
        player = await self.db.get_player_by_id(user_id)
        if not player or player.sect_id == 0:
            return 0
        sect = await self.db.ext.get_sect_by_id(player.sect_id)
        if not sect:
            return 0
        return self.get_building_level(sect, name)

    async def show_buildings(self, user_id: str) -> Tuple[bool, str]:
        """查看宗门建筑面板"""
        player = await self.db.get_player_by_id(user_id)
        if not player or player.sect_id == 0:
            return False, "❌ 你还未加入宗门！"
        sect = await self.db.ext.get_sect_by_id(player.sect_id)
        if not sect:
            return False, "❌ 宗门信息异常！"

        levels = self.get_buildings(sect)
        lines = [
            f"🏛️ 【{sect.sect_name}】宗门建筑",
            f"宗门资金：{sect.sect_used_stone:,} 灵石",
            "━━━━━━━━━━━━━━━",
        ]
        for name, cfg in SECT_BUILDINGS.items():
            lv = levels.get(name, 0)
            next_cost = cfg["base_cost"] * (lv + 1)
            status = "满级" if lv >= cfg["max_level"] else f"升级需 {next_cost:,} 资金"
            lines.append(f"【{name}】Lv.{lv}/{cfg['max_level']} - {cfg['desc']}")
            lines.append(f"  └ {status}")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 宗主/长老发送 /升级建筑 <名称>（消耗宗门资金）")
        return True, "\n".join(lines)

    async def upgrade_building(self, operator_id: str, name: str) -> Tuple[bool, str]:
        """升级宗门建筑（宗主/长老操作，消耗宗门资金）"""
        cfg = SECT_BUILDINGS.get(name)
        if not cfg:
            listing = "\n".join(
                f"  · {n}（{c['desc']}，满级{c['max_level']}级）" for n, c in SECT_BUILDINGS.items()
            )
            return False, (
                f"❌ 未知建筑【{name}】。\n可升级的建筑：\n{listing}\n"
                "💡 用法：/升级建筑 <建筑名>"
            )

        # v3.56.0 修复：事务内重读宗门与资金并条件扣款（原实现旧快照读-改-写，
        # 并发升级可重复扣同一笔钱或整行覆盖掉别人的建筑等级）
        await self.db.begin_immediate()
        try:
            operator = await self.db.get_player_by_id(operator_id)
            if not operator or operator.sect_id == 0:
                await self.db.conn.rollback()
                return False, "❌ 你还未加入宗门！"
            if operator.sect_position not in (0, 1):
                await self.db.conn.rollback()
                return False, "❌ 只有宗主和长老才能升级建筑！"

            sect = await self.db.ext.get_sect_by_id(operator.sect_id)
            if not sect:
                await self.db.conn.rollback()
                return False, "❌ 宗门信息异常！"

            levels = self.get_buildings(sect)
            lv = levels.get(name, 0)
            if lv >= cfg["max_level"]:
                await self.db.conn.rollback()
                return False, f"❌ 【{name}】已达最高等级。"

            cost = cfg["base_cost"] * (lv + 1)
            if sect.sect_used_stone < cost:
                await self.db.conn.rollback()
                return False, f"❌ 宗门资金不足！升级【{name}】需要 {cost:,} 灵石（当前 {sect.sect_used_stone:,}），请号召成员 /宗门捐献。"

            levels[name] = lv + 1
            cursor = await self.db.conn.execute(
                "UPDATE sects SET sect_used_stone = sect_used_stone - ?, buildings = ? "
                "WHERE sect_id = ? AND sect_used_stone >= ?",
                (cost, json.dumps(levels, ensure_ascii=False), sect.sect_id, cost)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 宗门资金不足或状态已变化，请重试。"
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return True, (
            f"🏗️ 宗门建筑升级成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"【{name}】Lv.{lv} → Lv.{lv + 1}\n"
            f"效果：{cfg['desc']}\n"
            f"消耗宗门资金：{cost:,} 灵石"
        )

    async def create_sect(self, user_id: str, sect_name: str, required_stone: int = None, required_level: int = None) -> Tuple[bool, str]:
        """创建宗门"""
        if required_stone is None: required_stone = self.config.get("create_cost", 10000)
        if required_level is None: required_level = self.config.get("create_level_required", 3)
            
        valid, error = self._validate_sect_name(sect_name)
        if not valid: return False, error

        player = await self.db.get_player_by_id(user_id)
        if not player: return False, "❌ 你还未踏入修仙之路！"
        if player.sect_id != 0: return False, "❌ 你已经加入了宗门，无法创建新宗门！"
        if player.level_index < required_level: return False, f"❌ 创建宗门需要达到境界等级 {required_level}！"
        if player.gold < required_stone: return False, f"❌ 创建宗门需要 {required_stone} 灵石！"
        if await self.db.ext.get_sect_by_name(sect_name): return False, f"❌ 宗门名称『{sect_name}』已被使用！"

        # v3.56.0 修复：扣款、建宗、入宗放进同一事务（原实现扣款先提交，
        # 建宗/入宗失败则灵石白扣；并发同名创建也可同时成功）
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 你还未踏入修仙之路！"
            if fresh.sect_id != 0:
                await self.db.conn.rollback()
                return False, "❌ 你已经加入了宗门，无法创建新宗门！"
            if fresh.gold < required_stone:
                await self.db.conn.rollback()
                return False, f"❌ 创建宗门需要 {required_stone} 灵石！"
            if await self.db.ext.get_sect_by_name(sect_name):
                await self.db.conn.rollback()
                return False, f"❌ 宗门名称『{sect_name}』已被使用！"

            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ? AND sect_id = 0",
                (required_stone, user_id, required_stone)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 创建宗门需要 {required_stone} 灵石！"

            cursor = await self.db.conn.execute(
                """INSERT INTO sects (
                    sect_name, sect_owner, sect_scale, sect_used_stone, sect_fairyland,
                    sect_materials, mainbuff, secbuff, elixir_room_level, buildings
                ) VALUES (?, ?, 100, 0, 0, 100, '0', '0', 0, '{}')""",
                (sect_name, user_id)
            )
            sect_id = cursor.lastrowid
            upd = await self.db.conn.execute(
                "UPDATE players SET sect_id = ?, sect_position = 0 WHERE user_id = ? AND sect_id = 0",
                (sect_id, user_id)
            )
            if upd.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 入宗状态冲突，请重试。"

            await self.db.conn.execute(
                """INSERT INTO buff_info (
                    user_id, main_buff, sec_buff, faqi_buff, fabao_weapon,
                    armor_buff, atk_buff, blessed_spot, sub_buff
                ) SELECT ?, 0, 0, 0, 0, 0, 0, 0, 0
                WHERE NOT EXISTS (SELECT 1 FROM buff_info WHERE user_id = ?)""",
                (user_id, user_id)
            )
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.warning(f"[宗门] 创建宗门异常 uid={user_id}: {e}")
            return False, "❌ 创建宗门失败（灵石未扣除），请稍后再试。"

        return True, f"✨ 恭喜！你成功创建了宗门『{sect_name}』，成为一代宗主！"
    
    async def join_sect(self, user_id: str, sect_name: str) -> Tuple[bool, str]:
        """加入宗门（v3.56.0：事务内复核无宗门 + 条件更新，防并发重复入宗/加入已解散宗门）"""
        player = await self.db.get_player_by_id(user_id)
        if not player: return False, "❌ 你还未踏入修仙之路！"
        if player.sect_id != 0: return False, "❌ 你已经加入了宗门！请先退出当前宗门。"

        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 你还未踏入修仙之路！"
            if fresh.sect_id != 0:
                await self.db.conn.rollback()
                return False, "❌ 你已经加入了宗门！请先退出当前宗门。"
            sect = await self.db.ext.get_sect_by_name(sect_name)
            if not sect:
                await self.db.conn.rollback()
                return False, f"❌ 未找到宗门『{sect_name}』！"
            upd = await self.db.conn.execute(
                "UPDATE players SET sect_id = ?, sect_position = 4 WHERE user_id = ? AND sect_id = 0",
                (sect.sect_id, user_id)
            )
            if upd.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 你已经加入了宗门！请先退出当前宗门。"
            await self.db.conn.execute(
                """INSERT INTO buff_info (
                    user_id, main_buff, sec_buff, faqi_buff, fabao_weapon,
                    armor_buff, atk_buff, blessed_spot, sub_buff
                ) SELECT ?, 0, 0, 0, 0, 0, 0, 0, 0
                WHERE NOT EXISTS (SELECT 1 FROM buff_info WHERE user_id = ?)""",
                (user_id, user_id)
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return True, f"✨ 你成功加入了宗门『{sect_name}』，成为外门弟子！"
    
    async def leave_sect(self, user_id: str) -> Tuple[bool, str]:
        """退出宗门"""
        player = await self.db.get_player_by_id(user_id)
        if not player: return False, "❌ 你还未踏入修仙之路！"
        if player.sect_id == 0: return False, "❌ 你还未加入任何宗门！"

        # v3.56.0 修复：事务内重读并条件更新（原实现先无条件写 sect_id=0 再写字段，
        # 与传位并发时宗主可借退宗绕过"宗主不可退宗"限制）
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(user_id)
            if not fresh or fresh.sect_id == 0:
                await self.db.conn.rollback()
                return False, "❌ 你还未加入任何宗门！"
            sect = await self.db.ext.get_sect_by_id(fresh.sect_id)
            if sect and sect.sect_owner == user_id:
                await self.db.conn.rollback()
                return False, "❌ 宗主无法直接退出宗门！请先传位或解散宗门。"
            sect_name = sect.sect_name if sect else "未知宗门"
            upd = await self.db.conn.execute(
                "UPDATE players SET sect_id = 0, sect_position = 0, sect_contribution = 0 "
                "WHERE user_id = ? AND sect_id = ?",
                (user_id, fresh.sect_id)
            )
            if upd.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 宗门状态已变化，请重试。"
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        player.sect_id = 0
        player.sect_position = 0
        player.sect_contribution = 0
        return True, f"✨ 你已退出宗门『{sect_name}』！贡献度已清零。"
    
    async def donate_to_sect(self, user_id: str, stone_amount: int) -> Tuple[bool, str]:
        """宗门捐献"""
        player = await self.db.get_player_by_id(user_id)
        if not player or player.sect_id == 0: return False, "❌ 你还未加入宗门！"
        if stone_amount <= 0: return False, "❌ 捐献数量必须大于0！"

        # v3.56.0 修复：个人扣款/加贡献与宗门入账放进同一事务，任一步失败整体回滚
        # （原实现两段独立提交，宗门入账失败或中途崩溃时灵石已扣而宗门没收到）
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(user_id)
            if not fresh or fresh.sect_id == 0:
                await self.db.conn.rollback()
                return False, "❌ 你还未加入宗门！"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ?, sect_contribution = sect_contribution + ? "
                "WHERE user_id = ? AND sect_id = ? AND gold >= ?",
                (stone_amount, stone_amount, user_id, fresh.sect_id, stone_amount)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 你的灵石不足！当前拥有 {fresh.gold} 灵石。"
            sect_upd = await self.db.conn.execute(
                "UPDATE sects SET sect_used_stone = sect_used_stone + ?, sect_scale = sect_scale + ? WHERE sect_id = ?",
                (stone_amount, stone_amount * 10, fresh.sect_id)
            )
            if sect_upd.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 宗门信息异常，捐献已取消（灵石未扣除）。"
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        # v3.48.0：宗门捐献周榜（原子累加，周键自动轮转）
        try:
            import time as _time
            week = _time.strftime('%G-W%V')
            await self.db.ext.syscfg_adjust_number(f"sect_donate_week_{fresh.sect_id}_{week}", stone_amount)
            await self.db.ext.syscfg_adjust_number(f"sect_donate_user_{user_id}_{week}", stone_amount)
            # v3.49.0 周报记录
            await self.db.ext.syscfg_adjust_number(f"weekly_donate_{user_id}_{week}", stone_amount)
        except Exception:
            pass

        # 同步内存对象，供后续消息展示（按提交后最新落库结果同步）
        latest = await self.db.get_player_by_id(user_id)
        if latest:
            player.gold = latest.gold
            player.sect_contribution = latest.sect_contribution
        else:
            player.gold = max(0, int(fresh.gold or 0) - stone_amount)
            player.sect_contribution = int(fresh.sect_contribution or 0) + stone_amount
        
        return True, f"✨ 捐献成功！消耗 {stone_amount} 灵石，宗门获得 {stone_amount * 10} 建设度！\n你的宗门贡献度：{player.sect_contribution}"

    async def get_sect_info(self, user_id: str) -> Tuple[bool, str, Optional[Dict]]:
        """获取宗门信息"""
        player = await self.db.get_player_by_id(user_id)
        if not player: return False, "❌ 你还未踏入修仙之路！", None
        if player.sect_id == 0: return False, "❌ 你还未加入宗门！", None
        
        sect = await self.db.ext.get_sect_by_id(player.sect_id)
        if not sect: return False, "❌ 宗门信息异常！", None
        
        owner = await self.db.get_player_by_id(sect.sect_owner)
        owner_name = owner.user_name if owner and owner.user_name else sect.sect_owner
        members = await self.db.ext.get_sect_members(sect.sect_id)
        
        info_msg = (
            f"🏛️ 宗门信息\n━━━━━━━━━━━━━━━\n"
            f"宗门名称：{sect.sect_name}\n宗主：{owner_name}\n建设度：{sect.sect_scale}\n"
            f"宗门灵石：{sect.sect_used_stone}\n宗门资材：{sect.sect_materials}\n丹房等级：{sect.elixir_room_level}\n"
            f"成员数量：{len(members)}人\n"
            f"\n你的职位：{self.POSITIONS.get(player.sect_position, '未知')}\n你的贡献：{player.sect_contribution}"
        )
        return True, info_msg, {"sect": sect, "player_position": player.sect_position, "player_contribution": player.sect_contribution, "member_count": len(members)}
    
    async def list_all_sects(self) -> Tuple[bool, str]:
        """获取所有宗门列表"""
        sects = await self.db.ext.get_all_sects()
        if not sects: return False, "❌ 当前还没有任何宗门！"
        
        msg = "🏛️ 宗门列表\n━━━━━━━━━━━━━━━\n"
        for idx, sect in enumerate(sects[:10], 1):
            owner = await self.db.get_player_by_id(sect.sect_owner)
            owner_name = owner.user_name if owner and owner.user_name else "未知"
            members = await self.db.ext.get_sect_members(sect.sect_id)
            msg += f"{idx}. 【{sect.sect_name}】\n   宗主：{owner_name}\n   建设度：{sect.sect_scale} | 成员：{len(members)}人\n\n"
        return True, msg
    
    async def change_position(self, operator_id: str, target_id: str, new_position: int) -> Tuple[bool, str]:
        """变更宗门职位"""
        if new_position not in self.POSITIONS: return False, "❌ 无效的职位！"
        if new_position == 0: return False, "❌ 无法直接任命宗主！请使用传位功能。"

        # v3.56.0 修复：事务内重读并条件更新（防与传位/退宗/踢人并发时越权改职）
        await self.db.begin_immediate()
        try:
            operator = await self.db.get_player_by_id(operator_id)
            if not operator or operator.sect_id == 0:
                await self.db.conn.rollback()
                return False, "❌ 你还未加入宗门！"
            if operator.sect_position != 0:
                await self.db.conn.rollback()
                return False, "❌ 只有宗主才能变更职位！"

            target = await self.db.get_player_by_id(target_id)
            if not target or target.sect_id != operator.sect_id:
                await self.db.conn.rollback()
                return False, "❌ 目标用户不在你的宗门！"
            if target_id == operator_id:
                await self.db.conn.rollback()
                return False, "❌ 无法变更自己的职位！"
            upd = await self.db.conn.execute(
                "UPDATE players SET sect_position = ? WHERE user_id = ? AND sect_id = ? AND sect_position != 0",
                (new_position, target_id, operator.sect_id)
            )
            if upd.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 目标职位已变化（宗主不可被降职），请重试。"
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return True, f"✨ 已将 {target.user_name or target_id} 的职位变更为：{self.POSITIONS[new_position]}"
    
    async def transfer_ownership(self, current_owner_id: str, new_owner_id: str) -> Tuple[bool, str]:
        """宗主传位"""
        current_owner = await self.db.get_player_by_id(current_owner_id)
        if not current_owner or current_owner.sect_id == 0: return False, "❌ 你还未加入宗门！"
        if new_owner_id == current_owner_id: return False, "❌ 无法传位给自己！"

        # v3.56.0 修复：宗门归属 + 双方职位放进同一事务（原实现三次独立提交，
        # 中途失败会出现两个宗主或无人是宗主；并发传位也可能互相覆盖）
        await self.db.begin_immediate()
        try:
            cur = await self.db.get_player_by_id(current_owner_id)
            if not cur or cur.sect_id == 0:
                await self.db.conn.rollback()
                return False, "❌ 你还未加入宗门！"
            sect = await self.db.ext.get_sect_by_id(cur.sect_id)
            if not sect or sect.sect_owner != current_owner_id:
                await self.db.conn.rollback()
                return False, "❌ 你不是宗主！"
            new_owner = await self.db.get_player_by_id(new_owner_id)
            if not new_owner or new_owner.sect_id != cur.sect_id:
                await self.db.conn.rollback()
                return False, "❌ 目标用户不在你的宗门！"
            upd = await self.db.conn.execute(
                "UPDATE sects SET sect_owner = ? WHERE sect_id = ? AND sect_owner = ?",
                (new_owner_id, sect.sect_id, current_owner_id)
            )
            if upd.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 宗主状态已变化，请重试。"
            await self.db.conn.execute(
                "UPDATE players SET sect_position = 0 WHERE user_id = ? AND sect_id = ?",
                (new_owner_id, sect.sect_id)
            )
            await self.db.conn.execute(
                "UPDATE players SET sect_position = 1 WHERE user_id = ? AND sect_id = ?",
                (current_owner_id, sect.sect_id)
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        return True, f"✨ 宗主之位已传给 {new_owner.user_name or new_owner_id}！你现在是长老。"
    
    async def kick_member(self, operator_id: str, target_id: str) -> Tuple[bool, str]:
        """踢出宗门成员"""
        # v3.56.0 修复：事务内重读双方并条件更新（原实现检查与更新分离，
        # 长老可在目标刚升职/刚成为宗主后仍将其踢出）
        await self.db.begin_immediate()
        try:
            operator = await self.db.get_player_by_id(operator_id)
            if not operator or operator.sect_id == 0:
                await self.db.conn.rollback()
                return False, "❌ 你还未加入宗门！"
            if operator.sect_position not in [0, 1]:
                await self.db.conn.rollback()
                return False, "❌ 只有宗主和长老才能踢出成员！"

            target = await self.db.get_player_by_id(target_id)
            if not target or target.sect_id != operator.sect_id:
                await self.db.conn.rollback()
                return False, "❌ 目标用户不在你的宗门！"
            if target_id == operator_id:
                await self.db.conn.rollback()
                return False, "❌ 无法踢出自己！"
            if operator.sect_position == 1 and target.sect_position <= 3:
                await self.db.conn.rollback()
                return False, "❌ 长老只能踢出外门弟子！"
            if target.sect_position == 0:
                await self.db.conn.rollback()
                return False, "❌ 无法踢出宗主！"
            upd = await self.db.conn.execute(
                "UPDATE players SET sect_id = 0, sect_position = 0, sect_contribution = 0 "
                "WHERE user_id = ? AND sect_id = ? AND sect_position != 0",
                (target_id, operator.sect_id)
            )
            if upd.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 无法踢出宗主或目标状态已变化，请重试。"
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        target.sect_contribution = 0
        return True, f"✨ 已将 {target.user_name or target_id} 踢出宗门！"

    async def perform_sect_task(self, user_id: str) -> Tuple[bool, str]:
        """执行宗门任务（v3.78.0：状态校验与占位单事务原子完成）"""
        await self.db.ext.ensure_system_config_table()
        current_time = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(user_id)
            if not fresh or fresh.sect_id == 0:
                await self.db.conn.rollback()
                return False, "❌ 你还未加入宗门！"
            user_cd = await self.db.ext.get_user_cd(user_id)
            if user_cd:
                if user_cd.type == UserStatus.SECT_TASK and user_cd.scheduled_time and current_time < user_cd.scheduled_time:
                    await self.db.conn.rollback()
                    return False, f"❌ 宗门任务冷却中！还需 {(user_cd.scheduled_time - current_time)//60} 分钟。"
                if user_cd.type not in (UserStatus.IDLE, UserStatus.SECT_TASK):
                    # 状态覆盖漏洞封堵：闭关/历练/秘境/押镖中不允许接宗门任务，否则原状态及进度被覆盖丢失
                    await self.db.conn.rollback()
                    return False, f"❌ 你当前正{UserStatus.get_name(user_cd.type)}，无法接取宗门任务！"
            await self.db.conn.execute(
                "INSERT INTO user_cd (user_id, type, create_time, scheduled_time, extra_data) "
                "VALUES (?, ?, ?, ?, '{}') "
                "ON CONFLICT(user_id) DO UPDATE SET type = excluded.type, create_time = excluded.create_time, "
                "scheduled_time = excluded.scheduled_time, extra_data = '{}'",
                (user_id, UserStatus.SECT_TASK, current_time, current_time + 3600)
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return True, "✨ 你开始执行宗门任务！任务需要1小时完成，请在完成后使用 /完成宗门任务 领取奖励。"

    async def finish_sect_task(self, user_id: str) -> Tuple[bool, str]:
        """完成宗门任务（v3.78.0：状态清空/贡献/资材单事务原子结算）"""
        await self.db.begin_immediate()
        try:
            player = await self.db.get_player_by_id(user_id)
            if not player or player.sect_id == 0:
                await self.db.conn.rollback()
                return False, "❌ 你还未加入宗门！"

            user_cd = await self.db.ext.get_user_cd(user_id)
            if not user_cd:
                await self.db.conn.rollback()
                return False, "❌ 你当前不在宗门任务中！"
            if user_cd.type != UserStatus.SECT_TASK:
                # 旁路封堵：此前任何非宗门任务状态调用完成指令都会被"顺手"置为空闲，
                # 成为清除闭关/历练等状态的漏洞。现在只提示，不动状态。
                await self.db.conn.rollback()
                return False, f"❌ 你当前不在宗门任务中（当前状态：{UserStatus.get_name(user_cd.type)}）。"

            now = int(time.time())
            if user_cd.scheduled_time and now < user_cd.scheduled_time:
                await self.db.conn.rollback()
                return False, f"❌ 宗门任务尚未完成！还需 {(user_cd.scheduled_time - now)//60} 分。"

            cursor = await self.db.conn.execute(
                "UPDATE user_cd SET type = 0, create_time = ?, scheduled_time = 0, extra_data = '{}' "
                "WHERE user_id = ? AND type = ?",
                (now, user_id, UserStatus.SECT_TASK)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 你当前不在宗门任务中！"

            contribution_gain = random.randint(10, 30)

            # 演武场：宗门建筑，宗门任务奖励+10%/级
            arena_note = ""
            sect = await self.db.ext.get_sect_by_id(player.sect_id)
            if sect:
                try:
                    levels = self.get_buildings(sect)
                    arena_lv = int(levels.get("演武场", 0))
                    if arena_lv > 0:
                        contribution_gain = int(contribution_gain * (1 + 0.10 * arena_lv))
                        arena_note = f"\n🏟️ 演武场 Lv.{arena_lv} 生效：奖励+{10 * arena_lv}%"
                except Exception:
                    pass

            await self.db.conn.execute(
                "UPDATE players SET sect_contribution = sect_contribution + ? WHERE user_id = ?",
                (contribution_gain, user_id)
            )
            if sect:
                await self.db.conn.execute(
                    "UPDATE sects SET sect_materials = sect_materials + ? WHERE sect_id = ?",
                    (contribution_gain * 10, player.sect_id)
                )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        return True, f"✨ 宗门任务完成！\n获得贡献：{contribution_gain}\n宗门资材：+{contribution_gain * 10}{arena_note}"

    async def handle_owner_death(self, sect_id: int, dead_owner_id: str) -> Tuple[bool, str]:
        """处理宗主死亡，自动传位或解散宗门（v3.78.0：单事务原子完成）"""
        await self.db.begin_immediate()
        try:
            members = await self.db.ext.get_sect_members(sect_id)
            remaining = [m for m in members if m.user_id != dead_owner_id]

            if not remaining:
                await self.db.conn.execute("DELETE FROM sects WHERE sect_id = ?", (sect_id,))
                await self.db.conn.commit()
                return True, "宗门已解散"

            remaining.sort(key=lambda m: (m.sect_position, -m.sect_contribution))
            new_owner = remaining[0]

            sect = await self.db.ext.get_sect_by_id(sect_id)
            if sect:
                await self.db.conn.execute(
                    "UPDATE sects SET sect_owner = ? WHERE sect_id = ?",
                    (new_owner.user_id, sect_id)
                )
                await self.db.conn.execute(
                    "UPDATE players SET sect_position = 0 WHERE user_id = ? AND sect_id = ?",
                    (new_owner.user_id, sect_id)
                )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        return True, f"宗主之位已传给{new_owner.user_name or new_owner.user_id}"

    # ===== v6.6 宗门大比 =====
    async def start_sect_battle(self) -> Tuple[bool, str]:
        """开启宗门大比（事务内检查并写入，防并发重复开启）"""
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            is_active = await self.db.ext.get_system_config("sect_battle_active")
            if is_active == "1":
                await self.db.conn.rollback()
                return False, "❌ 宗门大比正在进行中。"
            await self.db.ext.set_system_config("sect_battle_active", "1", commit=False)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return True, "⚔️ 宗门大比正式开启！所有修士可通过 /大比切磋 @某人 争夺荣誉！"

    async def end_sect_battle(self) -> Tuple[bool, str]:
        """结束宗门大比并结算（事务内检查并写入，防并发重复结束）"""
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            is_active = await self.db.ext.get_system_config("sect_battle_active")
            if is_active != "1":
                await self.db.conn.rollback()
                return False, "❌ 当前没有进行中的大比。"
            await self.db.ext.set_system_config("sect_battle_active", "0", commit=False)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return True, "🏁 宗门大比结束！天道压制解除，全服已恢复正常状态。"


    async def get_donate_ranking(self, player) -> str:
        """/宗门捐献榜 全服宗门周捐献排行"""
        import time as _time
        week = _time.strftime('%G-W%V')
        async with self.db.conn.execute(
            "SELECT key, value FROM system_config WHERE key LIKE ?",
            (f"sect_donate_week_%_{week}",)
        ) as cursor:
            rows = await cursor.fetchall()
        entries = []
        for key, value in rows:
            sid_str = key.replace("sect_donate_week_", "").replace(f"_{week}", "")
            try:
                sid = int(sid_str)
                amt = int(value)
            except (TypeError, ValueError):
                continue
            if amt > 0:
                entries.append((sid, amt))
        entries.sort(key=lambda x: -x[1])

        lines = ["🏛️【宗门捐献周榜】", "━━━━━━━━━━━━━━━"]
        if not entries:
            lines.append("本周尚无宗门捐献——/宗门捐献 <灵石> 为宗门出力！")
        else:
            medals = ["🥇", "🥈", "🥉"]
            for i, (sid, amt) in enumerate(entries[:10], 1):
                sect = await self.db.ext.get_sect_by_id(sid)
                name = sect.sect_name if sect else f"宗门#{sid}"
                medal = medals[i - 1] if i <= 3 else f"{i}."
                lines.append(f"{medal} {name} —— 本周捐献 {amt:,} 灵石")
        # 我的贡献
        if player and player.sect_id:
            my_amt = await self.db.ext.syscfg_get_number(
                f"sect_donate_user_{player.user_id}_{week}"
            )
            my_sect = await self.db.ext.get_sect_by_id(player.sect_id)
            my_name = my_sect.sect_name if my_sect else "?"
            lines.append("━━━━━━━━━━━━━━━")
            lines.append(f"🪙 你的本周捐献：{my_amt:,} 灵石（{my_name}）")
        lines.append("💡 /宗门捐献 <灵石> 为宗门出力，灵石转化为贡献与建设度")
        return "\n".join(lines)

    async def record_battle_result(self, user_id: str, is_winner: bool = True) -> str:
        """记录大比结果，胜利者发称号，失败/平局发保底（v3.78.0：胜场/称号/贡献/积分单事务）"""
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        title_msg = ""
        await self.db.begin_immediate()
        try:
            player = await self.db.get_player_by_id(user_id)
            if not player or player.sect_id == 0:
                await self.db.conn.rollback()
                return ""

            score_key = f"sect_score_{player.sect_id}"
            if is_winner:
                # ===== 胜者逻辑 =====
                win_key = f"sect_battle_wins_{user_id}"
                await self.db.conn.execute(
                    "INSERT INTO system_config (key, value, updated_at) VALUES (?, '1', ?) "
                    "ON CONFLICT(key) DO UPDATE SET "
                    "value = CAST(CAST(system_config.value AS INTEGER) + 1 AS TEXT), updated_at = ?",
                    (win_key, now, now)
                )
                async with self.db.conn.execute(
                    "SELECT value FROM system_config WHERE key = ?", (win_key,)
                ) as cur:
                    row = await cur.fetchone()
                current_wins = int(row[0]) if row and str(row[0]).lstrip('-').isdigit() else 1

                # v3.57.2：统一走称号系统（事务内重读+落库），移除手写展示位称号与重复提示
                try:
                    from .title_hooks import TitleHooks
                    grant_msg = await TitleHooks(self.db).bump_value(player, "sect_battle_win", current_wins)
                    if grant_msg:
                        title_msg += grant_msg
                except Exception as e:
                    logger.warning(f"大比称号写入图鉴失败: {e}")

                await self.db.conn.execute(
                    "UPDATE players SET sect_contribution = sect_contribution + 100 WHERE user_id = ?",
                    (user_id,)
                )
                await self.db.conn.execute(
                    "INSERT INTO system_config (key, value, updated_at) VALUES (?, '10', ?) "
                    "ON CONFLICT(key) DO UPDATE SET "
                    "value = CAST(CAST(system_config.value AS INTEGER) + 10 AS TEXT), updated_at = ?",
                    (score_key, now, now)
                )
                await self.db.conn.commit()
                return f"\n🏅 你为大比赢得一场胜利！宗门贡献+100，宗门积分+10。{title_msg}"

            # ===== 败者/平局保底逻辑 =====
            await self.db.conn.execute(
                "UPDATE players SET sect_contribution = sect_contribution + 20 WHERE user_id = ?",
                (user_id,)
            )
            await self.db.conn.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, '2', ?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value = CAST(CAST(system_config.value AS INTEGER) + 2 AS TEXT), updated_at = ?",
                (score_key, now, now)
            )
            await self.db.conn.commit()
            return ""  # 败者不弹额外提示，避免刷屏
        except Exception:
            await self.db.conn.rollback()
            raise
