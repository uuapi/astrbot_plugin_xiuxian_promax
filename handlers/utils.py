# handlers/utils.py
# 通用工具函数和装饰器

import time
from functools import wraps
from typing import Callable, Coroutine, AsyncGenerator

from astrbot.api.event import AstrMessageEvent
from ..models import Player
from ..models_extended import UserStatus

# 指令常量
CMD_START_XIUXIAN = "我要修仙"
CMD_PLAYER_INFO = "我的信息"
CMD_START_CULTIVATION = "闭关"
CMD_END_CULTIVATION = "出关"
CMD_CHECK_IN = "签到"

# 忙碌状态下允许执行的命令白名单（只能查信息、收菜、领奖）
BUSY_STATE_ALLOWED_COMMANDS = [
    # 基础信息查看
    CMD_PLAYER_INFO, "我的信息", "我的装备", "我的灵兽", "我的洞天", "我的灵田", "我的宗门",
    "银行", "储物戒", "丹药背包", "修仙帮助", "物品信息", "黑市", "天魔状态", "世界Boss状态", "灵眼信息",
    
    # 收菜与领奖（不打架，纯收益）
    CMD_CHECK_IN, "签到", "领取利息", "洞天收取", "收获", "灵眼收取", 
    "领取任务奖励", "完成悬赏", "完成秘境探索", "完成历练", "完成宗门任务",
    
    # 榜单与状态
    "任务榜", "悬赏状态", "历练状态", "境界排行", "战力排行", "灵石排行", "宗门排行", "存款排行", "贡献排行", "传承排行",
    
    # 关闭状态（必须允许）
    CMD_END_CULTIVATION, "出关", "解卡", "提前退出",

    # 押镖专属（押镖中必须能结算/放弃自己的镖）
    "完成押镖", "放弃押镖", "押镖",

    # 社交回应（双修请求到达时对方可能正忙，必须能回应）
    "接受双修", "拒绝双修",

    # 全服事件查询（魔潮肆虐时也该能看进度）
    "魔潮状态", "抵御魔潮",
]

def player_required(func: Callable[..., Coroutine[any, any, AsyncGenerator[any, None]]]):
    """
    一个装饰器，用于需要玩家登录才能执行的指令。
    它会自动检查玩家是否存在、状态是否空闲（特定指令除外），否则将玩家对象作为参数注入。
    同时检查贷款状态，如有贷款则显示还款提示。
    """
    @wraps(func)
    async def wrapper(self, event: AstrMessageEvent, *args, **kwargs):
        # self 是 Handler 类的实例 (e.g., PlayerHandler)
        player = await self.db.get_player_by_id(event.get_sender_id())

        if not player:
            yield event.plain_result(f"道友尚未踏入仙途，请发送「{CMD_START_XIUXIAN}」开启你的旅程。")
            return

        # v3.24.0 管理员封禁检查（/仙界管理 封禁 写入 admin_ban_{uid}）
        try:
            banned = await self.db.ext.get_system_config(f"admin_ban_{player.user_id}")
            if banned == "1":
                yield event.plain_result("⛔ 你的账号已被天道封禁，如有异议请联系管理员。")
                return
        except Exception:
            pass

        # 检查贷款状态并处理逾期
        loan_warning = await _check_loan_status(self.db, player)
        if loan_warning:
            if loan_warning.get("is_dead"):
                # 玩家因逾期被追杀，删除数据
                yield event.plain_result(loan_warning["message"])
                return
        
        message_text = event.get_message_str().strip()
        
        # ===== 核心状态拦截判定 =====
        user_cd = await self.db.ext.get_user_cd(player.user_id)
        if user_cd and user_cd.type != UserStatus.IDLE:
            # 玩家处于忙碌状态（如闭关、历练、渡劫），检查命令是否在白名单中
            is_allowed = _is_command_allowed(message_text, BUSY_STATE_ALLOWED_COMMANDS)
            
            if not is_allowed:
                status_name = UserStatus.get_name(user_cd.type)
                yield event.plain_result(f"❌ 道友当前正在「{status_name}」，无法分心他顾。\n💡 可使用「我的信息」「签到」「银行」等基础指令。")
                return
        
        # 状态检查（兼容旧版 player.state 的判断）
        if player.state == "修炼中":
            is_allowed = _is_command_allowed(message_text, BUSY_STATE_ALLOWED_COMMANDS)
            if not is_allowed:
                yield event.plain_result(f"❌ 道友当前正在「{player.state}」中，无法分心他顾。\n💡 可使用「出关」「我的信息」「签到」等基础指令。")
                return

        # 将 player 对象作为第一个参数传递给原始函数
        async for result in func(self, player, event, *args, **kwargs):
            yield result
        
        # 如果有贷款警告，在指令执行完后显示
        if loan_warning and loan_warning.get("warning_message"):
            yield event.plain_result(loan_warning["warning_message"])

    return wrapper


