# data/database_extended.py
"""
扩展数据库操作类，包含宗门、Boss、秘境等新系统的CRUD方法
"""

import asyncio
import aiosqlite
from typing import List, Optional
from ..models_extended import (
    Sect, BuffInfo, Boss, Rift, ImpartInfo, UserCd, row_to_model
)


class DatabaseExtended:
    """数据库扩展操作类"""
    
    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn
        self._bounty_tables_ensured = False  # 避免每次查询都执行 DDL+commit 破坏外层事务
    
    # ===== 宗门系统 CRUD =====
    
    async def create_sect(self, sect: Sect):
        """创建宗门"""
        cursor = await self.conn.execute(
            """
            INSERT INTO sects (
                sect_name, sect_owner, sect_scale, sect_used_stone,
                sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sect.sect_name, sect.sect_owner, sect.sect_scale,
                sect.sect_used_stone, sect.sect_fairyland, sect.sect_materials,
                sect.mainbuff, sect.secbuff, sect.elixir_room_level
            )
        )
        await self.conn.commit()
        # 直接取 INSERT 游标的 lastrowid：commit 后再查 last_insert_rowid() 在并发下会拿到别人的行
        return cursor.lastrowid
    
    async def get_sect_by_id(self, sect_id: int) -> Optional[Sect]:
        """根据ID获取宗门信息"""
        async with self.conn.execute(
            "SELECT * FROM sects WHERE sect_id = ?",
            (sect_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return row_to_model(Sect, row)
            return None
    
    async def get_sect_by_owner(self, owner_id: str) -> Optional[Sect]:
        """根据宗主ID获取宗门信息"""
        async with self.conn.execute(
            "SELECT * FROM sects WHERE sect_owner = ?",
            (owner_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return row_to_model(Sect, row)
            return None
    
    async def get_sect_by_name(self, sect_name: str) -> Optional[Sect]:
        """根据宗门名称获取宗门信息"""
        async with self.conn.execute(
            "SELECT * FROM sects WHERE sect_name = ?",
            (sect_name,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return row_to_model(Sect, row)
            return None
    
    async def update_sect(self, sect: Sect):
        """更新宗门信息"""
        await self.conn.execute(
            """
            UPDATE sects SET
                sect_name = ?, sect_owner = ?, sect_scale = ?, sect_used_stone = ?,
                sect_fairyland = ?, sect_materials = ?, mainbuff = ?, secbuff = ?,
                elixir_room_level = ?, buildings = ?
            WHERE sect_id = ?
            """,
            (
                sect.sect_name, sect.sect_owner, sect.sect_scale,
                sect.sect_used_stone, sect.sect_fairyland, sect.sect_materials,
                sect.mainbuff, sect.secbuff, sect.elixir_room_level,
                getattr(sect, "buildings", "{}"),
                sect.sect_id
            )
        )
        await self.conn.commit()
    
    async def delete_sect(self, sect_id: int):
        """删除宗门"""
        await self.conn.execute("DELETE FROM sects WHERE sect_id = ?", (sect_id,))
        await self.conn.commit()
    
    async def get_all_sects(self) -> List[Sect]:
        """获取所有宗门"""
        async with self.conn.execute("SELECT * FROM sects ORDER BY sect_scale DESC") as cursor:
            rows = await cursor.fetchall()
            return [row_to_model(Sect, row) for row in rows]
    
    async def update_sect_materials(self, sect_id: int, materials: int, operation: int = 1):
        """更新宗门资材
        
        Args:
            sect_id: 宗门ID
            materials: 资材数量
            operation: 1=增加, 2=减少
        """
        if operation == 1:
            await self.conn.execute(
                "UPDATE sects SET sect_materials = sect_materials + ? WHERE sect_id = ?",
                (materials, sect_id)
            )
        else:
            await self.conn.execute(
                "UPDATE sects SET sect_materials = sect_materials - ? WHERE sect_id = ?",
                (materials, sect_id)
            )
        await self.conn.commit()
    
    async def donate_to_sect(self, sect_id: int, stone_num: int):
        """宗门捐献（增加灵石和建设度）"""
        await self.conn.execute(
            """
            UPDATE sects SET 
                sect_used_stone = sect_used_stone + ?,
                sect_scale = sect_scale + ?
            WHERE sect_id = ?
            """,
            (stone_num, stone_num * 10, sect_id)  # 1灵石 = 10建设度
        )
        await self.conn.commit()
    
    # ===== BuffInfo 系统 CRUD =====
    
    async def create_buff_info(self, user_id: str):
        """初始化用户的buff信息"""
        await self.conn.execute(
            """
            INSERT INTO buff_info (
                user_id, main_buff, sec_buff, faqi_buff, fabao_weapon,
                armor_buff, atk_buff, blessed_spot, sub_buff
            ) VALUES (?, 0, 0, 0, 0, 0, 0, 0, 0)
            """,
            (user_id,)
        )
        await self.conn.commit()
    
    async def get_buff_info(self, user_id: str) -> Optional[BuffInfo]:
        """获取用户buff信息"""
        async with self.conn.execute(
            "SELECT * FROM buff_info WHERE user_id = ?",
            (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return row_to_model(BuffInfo, row)
            return None
    
    async def update_buff_info(self, buff_info: BuffInfo):
        """更新用户buff信息"""
        await self.conn.execute(
            """
            UPDATE buff_info SET
                main_buff = ?, sec_buff = ?, faqi_buff = ?, fabao_weapon = ?,
                armor_buff = ?, atk_buff = ?, blessed_spot = ?, sub_buff = ?
            WHERE user_id = ?
            """,
            (
                buff_info.main_buff, buff_info.sec_buff, buff_info.faqi_buff,
                buff_info.fabao_weapon, buff_info.armor_buff, buff_info.atk_buff,
                buff_info.blessed_spot, buff_info.sub_buff, buff_info.user_id
            )
        )
        await self.conn.commit()
    
    async def update_user_main_buff(self, user_id: str, buff_id: int):
        """更新用户主修功法"""
        await self.conn.execute(
            "UPDATE buff_info SET main_buff = ? WHERE user_id = ?",
            (buff_id, user_id)
        )
        await self.conn.commit()
    
    async def update_user_sec_buff(self, user_id: str, buff_id: int):
        """更新用户辅修功法"""
        await self.conn.execute(
            "UPDATE buff_info SET sec_buff = ? WHERE user_id = ?",
            (buff_id, user_id)
        )
        await self.conn.commit()
    
    # ===== Boss 系统 CRUD =====
    
    async def create_boss(self, boss: Boss) -> int:
        """创建Boss"""
        cursor = await self.conn.execute(
            """
            INSERT INTO boss (
                boss_name, boss_level, hp, max_hp, atk, defense,
                stone_reward, create_time, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                boss.boss_name, boss.boss_level, boss.hp, boss.max_hp,
                boss.atk, boss.defense, boss.stone_reward,
                boss.create_time, boss.status
            )
        )
        await self.conn.commit()
        return cursor.lastrowid
    
    async def get_active_boss(self) -> Optional[Boss]:
        """获取当前存活的Boss"""
        async with self.conn.execute(
            "SELECT * FROM boss WHERE status = 1 ORDER BY create_time DESC LIMIT 1"
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return row_to_model(Boss, row)
            return None
    
    async def get_boss_by_id(self, boss_id: int) -> Optional[Boss]:
        """根据ID获取Boss信息"""
        async with self.conn.execute(
            "SELECT * FROM boss WHERE boss_id = ?",
            (boss_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return row_to_model(Boss, row)
            return None
    
    async def update_boss(self, boss: Boss):
        """更新Boss信息"""
        await self.conn.execute(
            """
            UPDATE boss SET
                boss_name = ?, boss_level = ?, hp = ?, max_hp = ?, atk = ?,
                defense = ?, stone_reward = ?, status = ?
            WHERE boss_id = ?
            """,
            (
                boss.boss_name, boss.boss_level, boss.hp, boss.max_hp,
                boss.atk, boss.defense, boss.stone_reward, boss.status,
                boss.boss_id
            )
        )
        await self.conn.commit()
    
    async def defeat_boss(self, boss_id: int):
        """标记Boss为已击败"""
        await self.conn.execute(
            "UPDATE boss SET status = 0 WHERE boss_id = ?",
            (boss_id,)
        )
        await self.conn.commit()
    
    # ===== 秘境系统 CRUD =====
    
    async def create_rift(self, rift: Rift) -> int:
        """创建秘境"""
        cursor = await self.conn.execute(
            """
            INSERT INTO rifts (
                rift_name, rift_level, required_level, rewards
            ) VALUES (?, ?, ?, ?)
            """,
            (rift.rift_name, rift.rift_level, rift.required_level, rift.rewards)
        )
        await self.conn.commit()
        return cursor.lastrowid

    async def get_rift_by_id(self, rift_id: int) -> Optional[Rift]:
        """根据ID获取秘境信息"""
        async with self.conn.execute(
            "SELECT * FROM rifts WHERE rift_id = ?",
            (rift_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return row_to_model(Rift, row)
            return None
    
    async def get_all_rifts(self) -> List[Rift]:
        """获取所有秘境"""
        async with self.conn.execute(
            "SELECT * FROM rifts ORDER BY rift_level ASC"
        ) as cursor:
            rows = await cursor.fetchall()
            return [row_to_model(Rift, row) for row in rows]
    
    # ===== 传承系统 CRUD =====
    
    async def create_impart_info(self, user_id: str):
        """初始化用户传承信息"""
        await self.conn.execute(
            """
            INSERT INTO impart_info (
                user_id, impart_hp_per, impart_mp_per, impart_atk_per,
                impart_know_per, impart_burst_per
            ) VALUES (?, 0.0, 0.0, 0.0, 0.0, 0.0)
            """,
            (user_id,)
        )
        await self.conn.commit()
    
    async def get_impart_info(self, user_id: str) -> Optional[ImpartInfo]:
        """获取用户传承信息"""
        async with self.conn.execute(
            "SELECT * FROM impart_info WHERE user_id = ?",
            (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return row_to_model(ImpartInfo, row)
            return None
    
    async def update_impart_info(self, impart: ImpartInfo):
        """更新用户传承信息"""
        await self.conn.execute(
            """
            UPDATE impart_info SET
                impart_hp_per = ?, impart_mp_per = ?, impart_atk_per = ?,
                impart_know_per = ?, impart_burst_per = ?
            WHERE user_id = ?
            """,
            (
                impart.impart_hp_per, impart.impart_mp_per, impart.impart_atk_per,
                impart.impart_know_per, impart.impart_burst_per, impart.user_id
            )
        )
        await self.conn.commit()
    
    # ===== 用户CD系统 CRUD =====
    
    async def create_user_cd(self, user_id: str):
        """初始化用户CD信息（防呆版）"""
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO user_cd (user_id, type, create_time, scheduled_time, extra_data) 
            VALUES (?, 0, 0, 0, '{}')
            """,
            (user_id,)
        )
        await self.conn.commit()
    
    async def get_user_cd(self, user_id: str) -> Optional[UserCd]:
        """获取用户CD信息"""
        async with self.conn.execute(
            "SELECT * FROM user_cd WHERE user_id = ?",
            (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return row_to_model(UserCd, row)
            return None
    
    async def update_user_cd(self, user_cd: UserCd):
        """更新用户CD信息"""
        await self.conn.execute(
            """
            UPDATE user_cd SET
                type = ?, create_time = ?, scheduled_time = ?, extra_data = ?
            WHERE user_id = ?
            """,
            (user_cd.type, user_cd.create_time, user_cd.scheduled_time, user_cd.extra_data, user_cd.user_id)
        )
        await self.conn.commit()
    
    async def set_user_busy(self, user_id: str, busy_type: int, scheduled_time: int = 0, extra_data: dict = None):
        """设置用户忙碌状态（防呆版）"""
        import time
        import json
        extra_json = json.dumps(extra_data or {}, ensure_ascii=False)
        # 使用 UPSERT 语法，如果用户不存在则插入，存在则更新，绝对不会报 no such column
        await self.conn.execute(
            """
            INSERT INTO user_cd (user_id, type, create_time, scheduled_time, extra_data) 
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET 
                type = excluded.type,
                create_time = excluded.create_time,
                scheduled_time = excluded.scheduled_time,
                extra_data = excluded.extra_data
            """,
            (user_id, busy_type, int(time.time()), scheduled_time, extra_json)
        )
        await self.conn.commit()
    
    async def set_user_free(self, user_id: str):
        """设置用户为空闲状态"""
        await self.set_user_busy(user_id, 0, 0)

    async def claim_user_busy_if_idle(self, user_id: str, busy_type: int, scheduled_time: int = 0, extra_data: dict = None) -> bool:
        """v3.56.0：仅当用户当前空闲（或尚无记录）时原子置为忙碌。返回是否抢占成功。
        用于开始历练/进入秘境等"先查状态再置忙"的入口：原实现两步分离，并发双开时
        两个请求都通过空闲检查，后写者覆盖先写者的状态与 extra_data，导致先开始的那次
        历练/探索悬空（完成时读到的是另一次的数据）。"""
        import time
        import json
        extra_json = json.dumps(extra_data or {}, ensure_ascii=False)
        now = int(time.time())
        async with self.conn.execute(
            "SELECT type FROM user_cd WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            cursor = await self.conn.execute(
                "INSERT OR IGNORE INTO user_cd (user_id, type, create_time, scheduled_time, extra_data) "
                "VALUES (?, ?, ?, ?, ?)",
                (user_id, busy_type, now, scheduled_time, extra_json),
            )
            await self.conn.commit()
            return cursor.rowcount > 0
        cursor = await self.conn.execute(
            "UPDATE user_cd SET type = ?, create_time = ?, scheduled_time = ?, extra_data = ? "
            "WHERE user_id = ? AND type = 0",
            (busy_type, now, scheduled_time, extra_json, user_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def claim_user_free_if_type(self, user_id: str, expected_type: int, commit: bool = True) -> bool:
        """原子结算门禁（v3.25.5）：仅当当前状态为 expected_type 时置为空闲。
        用于"完成类"指令先抢占结算权再发奖，防并发双交双拿奖励。返回是否成功。
        commit=False 供调用方在显式事务内挂账（v3.88.0）。"""
        import time
        cursor = await self.conn.execute(
            """
            UPDATE user_cd
            SET type = 0, create_time = ?, scheduled_time = 0, extra_data = '{}'
            WHERE user_id = ? AND type = ?
            """,
            (int(time.time()), user_id, expected_type)
        )
        if commit:
            await self.conn.commit()
        return cursor.rowcount > 0
    
    # ===== Player扩展字段更新方法 =====
    
    async def update_player_hp_mp(self, user_id: str, hp: int, mp: int):
        """更新玩家HP和MP"""
        await self.conn.execute(
            "UPDATE players SET hp = ?, mp = ? WHERE user_id = ?",
            (hp, mp, user_id)
        )
        await self.conn.commit()
    
    async def update_player_sect_info(self, user_id: str, sect_id: int, sect_position: int):
        """更新玩家宗门信息"""
        await self.conn.execute(
            "UPDATE players SET sect_id = ?, sect_position = ? WHERE user_id = ?",
            (sect_id, sect_position, user_id)
        )
        await self.conn.commit()
    
    async def update_player_sect_contribution(self, user_id: str, contribution: int):
        """更新玩家宗门贡献度"""
        await self.conn.execute(
            "UPDATE players SET sect_contribution = ? WHERE user_id = ?",
            (contribution, user_id)
        )
        await self.conn.commit()
    
    async def increment_sect_task_count(self, user_id: str, count: int = 1):
        """增加宗门任务完成次数"""
        await self.conn.execute(
            "UPDATE players SET sect_task = sect_task + ? WHERE user_id = ?",
            (count, user_id)
        )
        await self.conn.commit()
    
    async def reset_sect_tasks(self):
        """重置所有用户的宗门任务次数（定时任务）"""
        await self.conn.execute("UPDATE players SET sect_task = 0")
        await self.conn.commit()
    
    async def reset_sect_elixir_get(self):
        """重置所有用户的宗门丹药领取标记（定时任务）"""
        await self.conn.execute("UPDATE players SET sect_elixir_get = 0")
        await self.conn.commit()
    
    async def get_sect_members(self, sect_id: int) -> List:
        """获取宗门所有成员"""
        from ..models import Player
        async with self.conn.execute(
            "SELECT * FROM players WHERE sect_id = ? ORDER BY sect_position ASC, level_index DESC",
            (sect_id,)
        ) as cursor:
            rows = await cursor.fetchall()
            # 简化返回，只返回部分字段
            from dataclasses import fields
            PLAYER_FIELDS = {f.name for f in fields(Player)}
            return [Player(**{k: v for k, v in dict(row).items() if k in PLAYER_FIELDS}) for row in rows]
    
    # ===== Phase 2: 灵石银行 CRUD =====
    
    async def get_bank_account(self, user_id: str) -> Optional[dict]:
        """获取银行账户信息"""
        async with self.conn.execute(
            "SELECT balance, last_interest_time FROM bank_accounts WHERE user_id = ?",
            (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return {"balance": row[0], "last_interest_time": row[1]}
            return None
    
    async def update_bank_account(self, user_id: str, balance: int, last_interest_time: int):
        """更新或创建银行账户"""
        await self.conn.execute(
            """
            INSERT INTO bank_accounts (user_id, balance, last_interest_time)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET 
                balance = excluded.balance,
                last_interest_time = excluded.last_interest_time
            """,
            (user_id, balance, last_interest_time)
        )
        await self.conn.commit()
    
    # ===== Phase 2: 悬赏令系统 CRUD =====
    
    async def ensure_bounty_tables(self, commit: bool = True):
        """确保悬赏系统表存在（运行时检查；事务内调用不会提前 commit）"""
        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS bounty_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                bounty_id INTEGER NOT NULL,
                bounty_name TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_count INTEGER NOT NULL,
                current_progress INTEGER NOT NULL DEFAULT 0,
                rewards TEXT NOT NULL DEFAULT '{}',
                start_time INTEGER NOT NULL,
                expire_time INTEGER NOT NULL,
                status INTEGER NOT NULL DEFAULT 1
            )
        """)
        await self.conn.execute("CREATE INDEX IF NOT EXISTS idx_bounty_user ON bounty_tasks(user_id)")
        if commit:
            gate = getattr(self.conn, "_gate", None)
            in_tx = getattr(gate, "_owner", None) is asyncio.current_task()
            if not in_tx:
                await self.conn.commit()

    async def get_active_bounty(self, user_id: str) -> Optional[dict]:
        """获取用户当前进行中的悬赏任务"""
        if not self._bounty_tables_ensured:
            await self.ensure_bounty_tables(commit=False)  # 仅首次确保表存在（不破坏外层事务）
            self._bounty_tables_ensured = True
        async with self.conn.execute(
            "SELECT * FROM bounty_tasks WHERE user_id = ? AND status = 1",
            (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return dict(row)
            return None
    
    async def create_bounty(self, user_id: str, bounty_id: int, bounty_name: str, 
                           target_type: str, target_count: int, rewards: str, 
                           expire_time: int):
        """创建悬赏任务"""
        import time
        await self.conn.execute(
            """
            INSERT INTO bounty_tasks (
                user_id, bounty_id, bounty_name, target_type, 
                target_count, current_progress, rewards, 
                start_time, expire_time, status
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, 1)
            """,
            (user_id, bounty_id, bounty_name, target_type, 
             target_count, rewards, int(time.time()), expire_time)
        )
        await self.conn.commit()
    
    async def update_bounty_progress(self, user_id: str, progress: int):
        """更新悬赏任务进度"""
        await self.conn.execute(
            "UPDATE bounty_tasks SET current_progress = ? WHERE user_id = ? AND status = 1",
            (progress, user_id)
        )
        await self.conn.commit()
    
    async def complete_bounty(self, user_id: str) -> bool:
        """完成悬赏任务"""
        await self.conn.execute(
            "UPDATE bounty_tasks SET status = 2 WHERE user_id = ? AND status = 1",
            (user_id,)
        )
        await self.conn.commit()
        return True
    
    async def cancel_bounty(self, user_id: str):
        """取消悬赏任务"""
        await self.conn.execute(
            "UPDATE bounty_tasks SET status = 0 WHERE user_id = ? AND status = 1",
            (user_id,)
        )
        await self.conn.commit()
    
    # ===== 系统配置 CRUD =====
    
    async def ensure_system_config_table(self):
        """确保系统配置表存在（仅首次执行 DDL，避免隐式 commit 破坏外层事务）"""
        if getattr(self, "_system_config_ensured", False):
            return
        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS system_config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER DEFAULT 0
            )
        """)
        await self.conn.commit()
        self._system_config_ensured = True
    
    async def get_system_config(self, key: str) -> Optional[str]:
        """获取系统配置"""
        await self.ensure_system_config_table()
        async with self.conn.execute(
            "SELECT value FROM system_config WHERE key = ?",
            (key,)
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None
    
    async def set_system_config(self, key: str, value: str, commit: bool = True):
        """设置系统配置（v3.52.8：事务内调用请传 commit=False）"""
        import time
        await self.ensure_system_config_table()
        await self.conn.execute(
            """
            INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = ?, updated_at = ?
            """,
            (key, value, int(time.time()), value, int(time.time()))
        )
        if commit:
            await self.conn.commit()

    async def delete_system_config(self, key: str) -> bool:
        """删除系统配置键（v3.25.5：清理键一律 DELETE 而非置空串，
        置空串会残留行，后续 int("") 解析崩溃）"""
        await self.ensure_system_config_table()
        cursor = await self.conn.execute("DELETE FROM system_config WHERE key = ?", (key,))
        await self.conn.commit()
        return cursor.rowcount > 0

    # ===== v3.23.0 原子 system_config 设施（CAS / 数值键 / 限次认领）=====
    # 动机：新玩法大量使用"读快照→内存改→整体覆写"，跨 await 边界存在并发窗口。
    # 以下原语让"检查+登记"成为单条 SQL，消除检查-发奖之间的竞态。

    async def syscfg_cas(self, key: str, new_value: str, expect_old: str) -> bool:
        """比较并交换：仅当 key 当前值等于 expect_old 时写入 new_value。
        expect_old 为 None 时表示"仅当 key 不存在或为空时写入"（抢占语义）。
        返回是否成功。

        v3.56.0 修复：
        - expect_old 非 None 时不再走 INSERT 兜底（key 不存在 ≠ 旧值匹配，否则
          "期望旧值非空但键缺失"会被误判为抢占成功）；
        - new_value == expect_old 时直接返回 False（无状态变迁不算抢占成功，
          防止已结算状态被重复认领）。"""
        import time
        await self.ensure_system_config_table()
        now = int(time.time())
        if expect_old is None:
            cursor = await self.conn.execute(
                """
                INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = ?, updated_at = ?
                WHERE system_config.value = '' OR system_config.value IS NULL
                """,
                (key, new_value, now, new_value, now)
            )
        else:
            if new_value == expect_old:
                return False
            cursor = await self.conn.execute(
                "UPDATE system_config SET value = ?, updated_at = ? WHERE key = ? AND value = ?",
                (new_value, now, key, expect_old)
            )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def syscfg_adjust_number(self, key: str, delta: int) -> int:
        """原子数值增减（值不存在视为 0）。返回调整后的新值。"""
        import time
        await self.ensure_system_config_table()
        now = int(time.time())
        await self.conn.execute(
            """
            INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = CAST(MAX(0, CAST(system_config.value AS INTEGER) + ?) AS TEXT),
                updated_at = ?
            """,
            (key, str(max(0, delta)), now, delta, now)
        )
        await self.conn.commit()
        async with self.conn.execute("SELECT value FROM system_config WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row and str(row[0]).lstrip('-').isdigit() else 0

    async def syscfg_spend(self, key: str, amount: int) -> bool:
        """原子扣减数值键：仅当当前值 >= amount 时扣减成功（资金/次数托管语义）"""
        import time
        await self.ensure_system_config_table()
        now = int(time.time())
        await self.conn.execute(
            "INSERT INTO system_config (key, value, updated_at) VALUES (?, '0', ?) ON CONFLICT(key) DO NOTHING",
            (key, now)
        )
        cursor = await self.conn.execute(
            """
            UPDATE system_config SET value = CAST(CAST(value AS INTEGER) - ? AS TEXT), updated_at = ?
            WHERE key = ? AND CAST(value AS INTEGER) >= ?
            """,
            (amount, now, key, amount)
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def syscfg_claim_slot(self, key: str, limit: int) -> bool:
        """原子限次认领：计数 +1，仅当计数 < limit 时成功（每日限次语义）"""
        import time
        await self.ensure_system_config_table()
        now = int(time.time())
        await self.conn.execute(
            "INSERT INTO system_config (key, value, updated_at) VALUES (?, '0', ?) ON CONFLICT(key) DO NOTHING",
            (key, now)
        )
        cursor = await self.conn.execute(
            """
            UPDATE system_config SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT), updated_at = ?
            WHERE key = ? AND CAST(value AS INTEGER) < ?
            """,
            (now, key, limit)
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def syscfg_get_number(self, key: str) -> int:
        """读取数值键（异常/缺失/非数字返回 0）"""
        try:
            raw = await self.get_system_config(key)
            return int(raw) if raw and str(raw).lstrip('-').isdigit() else 0
        except Exception:
            return 0

    async def purge_dated_config_keys(self, days: int = 8) -> int:
        """按前缀白名单清理过期日键/限购键（防日键无限膨胀，且绝不误删玩家状态键）"""
        try:
            import time as _t
            cutoff = _t.strftime("%Y%m%d", _t.localtime(_t.time() - days * 86400))
            suffix_prefixes = (
                "weather_today_", "weather_bc_", "almanac_", "almanac_bc_", "rift_affix_",
                "chronicle_bc_", "tide_auto_", "purge_done_", "stats_cmd_", "task_accept_",
                "tower_sweep_", "tower_cnt_", "xinmo_cnt_", "chukao_cnt_", "sectboss_cnt_",
                "quiz_cnt_", "mentor_cnt_", "mentored_", "marrigift_", "wheel_free_",
                "wheel_paid_", "hunt_cnt_", "wudao_", "brotherhood_daily_", "garden_tend_",
                "loan_grace_mail_", "fortune_", "team_rift_daily_",
                "sect_industry_daily_", "roguelike_daily_", "pet_breed_daily_",
                "brotherhood_raid_daily_", "tea_party_host_", "tea_party_join_",
                "sect_alliance_daily_", "sect_battle_daily_", "sect_battle_def_",
            )
            glob_clause = " OR ".join(
                "key GLOB ?" for _ in suffix_prefixes
            )
            params = [p + "*_[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]" for p in suffix_prefixes]
            cursor = await self.conn.execute(
                f"""
                DELETE FROM system_config
                WHERE ({glob_clause})
                  AND SUBSTR(key, -8) GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'
                  AND SUBSTR(key, -8) < ?
                """,
                (*params, cutoff),
            )
            n = cursor.rowcount
            # v3.25.1：月度键（_YYYYMM 后缀，如 ckms_claimed_）定向清理
            month_cutoff = _t.strftime("%Y%m", _t.localtime(_t.time() - days * 86400))
            cursor = await self.conn.execute(
                """
                DELETE FROM system_config
                WHERE key GLOB 'ckms_claimed_*'
                  AND SUBSTR(key, -6) GLOB '[0-9][0-9][0-9][0-9][0-9][0-9]'
                  AND SUBSTR(key, -6) < ?
                """,
                (month_cutoff,)
            )
            n += cursor.rowcount
            # v3.57.2：清理日期在中间的键：秘境扫荡 sweep_{uid}_{YYYYMMDD}_{rift_id}
            # 与结义同心 brotherhood_tx_{bh_id}_{YYYYMMDD}_{uid}
            try:
                async with self.conn.execute(
                    "SELECT key FROM system_config WHERE key GLOB 'sweep_*' OR key GLOB 'brotherhood_tx_*'"
                ) as cur:
                    mid_rows = await cur.fetchall()
                for (skey,) in mid_rows:
                    parts = str(skey).split("_")
                    day_part = next((p for p in parts if len(p) == 8 and p.isdigit()), "")
                    if day_part and day_part < cutoff:
                        await self.conn.execute("DELETE FROM system_config WHERE key = ?", (skey,))
                        n += 1
            except Exception:
                pass
            # v3.57.2：清理云游商人旧期限购键 wmerch_{seed}_{uid}_{idx}（seed = unix//7200）
            try:
                now_ts = _t.time()
                async with self.conn.execute(
                    "SELECT key FROM system_config WHERE key GLOB 'wmerch_*'"
                ) as cur:
                    wm_rows = await cur.fetchall()
                for (wkey,) in wm_rows:
                    parts = str(wkey).split("_")
                    if len(parts) >= 4 and parts[1].isdigit():
                        if int(parts[1]) * 7200 < now_ts - max(days, 1) * 86400:
                            await self.conn.execute("DELETE FROM system_config WHERE key = ?", (wkey,))
                            n += 1
            except Exception:
                pass
            await self.conn.commit()
            return n
        except Exception as e:
            from astrbot.api import logger
            logger.warning(f"清理日键异常: {e}")
            return 0

    
    # ===== 赠予请求系统 CRUD =====
    
    async def create_pending_gift(self, receiver_id: str, sender_id: str, sender_name: str,
                                   item_name: str, count: int, expires_hours: int = 24,
                                   commit: bool = True) -> int:
        """创建赠予请求

        Args:
            receiver_id: 接收者ID
            sender_id: 发送者ID
            sender_name: 发送者名称
            item_name: 物品名称
            count: 物品数量
            expires_hours: 过期时间（小时），默认24小时
            commit: 事务内调用请传 False（v3.52.8：赠予"扣物→建单"原子化）

        Returns:
            新创建的赠予请求ID
        """
        import time
        now = int(time.time())
        expires_at = now + expires_hours * 3600
        
        cursor = await self.conn.execute(
            """
            INSERT INTO pending_gifts (
                receiver_id, sender_id, sender_name, item_name, count, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (receiver_id, sender_id, sender_name, item_name, count, now, expires_at)
        )
        if commit:
            await self.conn.commit()
        return cursor.lastrowid
    
    async def get_pending_gift(self, receiver_id: str, cleanup: bool = True) -> Optional[dict]:
        """获取接收者的待处理赠予请求（最新的一个）
        v3.25.5：新增 cleanup 开关——cleanup_expired_gifts 内部带 commit，
        在外层事务中调用会击穿事务（失败路径 rollback 已无意义，赠予物品蒸发）。
        事务内请传 cleanup=False，把过期清理挪到 BEGIN 之前执行。"""
        import time
        now = int(time.time())

        # 先清理过期的请求（仅在非事务上下文执行）
        if cleanup:
            await self.cleanup_expired_gifts()
        
        async with self.conn.execute(
            """
            SELECT id, receiver_id, sender_id, sender_name, item_name, count, created_at, expires_at
            FROM pending_gifts 
            WHERE receiver_id = ? AND expires_at > ?
            ORDER BY created_at DESC 
            LIMIT 1
            """,
            (receiver_id, now)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return {
                    "id": row[0],
                    "receiver_id": row[1],
                    "sender_id": row[2],
                    "sender_name": row[3],
                    "item_name": row[4],
                    "count": row[5],
                    "created_at": row[6],
                    "expires_at": row[7]
                }
            return None
    
    async def get_all_pending_gifts(self, receiver_id: str) -> List[dict]:
        """获取接收者的所有待处理赠予请求"""
        import time
        now = int(time.time())
        
        async with self.conn.execute(
            """
            SELECT id, receiver_id, sender_id, sender_name, item_name, count, created_at, expires_at
            FROM pending_gifts 
            WHERE receiver_id = ? AND expires_at > ?
            ORDER BY created_at DESC
            """,
            (receiver_id, now)
        ) as cursor:
            rows = await cursor.fetchall()
            return [
                {
                    "id": row[0],
                    "receiver_id": row[1],
                    "sender_id": row[2],
                    "sender_name": row[3],
                    "item_name": row[4],
                    "count": row[5],
                    "created_at": row[6],
                    "expires_at": row[7]
                }
                for row in rows
            ]
    
    async def delete_pending_gift(self, gift_id: int):
        """删除赠予请求"""
        await self.conn.execute(
            "DELETE FROM pending_gifts WHERE id = ?",
            (gift_id,)
        )
        await self.conn.commit()
    
    async def delete_pending_gift_by_receiver(self, receiver_id: str):
        """删除接收者的所有赠予请求"""
        await self.conn.execute(
            "DELETE FROM pending_gifts WHERE receiver_id = ?",
            (receiver_id,)
        )
        await self.conn.commit()
    
    async def cleanup_expired_gifts(self):
        """清理过期的赠予请求，并将物品返还给发送者（物品已从发送者储物戒扣除，直接删除会蒸发）

        v3.52.8 修复(复制窗口)：改为"先占行（DELETE rowcount=1）再返还"。
        原实现先返还后删行——返还落库与删行之间崩溃，赠予行仍可被接收，
        同一物品双方到账（复制）。占行优先后最坏情况是崩溃窗口内物品暂扣
        （无赠予行可领），绝不产生复制；并发清理/接收/拒绝也只有抢到行的一方继续。
        """
        import asyncio
        import json
        import time
        now = int(time.time())

        # v3.56.0 修复：整个清理放进单个事务（原实现每条 DELETE/UPDATE 自动提交，
        # 并发清理同一发送者的多份过期赠予时读-改-写会互相覆盖导致物品蒸发；
        # 占行后崩溃也会丢物品）
        gate = getattr(self.conn, "_gate", None)
        in_tx = getattr(gate, "_owner", None) is asyncio.current_task()
        if not in_tx:
            await self.conn.execute("BEGIN IMMEDIATE")
        try:
            async with self.conn.execute(
                """SELECT id, sender_id, item_name, count FROM pending_gifts WHERE expires_at < ?""",
                (now,)
            ) as cursor:
                expired = await cursor.fetchall()

            for gift_id, sender_id, item_name, count in expired:
                # 先占行：并发路径下只有 rowcount=1 的一方负责返还
                cursor = await self.conn.execute(
                    "DELETE FROM pending_gifts WHERE id = ? AND expires_at < ?",
                    (gift_id, now)
                )
                if cursor.rowcount != 1:
                    continue
                async with self.conn.execute(
                    "SELECT storage_ring_items FROM players WHERE user_id = ?",
                    (sender_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                if row:
                    try:
                        items = json.loads(row[0]) if row[0] else {}
                    except (json.JSONDecodeError, TypeError):
                        items = {}
                    if not isinstance(items, dict):
                        items = {}
                    # 实际存储格式为 {物品名: int数量}；对历史 dict 条目做兼容合并，避免覆盖原有数量
                    old = items.get(item_name, 0)
                    if isinstance(old, dict):
                        old = int(old.get("count", 0))
                    items[item_name] = int(old or 0) + count
                    await self.conn.execute(
                        "UPDATE players SET storage_ring_items = ? WHERE user_id = ?",
                        (json.dumps(items, ensure_ascii=False), sender_id)
                    )
            if not in_tx:
                await self.conn.commit()
        except Exception:
            if not in_tx:
                await self.conn.rollback()
            raise
    
    # ===== Phase 3: 银行贷款系统 CRUD =====
    
    async def get_active_loan(self, user_id: str) -> Optional[dict]:
        """获取用户当前活跃的贷款"""
        async with self.conn.execute(
            """SELECT id, user_id, principal, interest_rate, borrowed_at, due_at, status, loan_type
               FROM bank_loans WHERE user_id = ? AND status IN ('active', 'overdue')
               ORDER BY id DESC LIMIT 1""",
            (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return {
                    "id": row[0],
                    "user_id": row[1],
                    "principal": row[2],
                    "interest_rate": row[3],
                    "borrowed_at": row[4],
                    "due_at": row[5],
                    "status": row[6],
                    "loan_type": row[7]
                }
            return None
    
    async def create_loan(self, user_id: str, principal: int, interest_rate: float, 
                          borrowed_at: int, due_at: int, loan_type: str = "normal") -> int:
        """创建贷款记录"""
        cursor = await self.conn.execute(
            """INSERT INTO bank_loans (user_id, principal, interest_rate, borrowed_at, due_at, status, loan_type)
               VALUES (?, ?, ?, ?, ?, 'active', ?)""",
            (user_id, principal, interest_rate, borrowed_at, due_at, loan_type)
        )
        await self.conn.commit()
        return cursor.lastrowid or 0
    
    async def close_loan(self, loan_id: int):
        """关闭贷款（标记为已还清）"""
        await self.conn.execute(
            "UPDATE bank_loans SET status = 'closed' WHERE id = ?",
            (loan_id,)
        )
        await self.conn.commit()
    
    async def mark_loan_overdue(self, loan_id: int, commit: bool = True):
        """标记贷款逾期（v3.56.0：事务内调用请传 commit=False，避免击穿外层事务）"""
        await self.conn.execute(
            "UPDATE bank_loans SET status = 'overdue' WHERE id = ?",
            (loan_id,)
        )
        if commit:
            await self.conn.commit()
    
    async def get_overdue_loans(self, current_time: int) -> List[dict]:
        """获取所有逾期贷款"""
        loans = []
        async with self.conn.execute(
            """SELECT id, user_id, principal, interest_rate, borrowed_at, due_at, loan_type
               FROM bank_loans WHERE status IN ('active', 'overdue') AND due_at < ?""",
            (current_time,)
        ) as cursor:
            async for row in cursor:
                loans.append({
                    "id": row[0],
                    "user_id": row[1],
                    "principal": row[2],
                    "interest_rate": row[3],
                    "borrowed_at": row[4],
                    "due_at": row[5],
                    "loan_type": row[6]
                })
        return loans
    
    # ===== Phase 3: 银行交易流水 CRUD =====
    
    async def add_bank_transaction(self, user_id: str, trans_type: str, amount: int, 
                                    balance_after: int, description: str, created_at: int,
                                    commit: bool = True):
        """添加银行交易流水（v3.56.0：事务内调用请传 commit=False，避免击穿外层事务）"""
        await self.conn.execute(
            """INSERT INTO bank_transactions (user_id, trans_type, amount, balance_after, description, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, trans_type, amount, balance_after, description, created_at)
        )
        if commit:
            await self.conn.commit()
    
    async def get_bank_transactions(self, user_id: str, limit: int = 20) -> List[dict]:
        """获取用户银行交易流水"""
        transactions = []
        async with self.conn.execute(
            """SELECT id, trans_type, amount, balance_after, description, created_at
               FROM bank_transactions WHERE user_id = ?
               ORDER BY created_at DESC LIMIT ?""",
            (user_id, limit)
        ) as cursor:
            async for row in cursor:
                transactions.append({
                    "id": row[0],
                    "trans_type": row[1],
                    "amount": row[2],
                    "balance_after": row[3],
                    "description": row[4],
                    "created_at": row[5]
                })
        return transactions
    
    async def get_deposit_ranking(self, limit: int = 10) -> List[dict]:
        """获取存款排行榜"""
        rankings = []
        async with self.conn.execute(
            """SELECT user_id, balance FROM bank_accounts
               WHERE balance > 0
               ORDER BY balance DESC LIMIT ?""",
            (limit,)
        ) as cursor:
            async for row in cursor:
                rankings.append({
                    "user_id": row[0],
                    "balance": row[1]
                })
        return rankings

        # ===== v6.1 日常任务 CRUD =====
    
    async def get_user_active_tasks(self, user_id: str) -> List[dict]:
        """获取用户当前进行中的任务（顺带清理已过期任务，避免占用每日接取上限）"""
        import time as _time
        await self.conn.execute(
            "UPDATE daily_tasks SET status = 3 WHERE user_id = ? AND status = 1 AND expire_time < ?",
            (user_id, int(_time.time()))
        )
        await self.conn.commit()
        async with self.conn.execute(
            "SELECT * FROM daily_tasks WHERE user_id = ? AND status = 1 AND expire_time > ? ORDER BY task_level DESC",
            (user_id, int(_time.time()))
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def create_daily_task(self, user_id: str, task_level: str, title: str, 
                                target_type: str, target_count: int, rewards_json: str, expire_time: int) -> int:
        """创建接取任务"""
        cursor = await self.conn.execute(
            """INSERT INTO daily_tasks (user_id, task_level, title, target_type, target_count, rewards_json, expire_time)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (user_id, task_level, title, target_type, target_count, rewards_json, expire_time)
        )
        await self.conn.commit()
        return cursor.lastrowid or 0

    async def add_task_progress(self, user_id: str, target_type: str, count: int = 1):
        """增加任务进度（供其他 Manager 调用的接口；过期任务不再累计进度）"""
        # 原子增量更新：并发触发同一任务时进度不会互相覆盖（读-改-写模式会丢失更新）
        import time as _time
        await self.conn.execute(
            """
            UPDATE daily_tasks
            SET current_progress = MIN(target_count, current_progress + ?),
                status = CASE WHEN current_progress + ? >= target_count THEN 2 ELSE status END
            WHERE user_id = ? AND target_type = ? AND status = 1 AND expire_time > ?
            """,
            (count, count, user_id, target_type, int(_time.time()))
        )
        await self.conn.commit()

    async def complete_daily_task(self, task_id: int, user_id: str):
        """标记任务为已领奖"""
        await self.conn.execute(
            "UPDATE daily_tasks SET status = 3 WHERE id = ? AND user_id = ? AND status = 2",
            (task_id, user_id)
        )
        await self.conn.commit()     
