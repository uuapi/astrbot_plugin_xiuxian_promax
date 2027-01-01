# managers/impart_manager.py
"""
传承系统管理器 - 处理功法传承、切磋增加传承等逻辑
参照NoneBot2插件的xn_xiuxian_impart实现
"""

from typing import Tuple, Optional
from ..data.data_manager import DataBase
from ..models_extended import ImpartInfo

__all__ = ["ImpartManager"]

class ImpartManager:
    """传承系统管理器"""
    
    def __init__(self, db: DataBase):
        self.db = db
    
    async def get_impart_info(self, user_id: str) -> Tuple[bool, str, Optional[ImpartInfo]]:
        """获取传承信息"""
        impart_info = await self.db.ext.get_impart_info(user_id)
        if not impart_info:
            return False, "❌ 你还未开启传承系统！", None
        
        msg = f"""
✨ 传承信息
━━━━━━━━━━━━━━━

HP加成：{impart_info.impart_hp_per * 100:.1f}%
MP加成：{impart_info.impart_mp_per * 100:.1f}%
攻击加成：{impart_info.impart_atk_per * 100:.1f}%
会心加成：{impart_info.impart_know_per * 100:.1f}%
爆伤加成：{impart_info.impart_burst_per * 100:.1f}%

混合经验：{impart_info.impart_mix_exp}
        """.strip()
        
        return True, msg, impart_info

    async def update_impart(self, user_id: str, type_name: str, value: float) -> Tuple[bool, str]:
        """
        更新传承属性（通常由物品使用或事件触发）
        type_name: hp/mp/atk/know/burst
        """
        column_map = {
            "hp": "impart_hp_per",
            "mp": "impart_mp_per",
            "atk": "impart_atk_per",
            "know": "impart_know_per",
            "burst": "impart_burst_per",
        }
        column = column_map.get(type_name)
        if not column:
            return False, "❌ 未知的传承属性类型。"
        await self.db.begin_immediate()
        try:
            await self.db.conn.execute(
                "INSERT OR IGNORE INTO impart_info (user_id, impart_hp_per, impart_mp_per, impart_atk_per, "
                "impart_know_per, impart_burst_per) VALUES (?, 0.0, 0.0, 0.0, 0.0, 0.0)",
                (user_id,),
            )
            await self.db.conn.execute(
                f"UPDATE impart_info SET {column} = {column} + ? WHERE user_id = ?",
                (value, user_id),
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return True, f"✨ 你的{type_name}传承属性增加了 {value*100:.1f}%！"