def extract_at_target(event, arg: str = "") -> str:
    """统一 @目标 解析：At 组件 > CQ 码 > 纯数字；排除发送者与机器人自身"""
    from astrbot.api.all import At
    try:
        sender_id = str(event.get_sender_id())
    except Exception:
        sender_id = ""
    bot_ids = set()
    try:
        sid = getattr(event, "get_self_id", None)
        if callable(sid):
            v = sid()
            if v:
                bot_ids.add(str(v))
    except Exception:
        pass
    msg_obj = getattr(event, "message_obj", None)
    if msg_obj:
        for comp in (getattr(msg_obj, "message", None) or []):
            if isinstance(comp, At):
                for attr in ("qq", "target", "uin"):
                    v = getattr(comp, attr, None)
                    if v and str(v) != sender_id and str(v) not in bot_ids:
                        return str(v)
    if arg:
        import re
        cleaned = str(arg).strip()
        cq = re.search(r"\[CQ:at,qq=(\d{5,})\]", cleaned)
        if cq and cq.group(1) != sender_id and cq.group(1) not in bot_ids:
            return cq.group(1)
        c2 = cleaned.lstrip("@").strip()
        if c2.isdigit() and len(c2) >= 5 and c2 != sender_id and c2 not in bot_ids:
            return c2
    return ""


def extract_command_args(event, fallback: str = "", command=None) -> str:
    """从事件原始消息提取完整指令参数（兼容 AstrBot 普通参数只注入首个 token）。
    command 可传字符串或候选指令名列表；若原始消息不含指令名则原样返回。"""
    fb = (fallback or "").strip()
    try:
        raw = (event.get_message_str() or "").strip()
    except Exception:
        raw = ""
    if not raw:
        return fb
    raw = raw.replace("　", " ").strip().lstrip("/#!！").strip()
    if command:
        names = [command] if isinstance(command, str) else list(command)
        # 长名优先，避免短前缀误剥
        for cmd in sorted(names, key=len, reverse=True):
            if raw.startswith(cmd):
                raw = raw[len(cmd):].strip()
                break
    if not raw:
        return fb
    return raw


def _is_command_allowed(message_text: str, allowed_commands: list) -> bool:
    """检查命令是否在允许列表中（v3.56.0：改为精确匹配指令名，避免
    「储物戒」「押镖」等白名单前缀放行同前缀的其他指令）"""
    # 兼容带前缀斜杠的情况（如 /签到）
    clean_text = message_text.lstrip("/").strip()
    cmd_name = clean_text.split()[0] if clean_text else ""
    for cmd in allowed_commands:
        if cmd_name == cmd:
            return True
    return False


# v3.56.0 修复(误杀)：贷款逾期宽限期 7 天，宽限期内只催收不删号
# （与 managers/bank_manager.py 的 BankManager.GRACE_PERIOD 保持一致）
LOAN_GRACE_PERIOD = 7 * 86400


