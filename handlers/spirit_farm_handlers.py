# handlers/spirit_farm_handlers.py
"""灵田处理器"""
from astrbot.api.event import AstrMessageEvent
from ..data import DataBase
from ..managers.spirit_farm_manager import SpiritFarmManager
from ..models import Player
from .utils import player_required

__all__ = ["SpiritFarmHandlers"]


class SpiritFarmHandlers:
    """灵田处理器"""
    
    def __init__(self, db: DataBase, farm_mgr: SpiritFarmManager):
        self.db = db
        self.mgr = farm_mgr
        self.last_harvest_ok = {}  # user_id -> bool，收获是否真正成功
    
    @player_required
    async def handle_farm_info(self, player: Player, event: AstrMessageEvent):
        """查看灵田信息"""
        info = await self.mgr.get_farm_info(player.user_id)

        # ===== 图片卡片：成功只发图，失败/关闭降级为纯文本 =====
        try:
            from ..utils.image_generator import render_card_async, card_enabled
            card_path = None
            if card_enabled("CARD_FARM"):
                from ..managers.spirit_farm_manager import FARM_LEVELS
                import time as _time
                farm = await self.mgr.get_user_farm(player.user_id)
                if farm:
                    level_config = FARM_LEVELS.get(farm["level"], FARM_LEVELS[1])
                    now = int(_time.time())
                    rows = []
                    for i, crop in enumerate(farm["crops"][:8], 1):
                        remaining = max(0, crop["mature_time"] - now)
                        if remaining > 0:
                            status = f"还需{remaining // 3600}时{(remaining % 3600) // 60}分"
                        else:
                            status = "✅已成熟"
                        rows.append((f"{i}. {crop['name']}", status))
                    if not rows:
                        rows.append(("（空地）", "可种植"))
                    season_rows = []
                    try:
                        season = self.mgr.get_current_season()
                        season_rows.append(("当前季节", f"{season['icon']} {season['name']}"))
                    except Exception:
                        pass
                    card_path = await render_card_async(
                        "spirit",
                        f"我的灵田 Lv.{farm['level']}",
                        f"{player.user_name or '道友'} 的灵草园",
                        sections=[
                            {"name": "灵田", "rows": [
                                ("种植格数", f"{len(farm['crops'])}/{level_config['slots']}"),
                                ("土壤肥力", f"{farm.get('fertility', 100)}/100"),
                            ] + season_rows},
                            {"name": "种植中", "rows": rows},
                        ],
                        footer="/种植 <灵草名> · /收获 · /施肥 恢复肥力",
                    )
            if card_path:
                yield event.image_result(card_path)
            else:
                yield event.plain_result(info)
        except Exception:
            yield event.plain_result(info)
    
    @player_required
    async def handle_create_farm(self, player: Player, event: AstrMessageEvent):
        """开垦灵田"""
        success, msg = await self.mgr.create_farm(player)
        yield event.plain_result(msg)
    
    @player_required
    async def handle_plant(self, player: Player, event: AstrMessageEvent, herb_name: str = ""):
        """种植灵草"""
        if not herb_name.strip():
            yield event.plain_result(
                "🌱 可种植的灵草\n"
                "━━━━━━━━━━━━━━━\n"
                "灵草 - 1小时 (修为+500)\n"
                "血灵草 - 2小时 (修为+1500)\n"
                "冰心草 - 4小时 (修为+4000)\n"
                "火焰花 - 8小时 (修为+10000)\n"
                "九叶灵芝 - 24小时 (修为+30000)\n"
                "━━━━━━━━━━━━━━━\n"
                "💡 使用 /种植 <灵草名> 或 /种植 <灵草名><数量> 或 /种植 <灵草名> <数量>"
            )
            return
        
        # v3.57.2：AstrBot 只把第一个 token 绑定到 herb_name，需从完整消息文本取回数量
        import re
        raw_text = ""
        try:
            raw_text = (event.get_message_str() or "").strip()
        except Exception:
            raw_text = (getattr(event, "message_str", "") or "").strip()
        raw_text = raw_text.lstrip("/").lstrip("#").strip()
        arg_text = herb_name.strip()
        if raw_text:
            tokens = raw_text.split(None, 1)
            if len(tokens) == 2:
                # 去掉指令名（如「种植」）后的完整参数
                cmd_name = tokens[0]
                if cmd_name in ("种植", "种"):
                    arg_text = tokens[1].strip()
                elif not arg_text:
                    arg_text = tokens[1].strip()

        # 解析数量后缀：支持 灵草6 / 灵草 6 / 灵草 6 6（多 token 形式）
        match = re.match(r"(.*?)(\d+)$", arg_text)
        if match:
            name = match.group(1).strip()
            count = int(match.group(2))
            count = max(1, count)  # 至少种植1株
        else:
            parts = arg_text.split()
            if len(parts) >= 2 and parts[-1].isdigit():
                name = " ".join(parts[:-1]).strip()
                count = max(1, int(parts[-1]))
            else:
                name = arg_text
                count = 1
        
        success, msg = await self.mgr.plant_herb(player, name, count)
        yield event.plain_result(msg)
    
    @player_required
    async def handle_harvest(self, player: Player, event: AstrMessageEvent):
        """收获灵草"""
        success, msg = await self.mgr.harvest(player)
        self.last_harvest_ok[player.user_id] = bool(success)  # 供任务进度判定（按用户隔离）
        yield event.plain_result(msg)
    
    @player_required
    async def handle_upgrade_farm(self, player: Player, event: AstrMessageEvent):
        """升级灵田"""
        success, msg = await self.mgr.upgrade_farm(player)
        yield event.plain_result(msg)