async def _check_loan_status(db, player: Player) -> dict:
    """检查玩家贷款状态"""
    try:
        loan = await db.ext.get_active_loan(player.user_id)
        if not loan:
            return None
        
        now = int(time.time())
        due_at = loan["due_at"]
        
        # 检查是否已超过宽限期（逾期宽限期内只提醒，不删号）
        if now > due_at + LOAN_GRACE_PERIOD:
            # 使用事务保护，防止并发删除
            await db.begin_immediate()
            try:
                # 重新检查贷款状态
                loan = await db.ext.get_active_loan(player.user_id)
                if not loan or loan["status"] not in ("active", "overdue"):
                    await db.conn.rollback()
                    return None
                
                if now <= loan["due_at"] + LOAN_GRACE_PERIOD:
                    await db.conn.rollback()
                    return None
                
                player_name = player.user_name or f"道友{player.user_id[:6]}"
                
                # 删除玩家（级联删除所有关联数据；事务内不再内部提交）
                await db.delete_player_cascade(player.user_id)
                
                # 标记贷款逾期（事务内挂账）
                await db.ext.mark_loan_overdue(loan["id"], commit=False)
                
                # 记录流水（事务内挂账）
                await db.ext.add_bank_transaction(
                    player.user_id, "bank_kill", 0, 0,
                    "逾期未还款，被银行追杀致死", now,
                    commit=False
                )
                
                await db.conn.commit()
                
                loan_type_name = "突破贷款" if loan["loan_type"] == "breakthrough" else "普通贷款"
                
                return {
                    "is_dead": True,
                    "message": (
                        f"💀 银行追杀令 💀\n"
                        f"━━━━━━━━━━━━━━━\n"
                        f"道友【{player_name}】因{loan_type_name}逾期未还\n"
                        f"欠款本金：{loan['principal']:,} 灵石\n"
                        f"━━━━━━━━━━━━━━━\n"
                        f"银行派出的追杀者已将你击杀！\n"
                        f"所有修为和装备化为虚无...\n"
                        f"━━━━━━━━━━━━━━━\n"
                        f"若想重新修仙，请使用「我要修仙」命令"
                    )
                }
            except Exception:
                await db.conn.rollback()
                raise
        
        # 计算剩余时间（v3.56.0：逾期但仍在宽限期时显示宽限期倒计时）
        remaining_seconds = max(0, due_at + LOAN_GRACE_PERIOD - now)
        remaining_days = remaining_seconds // 86400
        remaining_hours = (remaining_seconds % 86400) // 3600
        
        # 计算应还金额
        days_borrowed = max(1, (now - loan["borrowed_at"]) // 86400)
        interest = int(loan["principal"] * loan["interest_rate"] * days_borrowed)
        total_due = loan["principal"] + interest
        
        loan_type_name = "突破贷款" if loan["loan_type"] == "breakthrough" else "普通贷款"
        
        # 根据剩余时间设置警告等级
        if remaining_days <= 0:
            urgency = "🔴 紧急"
            time_str = f"{remaining_hours} 小时"
        elif remaining_days <= 1:
            urgency = "🟠 警告"
            time_str = f"{remaining_days} 天 {remaining_hours} 小时"
        else:
            urgency = "🟡 提醒"
            time_str = f"{remaining_days} 天"
        
        warning_message = (
            f"\n━━━━━━━━━━━━━━━\n"
            f"{urgency}【{loan_type_name}还款提醒】\n"
            f"应还金额：{total_due:,} 灵石\n"
            f"剩余时间：{time_str}（含 {LOAN_GRACE_PERIOD // 86400} 天宽限期）\n"
            f"⚠️ 宽限期满仍未还款将被银行注销修籍！\n"
            f"请使用 /还款 命令还款"
        )
        
        return {
            "is_dead": False,
            "warning_message": warning_message
        }
        
    except Exception:
        return None