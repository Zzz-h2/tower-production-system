"""
database.py — 塔筒生产进度管控系统数据库模块
MySQL (PyMySQL) 数据库初始化、连接管理、基础 CRUD 操作

Author: Senior Developer
Date: 2026-08-03
Updated: 2026-08-XX (SQLite → MySQL 迁移)
"""

import logging
import os
from datetime import date, datetime
from typing import Optional, Any

import pymysql
import pymysql.cursors

from backend.app.core.config import MYSQL_CONFIG, INDEPENDENT_PROCESS_NAMES, SCHEDULE_PROCESS_NAMES
from backend.app.core.timeutil import business_now

logger = logging.getLogger(__name__)

# MySQL schema 文件路径（SQLite → MySQL 迁移后使用）
MYSQL_SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'db_schema_mysql.sql')

# v7.2 排产工序白名单区间：排产导入写入的行满足 process_order = SCHEDULE_PROCESS_NAMES.index(name)+1，
# 即 1..len(SCHEDULE_PROCESS_NAMES)（当前 11）。
# ⚠️ 判定「有没有排产计划」必须用这个区间，**不能**用「非独立工序（NOT IN 90,91）」：
#    「手动完成」占位行（process_order=99, process_name='附件安装'）也满足「非独立工序」，
#    会把只做过手动完成、从未导过排产的项目误判为「已上传排产」（假阳性）。
SCHEDULE_ORDER_MIN = 1
SCHEDULE_ORDER_MAX = len(SCHEDULE_PROCESS_NAMES)

# 「手动完成」占位行的 process_order（与 backend/app/core/db.py 同源）：
# 提前完工但无排产计划的项目用该行补录产出，process_name 仍是「附件安装」，
# 必须靠 process_order 与排产工序（1..11）、独立工序（90/91）区分。
MANUAL_COMPLETE_ORDER = 99

# 「完成」判定工序（2026-11 由「附件安装」改为「具备验收」）。
# ⚠️ 这里是 SQL 层的镜像定义：database.py 位于下层，不能反向 import backend 包，
#    因此与 backend/app/core/config.py 的 COMPLETION_PROCESS_NAME **两处定义、值必须一致**。
#    改口径时两处同时改；上层（路由/服务）一律读 core/config 的那一份。
COMPLETION_PROCESS_NAME = "具备验收"


def _month_scope(alias: str, month: str | None, args: list,
                 with_manual_order: bool = True) -> str:
    """排产归属月过滤片段（**仅用于读取**，命中时向 args 追加 1~2 个 month 参数）。

    口径（用户 2026-10-10 确认）：
      - 写入 = **按月隔离**（2026-12-03 起，见 insert_node_plans）：每个月的排产行独立存在，
        导入只替换目标月；本片段决定"读哪一个月"。
      - ``month`` 指定时保留两类行：
        ① ``plan_month = 本月``   —— 本月导入（或被本月导入覆盖）的排产计划；
        ② ``plan_month IS NULL``  —— 「未标注月」行：独立工序 90/91、历史未标注排产行，
           **以及手动完成占位行 99（按「完成时间」所在月归属）**。
      - 🔴 手动完成占位行 99 特殊处理（2026-10-10 修复「跨月展示」）：
        它的 plan_month 恒为 NULL（无排产归属月语义），若按 ② 一律放行，就会在**每个月**的
        详情页里都出现（用户反馈：手动完成的套数因项目跨月而重复展示）。
        故 99 行改为按 **plan_date（完成时间）所在月** 归属：只有完成月与查询月一致的才可见。
      - ``month`` 为 None：不加任何条件（跨月汇总视图，历史行为）。

    Args:
        alias: 表别名前缀，如 ``''`` 或 ``'pnp.'``
        month: 'YYYY-MM'；None/空 = 不限定月份
        args: 参数列表（命中时会 append 1~2 次 month）
        with_manual_order: 被查表是否有 ``process_order`` / 是否含手动完成占位行。
            排产相关表（process_node_plans）→ True（默认，追加 2 个参数）；
            ``project_process_durations``（无 process_order 列、也无需区分 99 行）→ False（追加 1 个参数）。
            ⚠️ 传 True 而表里没有 process_order 会直接 1054 Unknown column → HTTP 500。
    """
    m = str(month).strip() if month else ''
    if not m:
        return ""
    if not with_manual_order:
        args.append(m)
        return f" AND ({alias}plan_month <=> %s OR {alias}plan_month IS NULL)"
    args.extend([m, m])
    return (
        f" AND ({alias}plan_month <=> %s"
        f" OR ({alias}plan_month IS NULL"
        f"     AND ({alias}process_order <> {MANUAL_COMPLETE_ORDER}"
        f"          OR {alias}plan_date IS NULL"
        f"          OR DATE_FORMAT({alias}plan_date, '%%Y-%%m') = %s)))"
    )


def get_connection() -> pymysql.Connection:
    """获取 MySQL 数据库连接（**池化**，close() 即归还），自动开启外键约束。

    2026-10 性能优化：原先每次调用都 ``pymysql.connect()`` 新建 TCP 连接（云上走公网，
    单次建连 30~80ms），一个请求内 5~11 次建连是卡顿主因。现改为从
    ``backend.app.core.db_pool`` 的连接池取连接：

    * ``autocommit=False``，与改造前**默认语义完全一致**：写操作必须显式 ``commit()``；
      归还到池时会自动 ``ROLLBACK`` 掉未提交事务（等价于改造前「关连接丢弃未提交内容」）。
    * 原「每次建连后 SET FOREIGN_KEY_CHECKS=1」改为物理连接初始化参数
      （``init_command``），语义不变、且不再每次取连接都多一次往返。
    * 调用方无需修改：``conn = get_connection() ... try/finally: conn.close()`` 照旧，
      ``close()`` 的语义从「真关闭」变成「归还连接」。

    Returns:
        PooledDedicatedDBConnection: 与 ``pymysql.Connection`` 接口兼容的池化连接。
    """
    from backend.app.core.db_pool import get_connection as _pooled_get_connection
    return _pooled_get_connection(autocommit=False)


def _execute_script(conn: pymysql.Connection, script: str) -> None:
    """按分号拆分 SQL 脚本逐条执行（替代 SQLite 驱动的一次性整脚本执行）。

    MySQL 驱动不支持一次执行多语句脚本；此处先剔除纯注释行，
    再按分号拆分逐条执行。保留换行以便行内 `-- ` 注释正常结束。
    """
    cursor = conn.cursor()
    try:
        for statement in script.split(';'):
            lines = [ln for ln in statement.splitlines()
                     if not ln.strip().startswith('--')]
            stmt = '\n'.join(lines).strip()
            if stmt:
                cursor.execute(stmt)
    finally:
        cursor.close()


def init_database() -> None:
    """初始化数据库：读取 MySQL schema 文件建表；表已存在则跳过。"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) AS cnt FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = 'projects'"
        )
        if cursor.fetchone()['cnt'] == 0:
            if not os.path.exists(MYSQL_SCHEMA_PATH):
                raise FileNotFoundError(f"Schema file not found: {MYSQL_SCHEMA_PATH}")
            with open(MYSQL_SCHEMA_PATH, 'r', encoding='utf-8') as f:
                schema_sql = f.read()
            _execute_script(conn, schema_sql)
            conn.commit()
            logger.info("[DB] Database initialized: %s", MYSQL_CONFIG['database'])
        else:
            logger.info("[DB] Database already exists: %s", MYSQL_CONFIG['database'])
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


# ============================================================
# 项目 CRUD 操作
# ============================================================

def insert_project(data: dict) -> int:
    """插入新项目，返回项目ID"""
    conn = get_connection()
    try:
        now = business_now().strftime('%Y-%m-%d %H:%M:%S')
        with conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO projects 
                    (project_name, factory_name, last_month_output, monthly_plan,
                     contract_count,
                     delivery_person, plan_start_date, plan_end_date,
                     created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                data['project_name'],
                data['factory_name'],
                data.get('last_month_output', 0),
                data['monthly_plan'],
                data.get('contract_count'),
                data['delivery_person'],
                data.get('plan_start_date'),
                data.get('plan_end_date'),
                now, now
            ))
            conn.commit()
            return cursor.lastrowid
    finally:
        conn.close()


def upsert_project(data: dict, mapped_fields: Optional[set] = None) -> tuple[int, bool]:
    """
    插入或更新项目（以 项目名称+钢塔厂家+交付负责人+机型 四字段为唯一键）。
    返回 (project_id, is_new)。

    Args:
        data: 解析后的项目行数据
        mapped_fields: 本次 Excel **已映射**到系统的字段名集合（调度令导入传入）。
                       仅用于 UPDATE 分支的覆盖保护：未映射的列不参与 UPDATE，
                       避免跨月重复导入时把历史月份口径冲掉。
                       传 None 时退化为「值为非 None 才算提供」。
    """
    conn = get_connection()
    try:
        now = business_now().strftime('%Y-%m-%d %H:%M:%S')
        machine_type = data.get('machine_type', '') or ''
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id FROM projects 
                WHERE project_name = %s AND factory_name = %s
                  AND delivery_person = %s AND machine_type = %s
            """, (data['project_name'], data['factory_name'],
                  data['delivery_person'], machine_type))
            existing = cursor.fetchone()

            if existing:
                # 更新已有项目（四字段唯一键不变，机型不更新）
                #
                # ★ 覆盖保护（跨月重复导入）：只更新本次 Excel **真正提供**（已映射到）的字段，
                #   未提供的列保持原值。否则「8 月导入过的项目在 10 月再次导入」时，
                #   会把 projects.monthly_plan / last_month_output 直接冲掉，历史月份口径不可回溯。
                #   mapped_fields 由调用方（调度令导入）传入 = 本次 Excel 实际映射到的字段集合；
                #   未传时退化为「值为非 None 才算提供」。
                mapped = mapped_fields if mapped_fields is not None else data.get('_mapped_fields')

                def _provided(field: str) -> bool:
                    if mapped is not None:
                        return field in mapped
                    return data.get(field) is not None

                sets, vals = [], []

                if _provided('last_month_output'):
                    sets.append("last_month_output = %s")
                    vals.append(int(data.get('last_month_output') or 0))
                if _provided('monthly_plan'):
                    mp = int(data.get('monthly_plan') or 0)
                    sets.append("monthly_plan = %s")
                    vals.append(mp)
                    # monthly_total_plan 无独立 Excel 列（历史遗留字段），与 monthly_plan 同步
                    sets.append("monthly_total_plan = %s")
                    vals.append(data.get('monthly_total_plan', mp))
                if _provided('contract_count'):
                    sets.append("contract_count = %s")
                    vals.append(data.get('contract_count'))
                if _provided('plan_start_date'):
                    sets.append("plan_start_date = %s")
                    vals.append(data.get('plan_start_date'))
                if _provided('plan_end_date'):
                    sets.append("plan_end_date = %s")
                    vals.append(data.get('plan_end_date'))
                if _provided('big_area_person'):
                    sets.append("big_area_person = %s")
                    vals.append(str(data.get('big_area_person') or '').strip())

                sets.append("updated_at = %s")
                vals.append(now)
                vals.append(existing['id'])

                cursor.execute(
                    f"UPDATE projects SET {', '.join(sets)} WHERE id = %s", tuple(vals)
                )
                conn.commit()
                return existing['id'], False
            else:
                # 插入新项目（含机型）
                cursor.execute("""
                    INSERT INTO projects 
                        (project_name, factory_name, last_month_output, monthly_plan,
                         monthly_total_plan, contract_count,
                         delivery_person, big_area_person, machine_type, plan_start_date, plan_end_date,
                         created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    data['project_name'], data['factory_name'],
                    data.get('last_month_output', 0), data['monthly_plan'],
                    data.get('monthly_total_plan', data['monthly_plan']),
                    data.get('contract_count'),
                    data['delivery_person'], data.get('big_area_person', '') or '',
                    machine_type,
                    data.get('plan_start_date'),
                    data.get('plan_end_date'), now, now
                ))
                conn.commit()
                return cursor.lastrowid, True
    finally:
        conn.close()


# 首页项目列表不做缓存：风险等级随日期实时变化，缓存会导致首页显示过期状态。
# （数据量小（项目×12工序），实时查询毫秒级，保证日期推移后首页立即同步。）
def get_all_projects(status_filter: Optional[str] = None,
                     big_area_person: Optional[str] = None) -> list[dict]:
    """获取所有项目列表（基础字段；风险/进度由 backend 基于 node_plans 实时计算覆盖）。

    big_area_person 非 None 时追加 ``AND p.big_area_person = %s``（大区行级隔离）。
    """
    conn = get_connection()
    try:
        clauses = []
        params = []
        if status_filter:
            clauses.append("p.status = %s")
            params.append(status_filter)
        if big_area_person:
            clauses.append("p.big_area_person = %s")
            params.append(big_area_person)
        where_clause = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with conn.cursor() as cursor:
            cursor.execute(f"""
                SELECT p.* FROM projects p
                {where_clause}
                ORDER BY p.updated_at DESC
            """, tuple(params))
            rows = []
            for row in cursor.fetchall():
                d = dict(row)
                d.setdefault('risk_level', 'normal')
                d.setdefault('progress_pct', 0)
                rows.append(d)
            return rows
    finally:
        conn.close()

def get_all_big_area_persons() -> list[str]:
    """获取所有项目的大区负责人（去重、非空、排序），供主页面下拉框使用。"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT DISTINCT big_area_person FROM projects
                WHERE big_area_person IS NOT NULL AND big_area_person != ''
                ORDER BY big_area_person
            """)
            return [row['big_area_person'] for row in cursor.fetchall()]
    finally:
        conn.close()


def get_project_by_id(project_id: int) -> Optional[dict]:
    """根据ID获取单个项目（基础字段；风险/进度由路由基于 node_plans 实时计算覆盖）。"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT p.* FROM projects p WHERE p.id = %s", (project_id,))
            row = cursor.fetchone()
            if row:
                d = dict(row)
                d.setdefault('risk_level', 'normal')
                d.setdefault('progress_pct', 0)
                return d
            return None
    finally:
        conn.close()

def get_duplicate_project(project_name: str, factory_name: str,
                          delivery_person: str, machine_type: str) -> Optional[dict]:
    """四字段组合查重：项目名称+钢塔厂家+交付负责人+机型 全部一致才算重复。

    Args:
        project_name: 项目名称
        factory_name: 钢塔厂家
        delivery_person: 交付负责人
        machine_type: 机型

    Returns:
        完全重复的项目记录 dict，不存在返回 None
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """SELECT id, project_name, factory_name, delivery_person, machine_type
                   FROM projects
                   WHERE project_name = %s AND factory_name = %s
                     AND delivery_person = %s AND machine_type = %s
                   LIMIT 1""",
                (project_name, factory_name, delivery_person, machine_type or ''),
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


def update_project(project_id: int, data: dict) -> None:
    """更新项目信息"""
    conn = get_connection()
    try:
        now = business_now().strftime('%Y-%m-%d %H:%M:%S')
        fields = []
        values = []
        for key in ['project_name', 'factory_name', 'last_month_output', 'monthly_plan',
                     'delivery_person', 'big_area_person', 'plan_start_date', 'plan_end_date', 
                     'risk_level', 'status', 'remarks', 'contract_count', 'machine_type']:
            if key in data:
                fields.append(f"{key} = %s")
                values.append(data[key])
        fields.append("updated_at = %s")
        values.append(now)
        values.append(project_id)

        with conn.cursor() as cursor:
            cursor.execute(f"UPDATE projects SET {', '.join(fields)} WHERE id = %s", values)
            conn.commit()
    finally:
        conn.close()


def delete_project(project_id: int) -> None:
    """删除项目（应用层级联：工序计划/实际进度/异常/月度调度令快照先删，再删项目主表；里程碑由外键 cascade 自动清理）。

    说明：三张无外键子表（node_actual_progress / node_exceptions / process_node_plans）在
    db_schema_mysql.sql 中已补充 projects(id) 的 ON DELETE CASCADE 外键；
    dispatch_records / schedule_imports 同样带 FK CASCADE（新建库）；
    此处的逐表删除是兼容「建库时尚未带外键的存量库」的兜底，两路叠加互不影响。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            # 先清子表，避免孤儿行（顺序：子→父）
            cursor.execute("DELETE FROM node_actual_progress WHERE project_id = %s", (project_id,))
            cursor.execute("DELETE FROM node_exceptions WHERE project_id = %s", (project_id,))
            cursor.execute("DELETE FROM process_node_plans WHERE project_id = %s", (project_id,))
            cursor.execute("DELETE FROM dispatch_records WHERE project_id = %s", (project_id,))
            cursor.execute("DELETE FROM schedule_imports WHERE project_id = %s", (project_id,))
            cursor.execute("DELETE FROM process_node_plans_history WHERE project_id = %s", (project_id,))
            cursor.execute("DELETE FROM project_process_durations WHERE project_id = %s", (project_id,))
            cursor.execute("DELETE FROM projects WHERE id = %s", (project_id,))
            conn.commit()
    finally:
        conn.close()


# ---------- 月度调度令快照（dispatch_records） ----------
# 语义：项目主表 projects 与月份无关（四字段唯一键跨月复用同一行），
# 「该项目在某月调度令中的计划口径」由本表按月留档，使同一项目可同时出现在多个月份列表，
# 且各月 monthly_plan / last_month_output 互不覆盖（历史月份可回溯）。

# 会写入快照的业务字段（与 dispatch_records 列一一对应）
_DISPATCH_RECORD_FIELDS = (
    "monthly_plan", "last_month_output", "monthly_total_plan", "contract_count",
    "delivery_person", "big_area_person", "factory_name", "machine_type",
)


def upsert_dispatch_record(project_id: int, plan_month: str, data: dict,
                           source_file: str = "", is_approx: int = 0) -> None:
    """写入/更新「项目 × 调度令归属月」快照（唯一键 uk_pid_month，重复导入幂等覆盖）。

    Args:
        project_id: 项目ID
        plan_month: 调度令归属月，格式 'YYYY-MM'
        data: 解析后的项目行数据（缺失字段按 None 存快照列）
        source_file: 来源调度令文件名
        is_approx: 1=历史回填近似值（原值已被后续导入覆盖）
    """
    conn = get_connection()
    try:
        cols = ["project_id", "plan_month"] + list(_DISPATCH_RECORD_FIELDS) + \
               ["source_file", "is_approx"]

        def _val(field: str):
            """取快照列值。monthly_plan / last_month_output 在表上是 NOT NULL，
            缺键或 None 时兜底为 0，避免 IntegrityError(1048) 直接 500。"""
            v = data.get(field)
            if field in ("monthly_plan", "last_month_output"):
                return int(v or 0)
            return v

        vals = [int(project_id), plan_month] + [_val(f) for f in _DISPATCH_RECORD_FIELDS] + \
               [source_file or "", int(is_approx or 0)]
        placeholders = ", ".join(["%s"] * len(cols))
        updates = ", ".join(f"{c} = VALUES({c})" for c in _DISPATCH_RECORD_FIELDS) + \
                  ", source_file = VALUES(source_file), is_approx = VALUES(is_approx), " \
                  "updated_at = NOW()"
        with conn.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO dispatch_records ({', '.join(cols)}) VALUES ({placeholders}) "
                f"ON DUPLICATE KEY UPDATE {updates}",
                tuple(vals),
            )
            conn.commit()
    finally:
        conn.close()


def get_dispatch_records(plan_month: str) -> dict[int, dict]:
    """按归属月取全部快照 → {project_id: 快照行}（列表/KPI 的月度口径覆盖源）。"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM dispatch_records WHERE plan_month = %s", (plan_month,)
            )
            return {int(r["project_id"]): dict(r) for r in cursor.fetchall()}
    finally:
        conn.close()


def get_dispatch_months() -> list[dict]:
    """返回已留档的调度令月份列表（倒序），供前端月份下拉/校验使用。"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT plan_month, COUNT(*) AS cnt FROM dispatch_records "
                "GROUP BY plan_month ORDER BY plan_month DESC"
            )
            return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


# ---------- 排产上传台账（schedule_imports） ----------
# 语义：一次排产 Excel 导入成功 = 一条「项目 × 归属月 × 负责人」台账。
# 存在的理由：排产导入是覆盖式重排，process_node_plans 只保留最后一次上传的行，
# 系统原本无处记录「哪个月传过排产」。仅凭「有没有工序行」推测会假阳性——
# 「手动完成」占位行（process_order=99）与调度令自动创建的独立工序（90/91）都不是排产上传证据。

def upsert_schedule_import(project_id: int, plan_month: str, manager: str = "",
                           row_count: int = 0, source_file: str = "") -> None:
    """写入/更新「项目 × 排产归属月 × 负责人」上传台账（唯一键 uk_pid_month_mgr，重复导入幂等覆盖）。

    Args:
        project_id: 项目ID
        plan_month: 排产归属月，格式 'YYYY-MM'
        manager: 本次导入归属负责人；空串=未区分负责人（表列为 NOT NULL DEFAULT ''，
                 用空串而非 NULL 才能让唯一键对「无负责人」项目真正生效）
        row_count: 本次导入实际写入的计划行数
        source_file: 来源排产文件名
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO schedule_imports (project_id, plan_month, manager, row_count, source_file) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE row_count = VALUES(row_count), "
                "source_file = VALUES(source_file), imported_at = NOW(), updated_at = NOW()",
                (int(project_id), plan_month, str(manager or "").strip(),
                 int(row_count or 0), source_file or ""),
            )
            conn.commit()
    finally:
        conn.close()


def get_schedule_imports(plan_month: str) -> dict[int, dict]:
    """按归属月取上传台账 → {project_id: {'managers': [...], 'row_count': int}}。

    同一项目同月可能有多位负责人各上传一次，这里按项目聚合（managers 去重保序、row_count 求和）。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT project_id, manager, row_count FROM schedule_imports "
                "WHERE plan_month = %s ORDER BY project_id, manager",
                (plan_month,),
            )
            out: dict[int, dict] = {}
            for r in cursor.fetchall():
                pid = int(r["project_id"])
                slot = out.setdefault(pid, {"managers": [], "row_count": 0})
                mgr = str(r["manager"] or "").strip()
                if mgr and mgr not in slot["managers"]:
                    slot["managers"].append(mgr)
                slot["row_count"] += int(r["row_count"] or 0)
            return out
    finally:
        conn.close()


def get_last_schedule_months() -> dict[int, str]:
    """取每个项目**最近一次**排产上传的归属月 → {project_id: 'YYYY-MM'}。

    供列表页展示「本月未上传 · 上次上传：X月」，让用户一眼看出该补哪个项目。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT project_id, MAX(plan_month) AS m FROM schedule_imports GROUP BY project_id"
            )
            return {int(r["project_id"]): str(r["m"]) for r in cursor.fetchall() if r["m"]}
    finally:
        conn.close()


def get_schedule_import_months() -> list[dict]:
    """返回已留档的排产归属月列表（倒序），供前端月份下拉/校验使用。"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT plan_month, COUNT(*) AS cnt FROM schedule_imports "
                "GROUP BY plan_month ORDER BY plan_month DESC"
            )
            return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


# ---------- 排产明细归档（process_node_plans_history） ----------
# 语义：覆盖式重排前把即将 DELETE 的排产工序行原样归档，做到「替换而非销毁」。
# 主表 process_node_plans 保持「每个项目只有一份最新排产」的单月语义——读路径零改动，
# 规避跨月行共存导致的 plan_qty 翻倍风险；历史月份明细在本表可按月回溯与恢复。

def archive_node_plans_in_scope(cursor, where_sql: str, where_args: tuple,
                                reason: str = "schedule_reimport") -> int:
    """把 WHERE 命中的 process_node_plans 行归档一份（不删除）。

    由 insert_node_plans 在 DELETE 之前调用，传入与之**完全相同的 WHERE 子句**，
    保证「归档集合 == 删除集合」，不重不漏。返回归档行数。

    注意：cursor 由调用方传入（要求与随后的 DELETE 处于同一事务），本函数不 commit。
    """
    cursor.execute(
        "INSERT INTO process_node_plans_history "
        "(id, project_id, process_name, process_order, plan_date, plan_qty, manager, plan_month, archived_reason) "
        f"SELECT id, project_id, process_name, process_order, plan_date, plan_qty, manager, plan_month, %s "
        f"FROM process_node_plans WHERE {where_sql}",
        (reason, *where_args),
    )
    return int(cursor.rowcount or 0)


def get_node_plans_history(project_id: int, plan_month: str | None = None,
                           manager: str | None = None, limit: int = 5000) -> list[dict]:
    """读取已归档的排产明细（历史回溯）。

    Args:
        project_id: 项目ID
        plan_month: 归属月过滤；None=全部月份
        manager: 负责人过滤；None=不区分
        limit: 单次返回上限（防大项目全量拉爆内存）
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            sql = ("SELECT * FROM process_node_plans_history "
                   "WHERE project_id = %s")
            args: list = [project_id]
            if plan_month is not None:
                sql += " AND plan_month <=> %s"
                args.append(str(plan_month).strip())
            if manager is not None:
                sql += " AND manager <=> %s"
                args.append(str(manager).strip())
            sql += " ORDER BY plan_month DESC, process_order, plan_date LIMIT %s"
            args.append(int(limit))
            cursor.execute(sql, tuple(args))
            return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def insert_import_log(file_name: str, total: int, success: int, 
                       error: int, error_details: str = '') -> None:
    """记录导入日志"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO import_logs (file_name, total_rows, success_rows, 
                                          error_rows, error_details)
                VALUES (%s, %s, %s, %s, %s)
            """, (file_name, total, success, error, error_details))
            conn.commit()
    finally:
        conn.close()


# ============================================================
# 配置管理
# ============================================================

def get_config(key: str) -> Optional[str]:
    """获取系统配置值"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT config_value FROM system_config WHERE config_key = %s", (key,)
            )
            row = cursor.fetchone()
            return row['config_value'] if row else None
    finally:
        conn.close()
# ============================================================
# v4.0: 工序节点计划管控（排产矩阵 → process_node_plans / node_actual_progress）
# 排产工序独立于 processes 表 12 道制造工序，process_name 独立存储。
# 全部走 MySQL，pymysql 风格：%s 占位、显式 cursor。
# ============================================================

def insert_node_plans(project_id: int, plans: list[dict], manager: str | None = None,
                      durations: list[dict] | None = None,
                      plan_month: str | None = None) -> int:
    """清空该项目（指定负责人名下、**指定月份**）的节点计划，再批量插入新计划（按月覆盖式导入）。

    多负责人（v6.0）：manager 非 None 时，删除与插入都**只作用于该负责人名下**，
    实现「各负责人分别导入、互不覆盖、互不影响」；
    manager 为 None 时保持历史行为——清空该项目全部排产工序行（兼容未拆分的老数据/老调用）。

    v7.2 归属月 + 归档：
      - plan_month 记到每个排产工序行上（独立工序 90/91、手动完成占位行 99 恒为 NULL），
        使「本月是否上传过排产」可判定，不再靠「有没有工序行」推测；
      - 被本次替换掉的行先原样存入 process_node_plans_history 再删除（替换而非销毁），
        历史月份明细可回溯、可恢复（backend/scripts/restore_schedule_month.py）。

    🔴 2026-12-03 用户口径（**取代 v7.4 的「导入即整体覆盖」**）：**按月隔离 / 历史月自动锁定**
      - 删除范围 = `项目[+负责人] + 目标月`（见下方 del_cond 的三条 OR）：
        `plan_month = 目标月` ∨ (`plan_month IS NULL` ∧ `plan_date` 落在目标月) ∨ (`plan_month IS NULL` ∧ `plan_date IS NULL`)；
      - **其他月份的行一律不动、不归档、不删** —— 月份结束后该月数据即锁定为历史，
        下个月导入不会再清空它（用户原话：「11 月结束后 11 月数据自动锁定为历史」）；
      - 同一月份重复导入 = 覆盖该月（只有一套该月行，旧行进归档）；
      - 被替换掉的旧行先原样归档到 process_node_plans_history（保留原 plan_month），可回溯/可恢复
        （backend/scripts/restore_schedule_month.py）；
      - 白名单用 `process_order BETWEEN 1 AND 11`：**不碰 90/91（独立工序）与 99（手动完成痕迹行）**；
      - `plan_month` 为 None（老调用）时保持旧行为（清空全部 1..11 行）—— 已知唯一调用方
        `routers/schedule_import.py` 总会传月份。
      - 读取侧 `_month_scope` 按 `plan_month` 过滤 → 切到 11 月看到的就是 11 月那份，
        切到 12 月只看到 12 月那份（互不影响）。

    Args:
        project_id: 项目ID
        plans: list[dict]，每项含
            process_name(str) / process_order(int) / plan_date('YYYY-MM-DD') / plan_qty(int)
            可选 actual_qty(int)：仅由排产导入的「已完成」文本识别产出（此时 plan_qty 与
            actual_qty 均=完成套数），存在时会同步写入 node_actual_progress。
            不带 actual_qty 的普通导入**行为完全不变**（不产生任何额外 SQL）。
        manager: 归属负责人姓名；None=不区分负责人（历史行为）
        plan_month: 排产归属月 'YYYY-MM'；None=不标记（调用方负责解析，路由层默认取当前自然月）

    Returns:
        int: 实际插入的节点计划条数
    """
    mgr_val = str(manager).strip() if manager is not None else None
    month_val = str(plan_month).strip() if plan_month else None
    # 「已完成」识别项：仅由排产导入的「已完成」文本识别产出，带 actual_qty 的计划行
    actual_items = [p for p in plans if int(p.get('actual_qty') or 0) > 0]
    # 回填完成量队列：(node_plan_id, process_name, actual_qty, report_date)
    pending_actuals: list[tuple[int, str, int, str]] = []
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            # 删除范围：**该项目[+负责人]的全部排产工序行（不分月份）** —— 导入 = 整体覆盖。
            # 指定 manager 时只覆盖该负责人名的部分（其他负责人的计划各自独立、不动），
            # 独立工序 90/91 与手动完成占位行 99 也一律不动（process_name 白名单排除）。
            # 🔴 2026-12-03 用户口径（**推翻 v7.4 的「整体覆盖」**）：
            #    「月度数据按月隔离 —— 月份结束后该月自动锁定为历史，不被后续月份导入影响；
            #      新月份是全新的一个月，也不受以前月份影响」。
            #    因此删除范围**收窄到本次导入的目标月**，其他月份的行原样保留（不归档、不删）。
            #
            # 白名单用 `process_order BETWEEN 1 AND 11`（**不用 process_name**）：
            #   这样天然不动 process_order=99（手动完成痕迹行）与 90/91（独立工序）——
            #   它们的清理另有入口（见 delete_manual_complete / sync_independent_plans），
            #   排产导入不得越权删除。
            del_cond = (
                "project_id = %s "
                "AND process_order BETWEEN %s AND %s"
            )
            del_args: list = [project_id, SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX]
            if manager is not None:
                # 指定负责人：只替换该负责人名下的排产工序行。
                # 同时吸收「历史未拆分(NULL)行」——避免同一批数据既算在 NULL 又算在新负责人名下
                # 导致汇总视图 plan_qty 翻倍。首个导入的负责人会接管这些历史行。
                del_cond += " AND (manager <=> %s OR manager IS NULL)"
                del_args.append(str(manager).strip())
            if month_val:
                # 月份三态（三条 OR 缺一不可）：
                #   ① plan_month = 目标月        —— 明确归属本月的行
                #   ② plan_month IS NULL 且 plan_date 落在目标月 —— 历史未标注月的行（迁移前的存量数据）
                #   ③ plan_month IS NULL 且 plan_date IS NULL     —— 无月无日的行（算当前批，否则永久残留）
                del_cond += (
                    " AND (plan_month = %s"
                    "      OR (plan_month IS NULL AND DATE_FORMAT(plan_date, '%%Y-%%m') = %s)"
                    "      OR (plan_month IS NULL AND plan_date IS NULL))"
                )
                del_args.extend([month_val, month_val])
            # else: month_val 为 None（老调用/未传月）→ **保持旧行为**（清空该项目全部 1..11 行），
            #       避免破坏未知调用方；已知的唯一调用方（routers/schedule_import.py）总是传入月份。


            # v7.2：删除前先按**完全相同的 WHERE**归档一份（归档集合 == 删除集合，不重不漏）。
            # 2026-12-03 起删除范围已按月收窄 → **只有目标月的旧行进归档**，历史月份既不删也不归档。
            cursor.execute(f"SELECT COUNT(*) AS c FROM process_node_plans WHERE {del_cond}",
                           tuple(del_args))
            _will_delete = int(cursor.fetchone()['c'] or 0)
            if _will_delete:
                archived = archive_node_plans_in_scope(cursor, del_cond, tuple(del_args))
                if archived != _will_delete:
                    # 归档与删除集合必须一致；不一致直接回滚，绝不静默丢数据
                    conn.rollback()
                    raise RuntimeError(
                        f"排产明细归档异常：待删除 {_will_delete} 行、实际归档 {archived} 行，已回滚")

            # 覆盖式重导入会重建 plan 行（新 id）。为**不丢失已填报进度**：
            # ① 删除前按 (process_name, plan_date, manager) 快照既有实际进度；
            # ② 重建后按同键把进度回挂到新行（行未被改动的进度不丢）；
            # ③ 清理旧 plan 行（含历史遗留孤儿）的 actual。
            # 进度快照范围必须与删除范围**完全一致**（同样按月收窄），否则会把其它月份的
            # 已填报进度也快照进来、并在回挂时错挂到本月新行上 → 历史月进度被"搬移"。
            snap_cond = "pnp.project_id = %s AND pnp.process_order BETWEEN %s AND %s"
            snap_args: list = [project_id, SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX]
            if manager is not None:
                snap_cond += " AND (pnp.manager <=> %s OR pnp.manager IS NULL)"
                snap_args.append(str(manager).strip())
            if month_val:
                snap_cond += (
                    " AND (pnp.plan_month = %s"
                    "      OR (pnp.plan_month IS NULL AND DATE_FORMAT(pnp.plan_date, '%%Y-%%m') = %s)"
                    "      OR (pnp.plan_month IS NULL AND pnp.plan_date IS NULL))"
                )
                snap_args.extend([month_val, month_val])

            cursor.execute(
                "SELECT pnp.process_name, pnp.plan_date, pnp.manager, nap.actual_qty, nap.report_date "
                "FROM process_node_plans pnp JOIN node_actual_progress nap ON nap.node_plan_id = pnp.id "
                f"WHERE {snap_cond}", tuple(snap_args))
            progress_snapshot: dict = {}
            for r in cursor.fetchall():
                if not r.get('plan_date'):
                    continue
                # 键只用 (process_name, plan_date)：删除范围内同一键可能同时存在
                # 「本负责人行」与被吸收的「历史 NULL 行」，优先保留本负责人的进度
                key = (str(r['process_name']).strip(), str(r['plan_date'])[:10])
                prev = progress_snapshot.get(key)
                if prev is None or r['manager'] == mgr_val:
                    progress_snapshot[key] = (
                        int(r['actual_qty'] or 0),
                        (str(r['report_date'])[:10] if r['report_date'] else None),
                    )

            # 待删旧 plan 行 id（用于删除后清理其 actual，避免孤儿行堆积）
            cursor.execute(f"SELECT id FROM process_node_plans WHERE {del_cond}", tuple(del_args))
            stale_plan_ids: list[int] = [int(r['id']) for r in cursor.fetchall()]

            cursor.execute(f"DELETE FROM process_node_plans WHERE {del_cond}", tuple(del_args))

            # 工序时长表（按套）与 plan 行同范围覆盖式重建，避免重导残留孤儿行
            # 与 del_cond 同口径：不分月份整体覆盖（导入 = 覆盖而非补充）
            # 工序时长表同口径按月隔离（表里有 plan_month 列；无 process_order 列 → 用 _month_scope
            # 的 with_manual_order=False 分支，避免 1054 Unknown column）。
            dur_cond = "project_id = %s"
            dur_args: list = [project_id]
            if manager is not None:
                dur_cond += " AND (manager <=> %s OR manager IS NULL)"
                dur_args.append(str(manager).strip())
            if month_val:
                dur_cond += _month_scope("", month_val, dur_args, with_manual_order=False)
            cursor.execute(f"DELETE FROM project_process_durations WHERE {dur_cond}", tuple(dur_args))


            if stale_plan_ids:
                # 只删「本次刚被覆盖掉的 plan 行」挂着的完成量，不动其他任何实际进度
                ids_ph = ",".join(["%s"] * len(stale_plan_ids))
                cursor.execute(
                    f"DELETE FROM node_actual_progress "
                    f"WHERE project_id = %s AND node_plan_id IN ({ids_ph})",
                    (project_id, *stale_plan_ids),
                )

            if plans:
                cursor.executemany("""
                    INSERT INTO process_node_plans
                        (project_id, process_name, process_order, plan_date, plan_qty, manager, plan_month)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, [(
                    project_id,
                    str(p['process_name']).strip(),
                    int(p.get('process_order', 0) or 0),
                    str(p['plan_date'])[:10],          # 统一 'YYYY-MM-DD' 字符串
                    int(p.get('plan_qty', 1) or 1),
                    mgr_val,
                    month_val,                          # v7.2 排产归属月（None=不标记）
                ) for p in plans])

            # 按「套」写入工序计划时长/相对下料偏移（无 durations → 零额外 SQL）
            if durations:
                cursor.executemany("""
                    INSERT INTO project_process_durations
                        (project_id, manager, set_seq, process_name, plan_date, duration_days, offset_days,
                         plan_month)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """, [(
                    project_id,
                    mgr_val,
                    int(d.get('set_seq') or 0),
                    str(d.get('process_name') or '').strip(),
                    (str(d['plan_date'])[:10] if d.get('plan_date') else None),
                    (int(d['duration_days']) if d.get('duration_days') is not None else None),
                    (int(d['offset_days']) if d.get('offset_days') is not None else None),
                    month_val,                          # v7.4 排产归属月（与 plan 行同范围）
                ) for d in durations])

            conn.commit()

            # 「已完成」文本识别回填：只有带 actual_qty 的项才走这段，
            # 普通导入（无 actual_qty）零额外 SQL、零行为变化。
            # 先 commit 再回查 id（upsert_node_actual 走独立连接，未提交的行看不见）。
            for p in plans:
                qty = int(p.get('actual_qty') or 0)
                if qty <= 0:
                    continue
                proc_name = str(p['process_name']).strip()
                plan_date = str(p['plan_date'])[:10]
                cursor.execute(
                    "SELECT id FROM process_node_plans "
                    "WHERE project_id = %s AND process_name = %s AND plan_date = %s "
                    "  AND manager <=> %s AND plan_month <=> %s LIMIT 1",
                    # <=> : NULL 安全等值（manager / plan_month 为 NULL 也能精确匹配）
                    # plan_month 必须**严格**匹配本次归属月 —— 保证命中的一定是本次刚写入的那一行
                    # （其他负责人的同键行月份可能不同，不能被误挂）。
                    (project_id, proc_name, plan_date, mgr_val, month_val),
                )
                row = cursor.fetchone()
                if not row:
                    continue
                pending_actuals.append((int(row['id']), proc_name, qty, plan_date))

            # 进度回挂：把快照按 (process_name, plan_date, manager) 挂到新建的 plan 行上，
            # 使「重新导入排产计划」不再清空已填报进度。显式 actual_qty 项已在上方处理，此处跳过。
            for p in plans:
                if int(p.get('actual_qty') or 0) > 0:
                    continue
                pn = str(p['process_name']).strip()
                pd = str(p['plan_date'])[:10]
                snap = progress_snapshot.get((pn, pd))
                if not snap or snap[0] <= 0:
                    continue
                cursor.execute(
                    "SELECT id FROM process_node_plans WHERE project_id = %s AND process_name = %s "
                    "AND plan_date = %s AND manager <=> %s AND plan_month <=> %s LIMIT 1",
                    (project_id, pn, pd, mgr_val, month_val),
                )
                row = cursor.fetchone()
                if row:
                    pending_actuals.append((int(row['id']), pn, snap[0], snap[1] or pd))
    finally:
        conn.close()

    for node_plan_id, proc_name, qty, report_date in pending_actuals:
        upsert_node_actual(project_id, node_plan_id, proc_name, qty, report_date, mgr_val)
    return len(plans)


def list_project_process_durations(project_id: int, manager: str | None = None,
                                   month: str | None = None) -> list[dict]:
    """读取项目「按套工序时长/偏移」的**原始行**（不归并，保留 set_seq）。

    与 ``get_project_process_durations`` 的区别（两者并存，互不影响）：
      - 本函数返回 ``project_process_durations`` 的**逐套明细行**，每行带 ``set_seq``，
        是「第 N 套」展示层（set_index）的唯一数据源；
      - ``get_project_process_durations`` 仍按 (process_name, plan_date) 取**中位数**归并，
        是判定层（``build_time_rules``）的唯一数据源，**本函数绝不参与判定**。

    ⚠️ 只读：不写库、不影响任何既有读取路径（生产路径在本次改造前未引用本函数）。

    Args:
        project_id: 项目 ID
        manager: 负责人过滤；None=不区分负责人（汇总视图，与读计划行同口径）
        month: 排产归属月 'YYYY-MM'；None=不限定月份（与读计划行同口径）

    Returns:
        list[dict]: 原始行，每项含
            ``set_seq / process_name / plan_date / duration_days / offset_days / plan_month``。
            无数据（存量项目未导入时长）→ 返回 ``[]``。
    """
    if project_id is None:
        return []
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            sql = ("SELECT set_seq, process_name, plan_date, duration_days, offset_days, plan_month "
                   "FROM project_process_durations WHERE project_id = %s")
            args: list = [project_id]
            if manager is not None:
                sql += " AND manager <=> %s"
                args.append(str(manager).strip())
            # 该表无 process_order 列 → 必须用简化片段（传 True 会 1054 Unknown column）
            sql += _month_scope("", month, args, with_manual_order=False)
            sql += " ORDER BY set_seq, process_name, plan_date"
            cursor.execute(sql, tuple(args))
            return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def get_project_process_durations(project_id: int, manager: str | None = None,
                                 month: str | None = None) -> dict:
    """读取项目的「按套工序时长/偏移」，按 (process_name, plan_date) 归并后返回。

    同一 (工序, 计划日) 若来自多套（排产按 plan_date 聚合行的情形，实测约 4% 行），
    取各套的**中位数**作为该行代表值——95%+ 的行本就与「套」1:1，中位数对合并行稳健。

    month（v7.4）：与排产行同一月份口径（该月 ∪ 未标注月），保证「读到的时长 == 读到的计划行」；
    None=不限定月份。

    Returns:
        {(process_name, 'YYYY-MM-DD'): {"duration_days": int|None, "offset_days": int|None}}
        无数据（存量项目未重新导入）→ 返回 {}，调用方回退原判定规则。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            sql = ("SELECT process_name, plan_date, duration_days, offset_days "
                   "FROM project_process_durations WHERE project_id = %s")
            args: list = [project_id]
            if manager is not None:
                sql += " AND manager <=> %s"
                args.append(str(manager).strip())
            # project_process_durations 无 process_order 列 → 用简化片段（否则 1054 → 500）
            sql += _month_scope("", month, args, with_manual_order=False)
            cursor.execute(sql, tuple(args))
            raw = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()
    return _merge_duration_rows(raw)


def _merge_duration_rows(rows: list[dict]) -> dict:
    """把 durations 原始行按 (process_name, plan_date) 归并为
    {key: {"duration_days", "offset_days"}}；同一行来自多套时取中位数（稳健代表值）。"""
    groups: dict = {}
    for row in rows:
        if not row.get('plan_date'):
            continue
        key = (str(row['process_name']).strip(), str(row['plan_date'])[:10])
        groups.setdefault(key, []).append((row.get('duration_days'), row.get('offset_days')))

    def _median(vals):
        vals = sorted(v for v in vals if v is not None)
        if not vals:
            return None
        n = len(vals)
        return vals[n // 2] if n % 2 else int(round((vals[n // 2 - 1] + vals[n // 2]) / 2))

    return {
        key: {"duration_days": _median([p[0] for p in pairs]),
              "offset_days": _median([p[1] for p in pairs])}
        for key, pairs in groups.items()
    }


def get_project_process_durations_batch(project_ids: list[int],
                                        month: str | None = None) -> dict[int, dict]:
    """批量读取多项目「按套工序时长/偏移」并归并：{project_id: {(pn,date): {...}}}。

    用于项目列表风险等级计算，避免逐项目查询造成 N+1（按 900 分片）。
    month（v7.4）：与 get_node_plans_batch 同一月份口径，避免「计划行按月过滤、时长跨月混用」。
    """
    if not project_ids:
        return {}
    by_pid: dict[int, list] = {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            for chunk in _chunked(project_ids):
                fmt = ",".join(["%s"] * len(chunk))
                args: list = list(chunk)
                sql = (f"SELECT project_id, process_name, plan_date, duration_days, offset_days "
                       f"FROM project_process_durations WHERE project_id IN ({fmt})")
                # 同 get_project_process_durations：该表无 process_order，用简化片段
                sql += _month_scope("", month, args, with_manual_order=False)
                cur.execute(sql, tuple(args))
                for row in cur.fetchall():
                    by_pid.setdefault(int(row['project_id']), []).append(dict(row))
    finally:
        conn.close()
    return {pid: _merge_duration_rows(rws) for pid, rws in by_pid.items()}


def get_plans_and_actuals_batch(project_ids: list[int]) -> tuple[dict, dict]:
    """批量取「项目全部计划行 + 实际进度」，**一次数据库往返**（提报总览 eff 计算专用）。

    背景：`get_submission_board_aggregates` 改为只出原始事实后，服务层要用
    ``build_time_rules`` 算每行的 eff_plan_date，这需要「项目的全部计划行（找下料闸门行）」
    与「这些行的实际进度」。原本分两条批量查询，合并成一条 UNION ALL 可少一次往返
    （提报总览 SQL 条数红线 ≤6）。

    列对齐（UNION ALL 两支列数/类型必须一致）：
      kind='P' → node_plan_id / project_id / process_name / plan_date / plan_qty
      kind='A' → node_plan_id / project_id / actual_qty / report_date

    Args:
        project_ids: 项目 ID 列表（内部按 400 分片，避免单语句占位符过多）

    Returns:
        (plans_by_pid, actuals_by_pid)
          plans_by_pid:   {pid: [{'id','process_name','plan_date','plan_qty'}, ...]}
          actuals_by_pid: {pid: {node_plan_id: {'actual_qty','report_date'}}}
    """
    if not project_ids:
        return {}, {}
    plans_by_pid: dict[int, list[dict]] = {}
    actuals_by_pid: dict[int, dict[int, dict]] = {}
    ids = [int(p) for p in project_ids]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            for i in range(0, len(ids), 400):
                chunk = ids[i:i + 400]
                fmt = ",".join(["%s"] * len(chunk))
                cur.execute(
                    f"""
                    SELECT 'P' AS kind, n.id AS node_plan_id, n.project_id AS project_id,
                           n.process_name AS process_name, n.plan_date AS plan_date,
                           n.plan_qty AS plan_qty, NULL AS actual_qty, NULL AS report_date
                    FROM process_node_plans n WHERE n.project_id IN ({fmt})
                    UNION ALL
                    SELECT 'A' AS kind, a.node_plan_id AS node_plan_id, a.project_id AS project_id,
                           NULL AS process_name, NULL AS plan_date, NULL AS plan_qty,
                           a.actual_qty AS actual_qty, a.report_date AS report_date
                    FROM node_actual_progress a WHERE a.project_id IN ({fmt})
                    """,
                    tuple(chunk) + tuple(chunk),
                )
                for row in cur.fetchall():
                    pid = int(row["project_id"])
                    if row["kind"] == "P":
                        plans_by_pid.setdefault(pid, []).append({
                            "id": int(row["node_plan_id"]),
                            "project_id": pid,
                            "process_name": row["process_name"],
                            "plan_date": row["plan_date"],
                            "plan_qty": int(row["plan_qty"] or 0),
                        })
                    else:
                        actuals_by_pid.setdefault(pid, {})[int(row["node_plan_id"])] = {
                            "actual_qty": int(row["actual_qty"] or 0),
                            "report_date": row["report_date"],
                        }
    finally:
        conn.close()
    return plans_by_pid, actuals_by_pid


def get_actuals_rich_by_node_ids(node_ids: list[int]) -> dict:
    """批量取节点实际进度（含日期）：{node_plan_id: {"actual_qty": int, "report_date": str|None}}。

    排名明细需要 report_date 以支持「实际下料日」锚点；按 900 分片规避占位符上限。
    """
    if not node_ids:
        return {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            result: dict = {}
            for chunk in _chunked(node_ids):
                fmt = ",".join(["%s"] * len(chunk))
                cur.execute(
                    f"SELECT node_plan_id, actual_qty, report_date FROM node_actual_progress "
                    f"WHERE node_plan_id IN ({fmt})", chunk)
                for r in cur.fetchall():
                    result[int(r["node_plan_id"])] = {
                        "actual_qty": int(r["actual_qty"] or 0),
                        "report_date": str(r["report_date"])[:10] if r.get("report_date") else None,
                    }
            return result
    finally:
        conn.close()


def delete_all_node_plans(project_id: int) -> None:
    """彻底清空项目全部节点计划（含两条独立工序），用于重置脏数据。

    v7.3 修正：同一事务内先清「挂在计划行上的派生数据」，再删计划行。
      - `node_actual_progress` **没有指向 process_node_plans 的外键**（只有 project 外键），
        只删计划行会让实际进度变成孤儿行：既不参与任何 JOIN/展示，又永久堆积。
      - `project_process_durations`（按套时长/偏移）同理，随计划行覆盖式重建。
      - `node_segment_progress` 有 ON DELETE CASCADE 外键，随计划行自动清理，无需显式删除。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM node_actual_progress WHERE project_id = %s",
                (project_id,),
            )
            cursor.execute(
                "DELETE FROM project_process_durations WHERE project_id = %s",
                (project_id,),
            )
            cursor.execute(
                "DELETE FROM process_node_plans WHERE project_id = %s",
                (project_id,),
            )
        conn.commit()
    finally:
        conn.close()



def sync_independent_plans(project_id: int, contract_count) -> int:
    """同步项目两条独立工序节点计划（累计完成总数 / 累计发运总数）。

    plan_qty = 调度令「合同数量」(contract_count)；plan_date 为 NULL（无日期语义）。
    在调度令导入后调用；重新导入时先删后插，保证幂等、不堆叠。
    """
    names = INDEPENDENT_PROCESS_NAMES
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM process_node_plans WHERE project_id = %s AND process_name IN (%s, %s)",
                (project_id, names[0], names[1]),
            )
            qty = int(contract_count or 0)
            cursor.executemany(
                "INSERT INTO process_node_plans (project_id, process_name, process_order, plan_date, plan_qty) "
                "VALUES (%s, %s, %s, NULL, %s)",
                [(project_id, names[0], 90, qty), (project_id, names[1], 91, qty)],
            )
            conn.commit()
            return 2
    finally:
        conn.close()


def update_independent_contract_qty(project_id: int, contract_count) -> int:
    """同步独立工序「合同占位行」的 plan_qty = contract_count（**非破坏性**）。

    与 sync_independent_plans 的区别（关键）：
      - sync_independent_plans 会 DELETE 该工序**全部行**再重建，用于调度令导入的全量同步；
      - 本函数只 UPDATE `plan_date IS NULL` 的**占位行**，**不删除、不重建**，
        因此不会误删用户已填报的日期行，也不会留下孤儿 node_actual_progress。

    用于「编辑项目·合同总数」后的占位行同步，保证任何读取占位行的路径与 projects.contract_count 一致。
    返回受影响行数（项目从未导入调度令 → 0，不新增行）。
    """
    names = INDEPENDENT_PROCESS_NAMES
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE process_node_plans SET plan_qty = %s "
                "WHERE project_id = %s AND process_name IN (%s, %s) AND plan_date IS NULL",
                (int(contract_count or 0), project_id, names[0], names[1]),
            )
            affected = cursor.rowcount
            conn.commit()
            return int(affected or 0)
    finally:
        conn.close()


def get_node_plans(project_id: int, manager: str | None = None,
                   month: str | None = None) -> list[dict]:
    """获取项目的工序节点计划，按 工序顺序 + 计划日期 排序。

    多负责人（v6.0）：
      - manager=None（默认）→ 返回该项目**全部**行（汇总视图口径，含历史 NULL 行）
      - manager='张三'      → 只返回该负责人名下行（单人视图口径，历史 NULL 行不可见）

    按月隔离（v7.4）：
      - month='YYYY-MM' → 只返回「该月导入的排产行」∪「未标注月行（plan_month IS NULL：
        独立工序 90/91、手动完成占位行 99、v7.4 前的历史排产行）」。
        其他月份的行被隔离，避免跨月共用同一 (工序, 计划日) 时 plan_qty 翻倍。
      - month=None → 不加月份条件（跨月汇总，行为与 v7.4 之前一致）。

    Args:
        project_id: 项目ID
        manager: 负责人姓名；None=不区分负责人（汇总）
        month: 排产归属月 'YYYY-MM'；None=不限定月份

    Returns:
        list[dict]: 节点计划行
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            sql = "SELECT * FROM process_node_plans WHERE project_id = %s"
            args: list = [project_id]
            if manager is not None:
                sql += " AND manager <=> %s"
                args.append(str(manager).strip())
            sql += _month_scope("", month, args)
            sql += " ORDER BY process_order, plan_date"
            cursor.execute(sql, tuple(args))
            return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


# ============================================================
# v6.0 多负责人管理：负责人拆分 / 月度计划 / 负责人列表
# ============================================================

def split_managers(delivery_person: str | None) -> list[str]:
    """把「交付负责人」字段按 '/'（含全角'／'）拆分为负责人列表。

    边界处理：
      - 空/None         → []（项目列表仍原样展示原始字符串，此处仅用于详情/排名拆分）
      - 单人无分隔符    → ['张三']（行为等同原版）
      - 多人 '张三/李四' → ['张三', '李四']
      - 重复 '张三/张三' → ['张三']（去重，保序）
      - 空片段 '张三/'  → 忽略空片段

    Args:
        delivery_person: projects.delivery_person 原始值

    Returns:
        list[str]: 去重保序的负责人姓名列表
    """
    raw = str(delivery_person or "").strip()
    if not raw:
        return []
    # 统一全角斜杠 → 半角
    normalized = raw.replace("／", "/")
    result: list[str] = []
    for part in normalized.split("/"):
        name = part.strip()
        if name and name not in result:      # 去空 + 去重（保序）
            result.append(name)
    return result


def get_manager_plan_sets_from_schedule(project_id: int, plan_month: str) -> list[dict]:
    """从排产行推导各负责人的「排产规模」（**仅用于判断本次导入了哪些负责人 / 有没有排产**）。

    ⚠️ 2026-12-03 21:29 用户口径变更：**计划套数不再来自排产行**，而来自调度令（项目月计划），
    按负责人均分（见 `split_plan_evenly` / `sync_manager_plans_from_schedule`）。
    本函数返回的 monthly_plan 只是「该人该月每道工序 SUM(plan_qty) 的最大值」，
    可用于展示/诊断，**不得作为排名 total_plan 的来源**。

    🔴 口径（**不是行数，也不是各行相加**）：
      同一负责人、同一项目、同一 plan_month 下：
        ① 先按 **工序**（process_order 1..11）把 `plan_qty` 求和 —— 同一道工序可能因日期不同
           被拆成多行（例：环缝 12-05 qty1 + 12-06 qty1 → 该工序 2 套）；
        ② 再取各工序和的 **最大值** —— 不同工序之间不能相加（22 = 22 个「工序·套」，不是 22 套）。
      即：`plan_sets = MAX(SUM(plan_qty) GROUP BY process_order)`。
      生产实例（pid=305 明阳湛江徐闻东三，3 负责人、每道工序 2 套、5 道被拆成 2 行）：
        行数 16/19/20 → 该函数返回 **2 / 2 / 2**（合计 6 = projects.monthly_plan）。

    Args:
        project_id: 项目 ID
        plan_month: 排产归属月 'YYYY-MM'

    Returns:
        list[dict]: ``[{'manager': str, 'monthly_plan': int}]``（按 manager 升序；无排产行时返回 []）
    """
    m = str(plan_month or "").strip()
    if not m:
        return []
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT manager, MAX(qty) AS monthly_plan FROM ("
                "    SELECT manager, process_order, SUM(plan_qty) AS qty"
                "    FROM process_node_plans"
                "    WHERE project_id = %s AND plan_month = %s"
                "      AND process_order BETWEEN %s AND %s"
                "      AND manager IS NOT NULL AND TRIM(manager) <> ''"
                "    GROUP BY manager, process_order"
                ") t GROUP BY manager ORDER BY manager",
                (int(project_id), m, SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX),
            )
            return [
                {"manager": str(r["manager"]).strip(), "monthly_plan": int(r["monthly_plan"] or 0)}
                for r in cur.fetchall()
            ]
    finally:
        conn.close()


def sync_manager_plans_from_schedule(project_id: int, plan_month: str,
                                     manager: str | None = None,
                                     explicit_plan: int = 0,
                                     project_monthly_plan: int = 0) -> dict:
    """排产导入后**按负责人回写** project_manager_plans（upsert 覆盖，不累加）。

    🔴 计划套数的**唯一来源 = 调度令**（用户口径 2026-12-03 21:29）：
      「该排名表展示采用的数据为**调度令**的数据，但实际完成套数采用排产计划中验收的数据」。
      因此本函数**不再**用「各工序 SUM(plan_qty) 的最大值」当套数（那会出现
      pid=311 排产填 7 套、调度令 6 套 → 排名合计比项目列表多 1 的问题）。

    取值规则（逐个负责人）：
      1. 前端导入弹窗显式填了 `monthly_plan>0` 且是该负责人 → 用显式值（人工申报优先）；
      2. 该月已有申报（人工在「多负责人管理」填的，或此前导入回写的）→ **不覆盖**（保留人工值）；
      3. 否则 → 项目月计划**均分**：`split_plan_evenly(月计划, 项目负责人列表)`
         （6÷3 → 2/2/2；5÷2 → 3/2，余数给靠前的负责人），保证 Σ各人 == 项目月计划。

    排产行（`get_manager_plan_sets_from_schedule`）只用于**判断本次导入了哪些负责人**，
    不再参与套数计算。

    Args:
        project_id: 项目 ID
        plan_month: 排产归属月 'YYYY-MM'
        manager: 本次导入归属的负责人；None = 未指定（只回写项目全部负责人里缺申报的那些）
        explicit_plan: 导入弹窗里填的该负责人计划数（0=未填）
        project_monthly_plan: 调用方已知的项目计划数（仅当库里取不到时兜底）

    Returns:
        dict: {'items': [{'manager','monthly_plan','source'}], 'sum': int, 'total': int,
               'mismatch': bool, 'month_plan': int}
              ``sum`` = 本次实际写入的合计；``total`` = 该项目**当月生效**的各人合计；
              ``mismatch=True`` 表示 total ≠ 项目月计划（人工申报造成时只 WARN，不阻断）
    """
    mth_val = str(plan_month).strip()[:7] if plan_month and str(plan_month).strip() else None
    mgr_val = str(manager).strip() if manager and str(manager).strip() else None

    # 项目负责人列表（delivery_person 按 / 拆分）
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT delivery_person FROM projects WHERE id = %s", (int(project_id),))
            row = cur.fetchone()
        dp = str(row["delivery_person"] or "").strip() if row else ""
    finally:
        conn.close()
    names = split_managers(dp) or ([dp] if dp else [])
    if mgr_val and mgr_val not in names:
        names = names + [mgr_val]

    # 项目月计划（调度令口径：dispatch_records 优先，否则 projects.monthly_plan）
    month_plan = get_project_month_plan(project_id, mth_val) if mth_val else int(project_monthly_plan or 0)
    if not month_plan:
        month_plan = int(project_monthly_plan or 0)

    # 均分基准 + 现有申报（该月 ∪ NULL 历史，当月优先）
    share = split_plan_evenly(month_plan, names)
    existing = get_manager_monthly_plan_map(project_id, month=mth_val) if mth_val else {}

    targets: list[dict] = []
    to_write: list[dict] = []
    effective: dict[str, int] = dict(share)
    for nm in names:
        if mgr_val is not None and nm != mgr_val:
            continue                       # 只回写本次导入涉及的负责人（其余人的申报保持不动）
        if nm in existing:
            val, src = int(existing[nm] or 0), "existing"        # 已有申报 → 不覆盖
        elif mgr_val is not None and nm == mgr_val and int(explicit_plan or 0) > 0:
            val, src = int(explicit_plan), "manual_explicit"
            to_write.append({"manager": nm, "monthly_plan": val})
        else:
            val, src = int(share.get(nm, 0)), "even_split"
            to_write.append({"manager": nm, "monthly_plan": val})
        effective[nm] = val
        targets.append({"manager": nm, "monthly_plan": val, "source": src})

    if to_write:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO project_manager_plans (project_id, manager, plan_month, monthly_plan) "
                    "VALUES (%s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE monthly_plan = VALUES(monthly_plan)",
                    [(int(project_id), t["manager"], mth_val, max(0, int(t["monthly_plan"] or 0)))
                     for t in to_write],
                )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    # 校验：按「当月生效值」（申报优先、其余均分）求和，与项目月计划比对
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT delivery_person FROM projects WHERE id = %s", (int(project_id),))
            r2 = cur.fetchone()
    finally:
        conn.close()
    all_names = split_managers(str(r2["delivery_person"] or "").strip()) if r2 else []
    if all_names:
        eff_map = dict(split_plan_evenly(month_plan, all_names))
        eff_map.update({k: v for k, v in effective.items() if k in all_names})
        db_total = sum(int(v or 0) for v in eff_map.values())
    else:
        db_total = sum(int(v or 0) for v in effective.values())
    wrote = sum(int(t["monthly_plan"] or 0) for t in to_write)
    mismatch = bool(month_plan > 0 and db_total != month_plan)
    if mismatch:
        logging.getLogger(__name__).warning(
            "排产导入后各负责人计划合计与项目月计划不一致：project=%s month=%s Σ各人=%s 月计划=%s",
            project_id, mth_val, db_total, month_plan,
        )
    return {"items": targets, "sum": wrote, "total": db_total,
            "mismatch": mismatch, "month_plan": month_plan}


def upsert_manager_monthly_plan(project_id: int, manager: str, monthly_plan: int,
                                plan_month: str | None = None) -> None:
    """写入/更新「某负责人 对 某项目」的本月计划数（方案P：独立申报，不校验求和）。

    🔴 2026-12-03：新增 **plan_month（排产归属月）** 维度（唯一键 uk_pid_mgr_month =
    project_id + manager + plan_month）。原因：原表无月份，跨月导入会互相覆盖
    （11 月导入的申报被 12 月覆盖，回看 11 月排名读到的却是 12 月的值）。

    Args:
        project_id: 项目ID
        manager: 负责人姓名
        monthly_plan: 该负责人申报的本月计划数（非负整数）
        plan_month: 排产归属月 'YYYY-MM'；None = 「历史未按月申报」（写入 plan_month=NULL 的行，
            读取时作为兜底值，见 get_manager_monthly_plan_map / 排名第 2 步）
    """
    if not str(manager or "").strip():
        raise ValueError("负责人姓名不能为空")
    mgr = str(manager).strip()
    val = max(0, int(monthly_plan or 0))
    mth = str(plan_month).strip()[:7] if plan_month and str(plan_month).strip() else None
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            if mth:
                cursor.execute(
                    "INSERT INTO project_manager_plans (project_id, manager, plan_month, monthly_plan) "
                    "VALUES (%s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE monthly_plan = VALUES(monthly_plan)",
                    (project_id, mgr, mth, val),
                )
            else:
                # ⚠️ MySQL 唯一索引把 NULL 视为互不相同 → 不能靠 ON DUPLICATE 保证幂等，
                #    所以「不按月」的旧语义改用 UPDATE-then-INSERT（保持幂等，不产生重复 NULL 行）。
                cursor.execute(
                    "UPDATE project_manager_plans SET monthly_plan = %s "
                    "WHERE project_id = %s AND manager = %s AND plan_month IS NULL",
                    (val, project_id, mgr),
                )
                if int(cursor.rowcount or 0) == 0:
                    cursor.execute(
                        "INSERT INTO project_manager_plans (project_id, manager, plan_month, monthly_plan) "
                        "VALUES (%s, %s, NULL, %s)",
                        (project_id, mgr, val),
                    )
            conn.commit()
    finally:
        conn.close()


def get_manager_monthly_plan_map(project_id: int, conn: "pymysql.Connection | None" = None,
                                month: str | None = None) -> dict[str, int]:
    """取项目各负责人的本月计划数映射：{负责人: monthly_plan}。

    未申报的负责人不会出现在结果里（调用方用 .get(m, 0) 取默认值 0）。

    Args:
        project_id: 项目 id。
        conn: 可选的**已持有连接**。传入时复用该连接且**不关闭它**（由调用方负责关闭）。
            用于 ``list_project_managers`` 这类「已持有连接又需要本函数数据」的场景：
            改造前每次调用都新建连接，天然不会嵌套；接入连接池（maxconnections 有限、
            blocking=True 无超时）后，同一请求内嵌套取第 2 条连接在极端并发下会排队，
            故共享连接彻底消除该风险。
    """
    own = conn is None
    conn = get_connection() if own else conn
    mth = str(month).strip()[:7] if month and str(month).strip() else None
    try:
        with conn.cursor() as cursor:
            if mth:
                # 指定月：取「该月申报」∪「NULL 历史申报」，同一负责人**当月优先**
                cursor.execute(
                    "SELECT manager, monthly_plan, plan_month FROM project_manager_plans "
                    "WHERE project_id = %s AND (plan_month = %s OR plan_month IS NULL) "
                    "ORDER BY manager, (plan_month IS NULL) ASC",
                    (project_id, mth),
                )
                out: dict[str, int] = {}
                for row in cursor.fetchall():
                    name = row["manager"]
                    if name in out:
                        continue          # 已是当月行（NULL 行排在后）→ 忽略兜底
                    out[name] = int(row["monthly_plan"] or 0)
                return out
            # 未指定月（历史行为）：同一负责人有多月申报时取**最新月**；只有 NULL 行则用 NULL
            cursor.execute(
                "SELECT manager, monthly_plan FROM project_manager_plans "
                "WHERE project_id = %s ORDER BY manager, (plan_month IS NULL) ASC, plan_month DESC",
                (project_id,),
            )
            latest: dict[str, int] = {}
            for row in cursor.fetchall():
                name = row["manager"]
                if name in latest:
                    continue
                latest[name] = int(row["monthly_plan"] or 0)
            return latest
    finally:
        if own:
            conn.close()


def list_project_managers(project_id: int, month: str | None = None) -> list[dict]:
    """列出项目的负责人清单及其导入/计划概况（供「多负责人管理」弹窗使用）。

    负责人来源（取并集，保序：先 delivery_person 拆分结果，再补 DB 中已存在但未在
    delivery_person 里的负责人，避免调度令改名后旧数据负责人「消失」）：
      1. projects.delivery_person 按 '/' 拆分
      2. process_node_plans 中该项目已出现的 manager 值（非空，**不分月份**：只作姓名来源）

    按月隔离（v7.4）：plan_rows / has_imported 回答的是「**该负责人本月**导入了多少排产行」；
    不传 month 时退回「曾经导入过」口径（历史行为）。

    Returns:
        list[dict]，每项：
          manager(str)       负责人姓名
          monthly_plan(int)  该负责人申报的本月计划数（未申报=0）
          plan_rows(int)     该负责人名下已导入的排产工序节点行数（不含独立工序 90/91）
          has_imported(bool) 是否已导入过排产计划（带 month 时 = 本月是否已导入）
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            # 1) projects.delivery_person
            cursor.execute(
                "SELECT delivery_person FROM projects WHERE id = %s", (project_id,)
            )
            proj = cursor.fetchone()
            names = split_managers(proj["delivery_person"] if proj else "")

            # 2) 已入库的 manager（排除独立工序行；此处只作**姓名来源**，不参与「是否已导入」判定，
            #    故保留宽松范围——名字被漏掉比多出一个名字更糟）
            cursor.execute("""
                SELECT DISTINCT manager FROM process_node_plans
                WHERE project_id = %s
                  AND manager IS NOT NULL AND manager <> ''
                  AND process_name NOT IN (%s, %s)
                ORDER BY manager
            """, (project_id, INDEPENDENT_PROCESS_NAMES[0], INDEPENDENT_PROCESS_NAMES[1]))
            for r in cursor.fetchall():
                nm = str(r["manager"]).strip()
                if nm and nm not in names:
                    names.append(nm)

            # 3) 各负责人已导入的排产工序行数
            #    ⚠️ v7.2 判定口径必须是排产工序白名单（process_order 1..11），不能用
            #    「process_name NOT IN (90,91)」——「手动完成」占位行（process_order=99,
            #    process_name='附件安装'）也满足后者，会把只做过手动完成的项目误判为「已导入排产」。
            #    v7.4：叠加月份作用域（本月 ∪ 未标注月），使「本月未导入」可被正确识别。
            row_counts: dict[str, int] = {}
            if names:
                args: list = [project_id, SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX]
                sql = ("SELECT manager, COUNT(*) AS c FROM process_node_plans "
                       "WHERE project_id = %s "
                       "  AND process_order BETWEEN %s AND %s "
                       "  AND manager IS NOT NULL")
                sql += _month_scope("", month, args)
                sql += " GROUP BY manager"
                cursor.execute(sql, tuple(args))
                row_counts = {str(r["manager"]).strip(): int(r["c"]) for r in cursor.fetchall()}

            # 复用当前已持有的连接（见 get_manager_monthly_plan_map 的 conn 参数说明：
            # 池化后同一请求内再取第 2 条连接，在极端并发下会排队，故共享同一连接）
            plan_map = get_manager_monthly_plan_map(project_id, conn, month=month)
            return [
                {
                    "manager": nm,
                    "monthly_plan": int(plan_map.get(nm, 0)),
                    "plan_rows": int(row_counts.get(nm, 0)),
                    "has_imported": int(row_counts.get(nm, 0)) > 0,
                }
                for nm in names
            ]
    finally:
        conn.close()


def upsert_node_actual(project_id: int, node_plan_id: int, process_name: str,
                       actual_qty: int, report_date: str,
                       manager: str | None = None) -> None:
    """插入或更新节点实际完成套数（唯一键 uk_proj_node，同节点可重复修改）。

    多负责人（v6.0）：manager 记录该条实际完成归属的负责人，与对应 node_plan 行一致。
    uk_proj_node (project_id, node_plan_id) 已天然按负责人隔离（不同负责人有不同的 node_plan_id），
    故 manager 列在此作为冗余标注，便于单人视图直接过滤、无需回查 plan 表。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO node_actual_progress
                    (project_id, node_plan_id, process_name, actual_qty, report_date, manager)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    actual_qty = VALUES(actual_qty),
                    report_date = VALUES(report_date),
                    manager = VALUES(manager)
            """, (project_id, node_plan_id, str(process_name).strip(),
                  int(actual_qty or 0), str(report_date)[:10],
                  (str(manager).strip() if manager is not None else None)))
            conn.commit()
    finally:
        conn.close()


def upsert_manual_complete(project_id: int, complete_qty: int, complete_date: str,
                           manager: str | None = None) -> int:
    """手动完成：写入 99 痕迹行 **＋ 补全 11 道调度工序（计划+实际）**，返回 99 行的 node_plan_id。

    2026-11-12 用户口径（"手动完成 = 整套工序已完成"）：
      - 11 道调度工序（SCHEDULE_PROCESS_NAMES，order 1..11）各写一行计划：
        plan_date = 完成日期、plan_qty = 完成套数、manager = 归属负责人、
        **plan_month = 完成日期所属月**（必须写，否则跨月视图重复出现）；
      - 11 道工序同时写实际完成（actual_qty = 完成套数、report_date = 完成日期）；
      - 99 行继续保留（痕迹：区分"排产填的"与"手动补的"），plan_month 仍为 NULL；
      - 导入排产时 insert_node_plans 会删除 order 1..11 与 99 行 → 手动数据被整份覆盖（用户口径）。


    用于「提前完工但没有排产计划」的项目补录产出。语义：
    - process_name='附件安装'，process_order=99（区别于排产工序 1-11 与独立工序 90/91）
    - plan_qty 与 actual_qty **都写 complete_qty**：项目整体进度 progress_pct 的口径是
      附件安装 SUM(actual)/SUM(plan)（见 backend/app/core/db.py:296-303），只写 actual
      会让分母为 0、进度恒为 0。
    - 唯一键 uk_proj_proc_date (project_id, process_name, plan_date)：
      同一天重复提交 = **覆盖**（plan_qty 更新为本次值），不同日期 = 新增一行（累加）。
    - ⚠️ manager（v6.0 多负责人）：**必须写入**。出品排名的完成侧统计按
      ``pnp.manager IS NOT NULL`` 过滤并按 manager 归属（get_ranking_manager_rows_by_month），
      manager=NULL 的行会被排名整体漏掉（2026-09-03 修复的根因）。
      同日覆盖时同步更新 manager（管理员可改归属）。
    - 🔴 **月份归属（2026-10-10）**：99 行的 `plan_month` **刻意保持 NULL**（它没有「排产归属月」
      语义），月份归属改由 **plan_date（完成时间）所在月** 决定，读取侧
      `_month_scope` 专门为 99 行按 `DATE_FORMAT(plan_date,'%Y-%m')` 过滤。
      千万不要给它写 plan_month —— 那会与「排产第 9 道 附件安装行（order 10、同 process_name、
      同 plan_date）」撞唯一键，导致把排产行的 plan_qty 覆盖成手动完成套数。

    减少 / 纠正已录成套数（2026-10-10）：
      - **同日重复提交 = 覆盖** → 改小数值即「减少」；
      - 或先 `get_manual_completes()` 看到记录、再 `delete_manual_complete()` 整条删除。

    Args:
        project_id: 项目ID
        complete_qty: 完成套数（正整数，上限由路由层校验）
        complete_date: 完成日期 'YYYY-MM-DD'
        manager: 归属负责人（路由层推导：单负责人项目自动取 delivery_person；
                 多负责人项目必须显式指定）

    Returns:
        int: 写入/更新的 node_plan_id
    """
    complete_date = str(complete_date)[:10]
    qty = int(complete_qty or 0)
    mgr = (str(manager).strip() if manager else None) or None
    # 🔴 2026-11-12 用户口径：手动完成 = **整套工序都完成**
    #    11 道调度工序行必须带 plan_month（= 完成日期所属月），否则跨月视图会重复出现；
    #    99 行仍**刻意保持 plan_month = NULL**（它没有「排产归属月」语义，见下方说明）。
    plan_month = complete_date[:7]
    conn = get_connection()
    node_plan_id = 0
    schedule_rows: list[tuple[int, str]] = []
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO process_node_plans "
                    "(project_id, process_name, process_order, plan_date, plan_qty, manager) "
                f"VALUES (%s, %s, {MANUAL_COMPLETE_ORDER}, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE plan_qty = VALUES(plan_qty), manager = VALUES(manager)",
                (project_id, "附件安装", complete_date, qty, mgr),
            )
            node_plan_id = cursor.lastrowid
            if not node_plan_id:
                # ON DUPLICATE 走 UPDATE 分支时 lastrowid 可能为 0，回查取回 id
                # ⚠️ 必须带 process_order = 99：项目里可能同时存在排产工序行（process_name 同为
                #    「附件安装」）甚至 90/91 行，只按 (project, 附件安装, 日期) 回查会取错行。
                cursor.execute(
                    "SELECT id FROM process_node_plans "
                    "WHERE project_id=%s AND process_name=%s AND plan_date=%s "
                    "  AND process_order=%s AND manager <=> %s LIMIT 1",
                    (project_id, "附件安装", complete_date, MANUAL_COMPLETE_ORDER, mgr),
                )
                row = cursor.fetchone()
                node_plan_id = row['id'] if row else 0

            # ---- 补全 11 道调度工序（计划 + 实际，2026-11-12）----
            # 顺序/命名严格取 SCHEDULE_PROCESS_NAMES（= 排产模板列序），不手写字符串。
            for idx, pname in enumerate(SCHEDULE_PROCESS_NAMES, start=1):
                cursor.execute(
                    "INSERT INTO process_node_plans "
                        "(project_id, process_name, process_order, plan_date, plan_qty, "
                        " manager, plan_month) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE plan_qty = VALUES(plan_qty), "
                    "  manager = VALUES(manager), plan_month = VALUES(plan_month)",
                    (project_id, pname, idx, complete_date, qty, mgr, plan_month),
                )
                rid = cursor.lastrowid
                if not rid:
                    # UPDATE 分支 → 按唯一键回查（uk_proj_proc_date_mgr 含 plan_month_key）
                    cursor.execute(
                        "SELECT id FROM process_node_plans "
                        "WHERE project_id=%s AND process_name=%s AND plan_date=%s "
                        "  AND manager <=> %s AND plan_month <=> %s LIMIT 1",
                        (project_id, pname, complete_date, mgr, plan_month),
                    )
                    r = cursor.fetchone()
                    rid = r['id'] if r else 0
                if rid:
                    schedule_rows.append((int(rid), pname))
            conn.commit()
    finally:
        conn.close()

    # 99 行实际（痕迹行，必须保留：用于区分「排产填的」与「手动补的」）
    upsert_node_actual(project_id, node_plan_id, "附件安装", qty, complete_date, mgr)
    # 11 道工序实际完成（同日期、同负责人）
    for rid, pname in schedule_rows:
        upsert_node_actual(project_id, rid, pname, qty, complete_date, mgr)
    return node_plan_id


def get_manual_completes(project_id: int, month: str | None = None) -> list[dict]:
    """列出手动完成记录（process_order=99 占位行）及其实际完成量（供「手动完成」弹窗展示/修改）。

    month（可选）：'YYYY-MM' 时只返回「完成月」匹配的记录；None=全部。
        ⚠️ 归属月口径与读取过滤一致：99 行没有排产归属月，按 **plan_date（完成时间）所在月** 归属。

    Returns:
        list[dict]，每项：node_plan_id / plan_date / plan_qty / manager / actual_qty / report_date
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            sql = ("SELECT pnp.id AS node_plan_id, pnp.plan_date, pnp.plan_qty, pnp.manager, "
                   "       COALESCE(nap.actual_qty, 0) AS actual_qty, nap.report_date "
                   "FROM process_node_plans pnp "
                   "LEFT JOIN node_actual_progress nap ON nap.node_plan_id = pnp.id "
                   "WHERE pnp.project_id = %s AND pnp.process_order = %s")
            args: list = [project_id, MANUAL_COMPLETE_ORDER]
            if month and str(month).strip():
                sql += (" AND pnp.plan_date IS NOT NULL "
                        "AND DATE_FORMAT(pnp.plan_date, '%%Y-%%m') = %s")
                args.append(str(month).strip())
            sql += " ORDER BY pnp.plan_date DESC, pnp.id DESC"
            cursor.execute(sql, tuple(args))
            return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def delete_manual_complete(project_id: int, node_plan_id: int) -> int:
    """删除一条「手动完成」记录，**并级联删除同批手动补录的 11 道工序行**（2026-11-12 用户口径）。

    背景：手动完成现在会同时写「99 痕迹行 + 11 道调度工序行（计划+实际）」。
    只删 99 会让 11 道行残留 → 出现「记录删了但时间轴仍 11 道全绿」的假象。

    删除范围（🔴 三个条件**同时**满足才删，避免误删真排产）：
      ① ``project_id`` 相同；
      ② ``process_order BETWEEN 1 AND 11``（**绝不碰 90/91 独立工序**）；
      ③ ``plan_date = 99行的 plan_date`` **且** ``manager <=> 99行的 manager``（NULL 安全比较）。
    即：只删「与这条手动完成同日、同负责人」的那一批手动生成行。

    顺序：先删这批行的 ``node_actual_progress``（该表无 FK，手工清理避免孤儿行），
    再删计划行；最后删 99 行及其 actual。全过程**同一连接、同一事务**，
    异常时 rollback（要么全删、要么一条都不删，不会出现「11 道删了 99 没删」的中间态）。

    Args:
        project_id: 项目 ID
        node_plan_id: 99 痕迹行的 id

    Returns:
        int: 实际删除的**计划行数**（99 行 + 被级联的 1..11 行；0 = 不存在/不属于该项目/不是 99 行）
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            # ① 定位 99 行（不存在 → 直接 0，不产生任何写操作）
            cursor.execute(
                "SELECT id, plan_date, manager FROM process_node_plans "
                "WHERE id = %s AND project_id = %s AND process_order = %s",
                (int(node_plan_id), int(project_id), MANUAL_COMPLETE_ORDER),
            )
            row = cursor.fetchone()
            if not row:
                return 0
            plan_date = row["plan_date"]
            manager = row["manager"]

            # ② 找出同批手动补录的 1..11 行（三个条件同时卡）
            cursor.execute(
                "SELECT id FROM process_node_plans "
                "WHERE project_id = %s AND process_order BETWEEN %s AND %s "
                "  AND plan_date = %s AND manager <=> %s",
                (int(project_id), SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX, plan_date, manager),
            )
            batch_ids = [int(r["id"]) for r in cursor.fetchall()]
            cascade = 0
            if batch_ids:
                ph = ", ".join(["%s"] * len(batch_ids))
                # 先清实际完成（无 FK，避免孤儿行）
                cursor.execute(
                    f"DELETE FROM node_actual_progress WHERE project_id = %s AND node_plan_id IN ({ph})",
                    (int(project_id), *batch_ids),
                )
                # 再删计划行（再次带 order 1..11 约束，双保险）
                cursor.execute(
                    f"DELETE FROM process_node_plans WHERE project_id = %s AND id IN ({ph}) "
                    f"  AND process_order BETWEEN %s AND %s",
                    (int(project_id), *batch_ids, SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX),
                )
                cascade = int(cursor.rowcount or 0)

            # ③ 删 99 行及其 actual
            cursor.execute(
                "DELETE FROM process_node_plans "
                "WHERE id = %s AND project_id = %s AND process_order = %s",
                (int(node_plan_id), int(project_id), MANUAL_COMPLETE_ORDER),
            )
            deleted = int(cursor.rowcount or 0)
            if deleted:
                cursor.execute(
                    "DELETE FROM node_actual_progress "
                    "WHERE project_id = %s AND node_plan_id = %s",
                    (int(project_id), int(node_plan_id)),
                )
            conn.commit()
            return deleted + cascade
    except Exception:
        # 一致性兜底：任一步失败 → 整批回滚（不留「删了一半」的中间态）
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


# ---------- 节点异常记录：删除（2026-11 新增） ----------

def delete_exception_by_id(exception_id: int) -> int:
    """删除单条节点异常记录（异常记录表格「编辑」弹窗内的删除入口）。

    职责边界（🔴 只删一行，绝不连带其它表）：
      - 只删 ``node_exceptions`` 中 ``id = exception_id`` 的那一行；
      - **不动** ``node_actual_progress``（已填报的完成量是既成事实）；
      - **不动** ``process_node_plans``（计划行属排产，与异常无所有权关系）。
        删除异常 = 该异常的「暂停/延期重算」影响同时解除，判定层下一次读取自然回到
        无异常口径（判定逻辑本身不改，见 services/business_logic.py）。

    幂等：不存在 / 已被删除时返回 0（不抛异常，由路由层决定是否 404）。

    Args:
        exception_id: 异常记录主键（node_exceptions.id）

    Returns:
        int: 实际删除的行数（1 = 删除成功，0 = 不存在或已被删除）
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM node_exceptions WHERE id = %s",
                (int(exception_id),),
            )
            deleted = int(cursor.rowcount or 0)
            conn.commit()
            return deleted
    finally:
        conn.close()


# ---------- 按段填报（v7.1 行级化，node_segment_progress） ----------

def upsert_node_segment(project_id: int, node_plan_id: int,
                        segment_total: int, segment_done: int) -> None:
    """按段填报（行级化）：写入/更新某套（计划行）的分段进度（总段数/已完成段数）。

    - 段数唯一挂在计划行 node_plan_id 上（唯一键 uk_node_seg），同套重复提交 = **覆盖**；
    - 负责人维度不单独存——计划行 process_node_plans 自带 manager；
    - 排产重导删除计划行时段数随 FK 级联清理（重导=重排）；
    - 独立记录，不折算、不写 actual_qty，联动校验/出品排名/进度百分比零影响。

    Args:
        project_id: 项目ID（冗余标注，供行级隔离/级联删除）
        node_plan_id: 计划行ID（路由层已校验存在且属于该项目+该工序）
        segment_total: 总段数（正整数，路由层已校验 1..99）
        segment_done: 已完成段数（路由层已校验 0 <= done <= total）
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO node_segment_progress "
                    "(project_id, node_plan_id, segment_total, segment_done) "
                "VALUES (%s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE "
                    "segment_total = VALUES(segment_total), "
                    "segment_done = VALUES(segment_done)",
                (int(project_id), int(node_plan_id),
                 int(segment_total or 0), int(segment_done or 0)),
            )
            conn.commit()
    finally:
        conn.close()


def delete_node_segment(project_id: int, node_plan_id: int) -> int:
    """删除某套（计划行）的按段填报记录 —— 「取消按段提报」用。

    - 只删 node_segment_progress 里该计划行的**分段进度记录**，一行最多一条（uk_node_seg）；
    - **不动** process_node_actuals：actual_qty / report_date 是既成事实，取消按段提报
      只是不再按段显示与判定，状态回落到按 actual_qty 的常规口径（由 backend 判定层自然完成）；
    - 不存在的记录 → 返回 0（幂等：重复点击不会报错）；
    - 计划行是否属于该项目/该工序由路由层校验（含大区隔离），此处只按 id + project_id 双条件删除，
      避免任何跨项目误删。

    Args:
        project_id: 项目ID（与 node_plan_id 一起作为删除条件，双重校验）
        node_plan_id: 计划行ID

    Returns:
        实际删除的行数（0 表示本来就没有按段记录）
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            affected = cursor.execute(
                "DELETE FROM node_segment_progress WHERE project_id = %s AND node_plan_id = %s",
                (int(project_id), int(node_plan_id)),
            )
            conn.commit()
            return int(affected or 0)
    finally:
        conn.close()


def get_node_segments(project_id: int) -> list[dict]:
    """查询项目全部按段填报行（行级化）：返回 node_plan_id/segment_total/segment_done。"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, project_id, node_plan_id, segment_total, segment_done, updated_at "
                "FROM node_segment_progress WHERE project_id = %s",
                (int(project_id),),
            )
            return list(cursor.fetchall())
    finally:
        conn.close()


def get_node_segments_batch(project_ids: list[int]) -> dict[int, dict[int, tuple[int, int]]]:
    """批量查询多个项目的按段填报行（避免项目列表 N+1 查询）。

    Returns:
        {project_id: {node_plan_id: (segment_total, segment_done)}}
        空入参 → {}
    """
    ids = [int(x) for x in (project_ids or []) if x is not None]
    if not ids:
        return {}
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            placeholders = ",".join(["%s"] * len(ids))
            cursor.execute(
                f"SELECT project_id, node_plan_id, segment_total, segment_done "
                f"FROM node_segment_progress WHERE project_id IN ({placeholders})",
                tuple(ids),
            )
            out: dict[int, dict[int, tuple[int, int]]] = {}
            for row in cursor.fetchall():
                pid = int(row["project_id"])
                out.setdefault(pid, {})[int(row["node_plan_id"])] = (
                    int(row["segment_total"] or 0), int(row["segment_done"] or 0),
                )
            return out
    finally:
        conn.close()


def save_independent_fill(project_id: int, process_name: str,
                          fill_qty: int, report_date: str,
                          manager: str | None = None) -> int:
    """独立工序（累计完成/累计发运）每次填报：按日期 find-or-create node_plan + upsert actual。

    - 同一天再次填报：更新该日那条 actual（不会产生新行）
    - 不同天填报：INSERT 新 node_plan（plan_date=report_date, plan_qty=fill_qty）+ 新 actual
    - 原 NULL-date 占位行（由 sync_independent_plans 创建）始终保留，作为「合同总数」分母

    多负责人（v6.0）：manager 非 None 时，find-or-create 与 upsert 都限定在该负责人名下，
    保证不同负责人同一天的填报各自独立、互不覆盖。

    Args:
        project_id: 项目ID
        process_name: 工序名（必须是 INDEPENDENT_PROCESS_NAMES 之一）
        fill_qty: 本次填报数量（delta，不是累计）
        report_date: 'YYYY-MM-DD' 字符串
        manager: 归属负责人姓名；None=不区分负责人

    Returns:
        int: 受影响的 node_plan_id
    """
    if process_name not in INDEPENDENT_PROCESS_NAMES:
        raise ValueError(f"非独立工序不支持逐日报表：{process_name}")
    mgr_val = str(manager).strip() if manager is not None else None
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            find_sql = (
                "SELECT id FROM process_node_plans "
                "WHERE project_id=%s AND process_name=%s AND plan_date=%s"
            )
            find_args: list = [project_id, process_name, report_date]
            if manager is not None:
                find_sql += " AND manager <=> %s"
                find_args.append(mgr_val)
            find_sql += " LIMIT 1"
            cursor.execute(find_sql, tuple(find_args))
            row = cursor.fetchone()
            if row:
                node_plan_id = row['id']
            else:
                process_order = 90 if process_name == INDEPENDENT_PROCESS_NAMES[0] else 91
                cursor.execute(
                    "INSERT INTO process_node_plans "
                        "(project_id, process_name, process_order, plan_date, plan_qty, manager) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (project_id, process_name, process_order, report_date, int(fill_qty), mgr_val),
                )
                node_plan_id = cursor.lastrowid
            cursor.execute("""
                INSERT INTO node_actual_progress
                    (project_id, node_plan_id, process_name, actual_qty, report_date, manager)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    actual_qty = actual_qty + VALUES(actual_qty),
                    report_date = VALUES(report_date),
                    manager = VALUES(manager)
            """, (project_id, node_plan_id, process_name, int(fill_qty), report_date, mgr_val))
            # 同日重复填报 = **累加**（用户 2026-11 反馈：填 14 后再填 4 变成只剩 4）。
            # 🔴 原先是 `actual_qty = VALUES(actual_qty)`（覆盖），与界面文案
            #    「每次填写本次新增套数（不是累计总数）」矛盾。
            #    现在 actual_qty 累加；同日 node_plan.plan_qty 同步累加，保持「该日新增合计」口径一致。
            #    需要「改写某日数量」时走 move_independent_fill_date(new_qty=...)，
            #    该入口是绝对赋值、不是累加。
            cursor.execute("""
                UPDATE process_node_plans
                   SET plan_qty = plan_qty + %s
                 WHERE id = %s
            """, (int(fill_qty), node_plan_id))
            conn.commit()
            return node_plan_id
    finally:
        conn.close()


def move_independent_fill_date(project_id: int, process_name: str,
                               node_plan_id: int, new_report_date: str,
                               new_qty: int | None = None) -> int:
    """独立工序（累计完成/累计发运）「已完成」记录改日期/数量（管理员用，后端兜底移动）。

    - 语义是**移动**该条记录的日期（改 node_plan.plan_date + actual.report_date），
      不是 find-or-create——避免复制出一条新记录导致累计翻倍。
    - 目标日期已有另一条记录 → **合并**：把源记录 actual_qty 累加到目标行，删除源行。
    - 目标日期无记录 → 直接改源行 plan_date + report_date。
    - new_qty 非 None：管理员同时修改了数量 → 用新数量替代源行 DB 值（合并累加/移动更新都用它），
      并同步 plan_qty 与 actual_qty 保持一致（独立工序记录行 plan_qty = 当次填报量）。

    Args:
        project_id: 项目ID
        process_name: 工序名（必须是 INDEPENDENT_PROCESS_NAMES 之一）
        node_plan_id: 要移动的「已完成」记录行 id
        new_report_date: 目标日期 'YYYY-MM-DD'
        new_qty: 新数量（管理员改了数量时传入；只改日期时传 None）

    Returns:
        int: 移动/合并后存活的 node_plan_id
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            # 1) 源行必须存在且属于该项目+工序
            cursor.execute(
                "SELECT id, plan_qty FROM process_node_plans "
                "WHERE id=%s AND project_id=%s AND process_name=%s",
                (node_plan_id, project_id, process_name),
            )
            src = cursor.fetchone()
            if not src:
                raise ValueError(f"独立工序记录 {node_plan_id} 不存在（project={project_id}, process={process_name}）")
            # 2) 源记录的实际数量：管理员传了新数量则优先用新值，否则用 DB 源行 actual（兜底 plan_qty）
            if new_qty is not None:
                src_qty = int(new_qty)
            else:
                cursor.execute(
                    "SELECT actual_qty FROM node_actual_progress "
                    "WHERE node_plan_id=%s AND project_id=%s",
                    (node_plan_id, project_id),
                )
                src_act = cursor.fetchone()
                src_qty = int(src_act["actual_qty"] if src_act else src["plan_qty"] or 0)
            # 3) 目标日期是否已有另一条记录
            cursor.execute(
                "SELECT id FROM process_node_plans "
                "WHERE project_id=%s AND process_name=%s AND plan_date=%s AND id != %s LIMIT 1",
                (project_id, process_name, new_report_date, node_plan_id),
            )
            tgt = cursor.fetchone()
            if tgt:
                # 合并：qty 累加到目标行（actual + plan 同步），删除源行（actual + plan）
                cursor.execute(
                    "UPDATE node_actual_progress SET actual_qty=actual_qty+%s, report_date=%s "
                    "WHERE node_plan_id=%s AND project_id=%s",
                    (src_qty, new_report_date, tgt["id"], project_id),
                )
                cursor.execute(
                    "UPDATE process_node_plans SET plan_qty=plan_qty+%s WHERE id=%s",
                    (src_qty, tgt["id"]),
                )
                cursor.execute("DELETE FROM node_actual_progress WHERE node_plan_id=%s", (node_plan_id,))
                cursor.execute("DELETE FROM process_node_plans WHERE id=%s", (node_plan_id,))
                conn.commit()
                return tgt["id"]
            # 4) 无冲突：移动（改 plan_date；数量有变则同步 plan_qty + actual_qty）
            if new_qty is not None:
                cursor.execute(
                    "UPDATE process_node_plans SET plan_date=%s, plan_qty=%s WHERE id=%s",
                    (new_report_date, src_qty, node_plan_id),
                )
                cursor.execute(
                    "UPDATE node_actual_progress SET report_date=%s, actual_qty=%s "
                    "WHERE node_plan_id=%s AND project_id=%s",
                    (new_report_date, src_qty, node_plan_id, project_id),
                )
            else:
                cursor.execute(
                    "UPDATE process_node_plans SET plan_date=%s WHERE id=%s",
                    (new_report_date, node_plan_id),
                )
                cursor.execute(
                    "UPDATE node_actual_progress SET report_date=%s "
                    "WHERE node_plan_id=%s AND project_id=%s",
                    (new_report_date, node_plan_id, project_id),
                )
            conn.commit()
            return node_plan_id
    finally:
        conn.close()



def get_node_actuals(project_id: int) -> dict:
    """获取项目全部节点实际进度，返回 {node_plan_id: {"actual_qty": int, "report_date": date}}。"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT node_plan_id, actual_qty, report_date FROM node_actual_progress
                WHERE project_id = %s
            """, (project_id,))
            return {
                int(row['node_plan_id']): {
                    "actual_qty": int(row['actual_qty'] or 0),
                    "report_date": row['report_date'],  # 保持原类型（date 或 str）
                }
                for row in cursor.fetchall()
            }
    finally:
        conn.close()


def _chunked(seq: list[int], size: int = 900) -> list[list[int]]:
    """把 id 列表切成固定大小的分片，规避 MySQL 单语句 IN 占位符上限（65535）。"""
    return [seq[i:i + size] for i in range(0, len(seq), size)]


def get_schedule_month_summary(project_id: int, manager: str | None = None) -> dict:
    """项目的「排产月份分布」概览（v7.4 排产按月隔离的展示口径）。

    只统计排产工序白名单行（process_order 1..11），回答三个问题：
      - 该项目**哪些月份**导入过排产？各多少行？（months / last_plan_month）
      - 该项目还剩多少「未标注月」的历史排产行？（legacy_rows → 首次按月导入会被接管）
    手动完成占位行 99 与独立工序 90/91 不属于排产计划，不计入。

    Returns:
        {"months": {'YYYY-MM': 行数}, "last_plan_month": str|None, "legacy_rows": int}
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            sql = ("SELECT plan_month, COUNT(*) AS c FROM process_node_plans "
                   "WHERE project_id = %s AND process_order BETWEEN %s AND %s")
            args: list = [project_id, SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX]
            if manager is not None:
                sql += " AND manager <=> %s"
                args.append(str(manager).strip())
            sql += " GROUP BY plan_month"
            cursor.execute(sql, tuple(args))
            months: dict[str, int] = {}
            legacy = 0
            for r in cursor.fetchall():
                if r["plan_month"]:
                    months[str(r["plan_month"])] = int(r["c"])
                else:
                    legacy = int(r["c"])
            return {
                "months": months,
                "last_plan_month": max(months) if months else None,
                "legacy_rows": legacy,
            }
    finally:
        conn.close()


def get_node_plans_batch(project_ids: list[int],
                         month: str | None = None) -> dict[int, list[dict]]:
    """批量查询多个项目的工序节点计划，返回 {project_id: [plan, ...]}（消除列表页 N+1）。

    按 900 分片执行 IN 查询，规避 MySQL 单语句占位符上限。
    month（v7.4）：按月隔离——只取「该月导入的行 ∪ 未标注月行」，None=不限定月份。
    ⚠️ 项目列表的「整体进度 / 风险」由本结果聚合，忘记传 month 会让跨月行相加、进度虚高。
    """
    if not project_ids:
        return {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            result: dict[int, list[dict]] = {}
            for chunk in _chunked(project_ids):
                fmt = ",".join(["%s"] * len(chunk))
                args: list = list(chunk)
                sql = (f"SELECT * FROM process_node_plans "
                       f"WHERE project_id IN ({fmt})")
                sql += _month_scope("", month, args)
                sql += " ORDER BY project_id, process_order, plan_date"
                cur.execute(sql, tuple(args))
                for row in cur.fetchall():
                    d = dict(row)
                    result.setdefault(int(d["project_id"]), []).append(d)
        return result
    finally:
        conn.close()


def get_node_actuals_batch(project_ids: list[int]) -> dict[int, dict]:
    """批量查询多个项目节点实际进度，返回 {project_id: {node_plan_id: {actual_qty, report_date}}}。

    按 900 分片执行 IN 查询，规避 MySQL 单语句占位符上限。
    """
    if not project_ids:
        return {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            result: dict[int, dict] = {}
            for chunk in _chunked(project_ids):
                fmt = ",".join(["%s"] * len(chunk))
                cur.execute(f"""
                    SELECT project_id, node_plan_id, actual_qty, report_date
                    FROM node_actual_progress
                    WHERE project_id IN ({fmt})
                """, chunk)
                for row in cur.fetchall():
                    pid = int(row["project_id"])
                    result.setdefault(pid, {})[int(row["node_plan_id"])] = {
                        "actual_qty": int(row["actual_qty"] or 0),
                        "report_date": row["report_date"],
                    }
        return result
    finally:
        conn.close()


def get_attachment_plans_by_month(month_start: str, month_end: str, month: str | None = None,
                                  big_area_person: str | None = None) -> list[dict]:
    """取某月内所有『具备验收』工序节点计划（＋手动完成 99 行；出品排名统计源）。

    2026-11 口径变更：完成判定工序由「附件安装」改为「具备验收」（COMPLETION_PROCESS_NAME）；
    手动完成占位行（process_order=99）虽仍叫「附件安装」，但它是补录凭据，必须一并取出。
    

    month 传入时约束项目 created_at 月份（调度令月份口径，三页联动一致），并带回 delivery_person。
    big_area_person 非 None 时追加 ``AND p.big_area_person = %s``（大区行级隔离）。
    month（v7.4）：同时叠加排产归属月作用域（该月 ∪ 未标注月）——
    同一 (项目, 计划日) 可能同时存在其他月份导入的行，不隔离会重复计数；
    「手动完成」占位行（plan_month NULL）始终可见。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            sql = """
                SELECT pnp.id, pnp.project_id, pnp.process_name, pnp.plan_date, pnp.plan_qty,
                       p.delivery_person
                FROM process_node_plans pnp
                JOIN projects p ON pnp.project_id = p.id
                WHERE (pnp.process_name = %s
                       OR (pnp.process_order = %s AND NOT EXISTS (
                             SELECT 1 FROM process_node_plans c
                             WHERE c.project_id = pnp.project_id
                               AND c.process_order BETWEEN %s AND %s
                               AND c.plan_month = DATE_FORMAT(pnp.plan_date, '%%Y-%%m')
                               AND c.manager <=> pnp.manager)))
                  AND pnp.plan_date >= %s AND pnp.plan_date < %s
            """
            params: list = [COMPLETION_PROCESS_NAME, MANUAL_COMPLETE_ORDER,
                            SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX, month_start, month_end]
            if month:
                sql += " AND DATE_FORMAT(p.created_at, '%%Y-%%m') = %s"
                params.append(month)
            if big_area_person:
                sql += " AND p.big_area_person = %s"
                params.append(big_area_person)
            sql += _month_scope("pnp.", month, params)
            cur.execute(sql, tuple(params))
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def get_actuals_by_node_ids(node_ids: list[int]) -> dict:
    """批量取节点实际进度，返回 {node_plan_id: actual_qty}（消除 N+1）。

    按 900 分片执行 IN 查询，规避 MySQL 单语句占位符上限。
    """
    if not node_ids:
        return {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            result: dict[int, int] = {}
            for chunk in _chunked(node_ids):
                fmt = ",".join(["%s"] * len(chunk))
                cur.execute(f"""
                    SELECT node_plan_id, actual_qty
                    FROM node_actual_progress
                    WHERE node_plan_id IN ({fmt})
                """, chunk)
                for r in cur.fetchall():
                    result[int(r["node_plan_id"])] = int(r["actual_qty"] or 0)
            return result
    finally:
        conn.close()


def split_plan_evenly(total_plan: int, names: list[str]) -> dict[str, int]:
    """把「项目月计划套数（调度令）」按负责人**均分**：``Σ各人 == total_plan`` 恒成立。

    用户口径（2026-12-03 21:29）：「该排名表展示采用的数据为调度令的数据，但实际完成套数
    采用排产计划中验收的数据」。即 **计划套数来自调度令**，与排产行的 plan_qty 无关 ——
    排产行只用来判断「该项目本月有没有排产 / 哪些负责人参与」。

    拆分规则：
      - 单负责人 → 全额
      - 多负责人 → ``base = total // n``，余数 ``r = total % n`` 分摊给**前 r 个人**（各 +1），
        即 6 ÷ 3 → 2/2/2；5 ÷ 2 → 3/2（按 delivery_person 顺序，前者多拿 1 套）

    Args:
        total_plan: 项目月计划套数（可为 0；负数按 0 处理）
        names: 负责人列表（``split_managers(delivery_person)`` 的结果，已去重保序）

    Returns:
        dict[str, int]: ``{负责人: 计划套数}``；``names`` 为空时返回 ``{}``
    """
    total = max(0, int(total_plan or 0))
    uniq: list[str] = []
    for nm in names or []:
        nm = str(nm or "").strip()
        if nm and nm not in uniq:
            uniq.append(nm)
    if not uniq:
        return {}
    n = len(uniq)
    base, rem = divmod(total, n)
    return {nm: base + (1 if idx < rem else 0) for idx, nm in enumerate(uniq)}


def get_project_month_plan(project_id: int, plan_month: str | None = None,
                          conn=None) -> int:
    """取项目「某月的计划套数」（调度令口径）：优先 ``dispatch_records.monthly_plan``，
    否则回退 ``projects.monthly_plan``（与排名第 1 步的 ``COALESCE(d.monthly_plan, p.monthly_plan)`` 同源）。

    Args:
        project_id: 项目 ID
        plan_month: 'YYYY-MM'；None/空 = 不加调度令月份条件（只用 projects.monthly_plan）
        conn: 可选的已持有连接（传入则不关闭，由调用方负责）

    Returns:
        int: 计划套数（0 表示未设置）
    """
    own = conn is None
    conn = get_connection() if own else conn
    m = str(plan_month).strip()[:7] if plan_month and str(plan_month).strip() else None
    try:
        with conn.cursor() as cur:
            if m:
                cur.execute(
                    "SELECT COALESCE(d.monthly_plan, p.monthly_plan, 0) AS plan "
                    "FROM projects p LEFT JOIN dispatch_records d "
                    "       ON d.project_id = p.id AND d.plan_month = %s "
                    "WHERE p.id = %s",
                    (m, int(project_id)),
                )
            else:
                cur.execute("SELECT COALESCE(monthly_plan, 0) AS plan FROM projects WHERE id = %s",
                            (int(project_id),))
            row = cur.fetchone()
            return int(row["plan"] or 0) if row else 0
    finally:
        if own:
            conn.close()


def get_delivery_persons_by_projects(project_ids: list[int]) -> dict[int, str]:
    """批量取项目交付负责人：{project_id: delivery_person}（跳过空负责人）。

    按 900 分片执行 IN 查询，规避 MySQL 单语句占位符上限。
    """
    if not project_ids:
        return {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            result: dict[int, str] = {}
            for chunk in _chunked(project_ids):
                fmt = ",".join(["%s"] * len(chunk))
                cur.execute(f"""
                    SELECT id, delivery_person FROM projects
                    WHERE id IN ({fmt})
                """, chunk)
                for r in cur.fetchall():
                    if r["delivery_person"]:
                        result[int(r["id"])] = str(r["delivery_person"]).strip()
            return result
    finally:
        conn.close()


def get_all_plans_by_month_and_person(month_start: str, month_end: str, person: str,
                                      big_area_person: str | None = None,
                                      month: str | None = None) -> list[dict]:
    """取某负责人当月全部工序节点计划（含项目名/机号/厂家，供逾期/提前明细）。

    big_area_person 非 None 时追加 ``AND p.big_area_person = %s``（大区行级隔离）。

    month（v7.4.x，语义已收紧）：排产归属月作用域 = **仅统计该排产归属月导入的行**，
    即严格 ``n.plan_month = month``，``plan_month IS NULL`` 的「未标注月」历史残留行
    **一律排除**。此前沿用 ``_month_scope``（该月 ∪ 未标注月），会把上几个月导入、
    仅 plan_date 落在本月的 legacy 行一并放行进「逾期/提前明细」详情页（用户 2026-10
    反馈的 bug）。此处刻意不复用 ``_month_scope``，以免改动它而波及其它读路径。
    month 为空/None 时保持原行为：不加任何月份条件（跨月汇总）。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # 多负责人（v6.0）：person 现按「单个负责人姓名」解释。
            # 匹配：该负责人名下行（n.manager = person），或旧数据未拆分时
            # 整项目归属（n.manager IS NULL 且 p.delivery_person = person）。
            sql = """
                SELECT n.id, n.project_id, n.process_name, n.plan_date, n.plan_qty,
                       p.project_name, p.machine_type, p.factory_name
                FROM process_node_plans n
                JOIN projects p ON p.id = n.project_id
                WHERE (n.manager = %s OR (n.manager IS NULL AND p.delivery_person = %s))
                  AND n.plan_date >= %s AND n.plan_date < %s
            """
            params: list = [person, person, month_start, month_end]
            if big_area_person:
                sql += " AND p.big_area_person = %s"
                params.append(big_area_person)
            # 详情页月份口径收紧：严格按排产归属月过滤，NULL（未标注月）不匹配。
            # ``<=>`` 为 NULL-safe 等值：plan_month IS NULL 时结果为 0（假）→ 被排除。
            m = str(month).strip() if month else ""
            if m:
                sql += " AND n.plan_month <=> %s"
                params.append(m)
            sql += " ORDER BY p.id, n.process_order, n.plan_date"
            cur.execute(sql, tuple(params))
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def get_ranking_manager_rows_by_month(month: str,
                                      big_area_person: str | None = None,
                                      today: str | None = None) -> list[dict]:
    """出品排名（v6.0 多负责人）：返回当月每个 (项目 × 负责人) 的计划/完成明细行。

    与 get_ranking_summary_by_month 的区别：后者按 delivery_person 原样聚合成一行
    （如「张三/李四」算一个人）；本函数按 '/' 拆分后，每位负责人各占一行，
    使出品排名能把多位负责人的数据分别展示、分别排名。

    口径：
      - manager：delivery_person 按 '/' 拆分后的单个姓名（去重保序）；
        若 delivery_person 为空/脏数据，则回退为原样单人（保持旧行为，不丢数据）。
      - total_plan：该负责人申报的本月计划数（project_manager_plans.monthly_plan）；
        单人项目且未申报时，回退用项目本月计划数（向后兼容旧数据）。
      - total_actual：该负责人名下『具备验收』实际完成量之和（2026-11 口径；手动完成 99 行同样计入）。
      - today_actual（v7.8）：其中「最后一次填报日期 = today」那部分实际完成量之和，
        即该 (项目 × 负责人) 今日新增的完成套数（供前端 ↑ 箭头提示）。`today` 为 None →
        该字段恒为 0（行为与改动前完全一致，不影响任何既有数字/口径）。
        ⚠️ today 必须由 **Python 侧 business_today()** 传入，SQL 中禁止 CURDATE()
        （服务器时区与业务时区 Asia/Shanghai 可能不一致）。
      - project_id / delivery_person / project_monthly_plan：便于上层追溯与前端展示。

    🔴 **当月项目口径（与 core/db.get_projects_filtered 严格一致）**：
    `projects.created_at 年月 = month` **∪** `dispatch_records.plan_month = month`。
    仅用 created_at 会让「跨月延续项目」（8/9 月已建档、本月又进调度令 → 走 upsert 的
    UPDATE 分支、created_at 不变）整批漏掉，导致排名与「生产进度总览 / 项目列表」数字打架
    （实测生产 2026-10：仅 created_at → 39 项目 / 13 负责人 / 计划 109 / 完成 0；
    正确应为 51 项目 / 14 负责人 / 计划 169 / 完成 14）。
    命中快照的项目用**该月快照**的 monthly_plan 作为计划数（同一项目跨月各月互不覆盖，
    历史月份也才能显示当月口径，而不是被最新一次导入覆盖后的值）。

    big_area_person 非 None 时追加大区行级隔离。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            ba_sql = " AND p.big_area_person = %s" if big_area_person else ""
            # 占位符顺序必须与 SQL 文本一致：① LEFT JOIN 的快照月份 ② WHERE 的 created_at 月份
            # ③ EXISTS 的排产归属月（仅 month 有值时出现）
            params: list = [month, month]

            # 🔴 2026-12-03 修（用户反馈：按负责人导入 12 月排产后，3 个负责人计划套数显示 0）：
            #    第 1 步「当月项目」原判据只有 created_at 月 ∪ 该月调度令记录，**漏掉「该月有排产行」**。
            #    按月隔离上线后，项目完全可以「9/10/11 月建档、12 月才导入排产」（且当月没有调度令记录），
            #    这类项目进不了集合 → 负责人拿不到 project 行 → total_plan=0 / 完成率显示「—」。
            #    故补一条 `EXISTS(该月有真实排产行 order 1..11)`；它只「加项目」不「减项目」，
            #    且 EXISTS 写在 WHERE 里不会造成行重复（不会虚增 plan_qty）。
            sched_exists_sql = ""
            if month:
                # ⚠️ 与 `get_month_schedule_project_ids`（项目列表 / 手动完成守卫）**同一判据**：
                #    「该月有真实排产行」必须**排除手动完成补出来的 1..11 行**
                #    （同 project + plan_date + manager 存在 99 痕迹行 → 那是补录，不是排产上传）。
                #    否则会出现：手工完成的项目在列表里不算本月、在排名里却算本月 →
                #    Σ排名 ≠ Σ列表（QA 复核 D2 构造出的边界）。
                sched_exists_sql = (
                    "   OR EXISTS (\n"
                    "        SELECT 1 FROM process_node_plans n\n"
                    "        WHERE n.project_id = p.id\n"
                    "          AND n.process_order BETWEEN 1 AND 11\n"
                    "          AND n.plan_month = %s\n"
                    "          AND NOT EXISTS (\n"
                    "              SELECT 1 FROM process_node_plans c\n"
                    "              WHERE c.project_id = n.project_id\n"
                    "                AND c.process_order = 99\n"
                    "                AND c.plan_date = n.plan_date\n"
                    "                AND c.manager <=> n.manager)\n"
                    "      )\n"
                )
                params.append(month)
            if big_area_person:
                params.append(big_area_person)

            # 1) 当月项目：created_at 年月 ∪ dispatch_records.plan_month ∪ 该月有排产行
            cur.execute(f"""
                SELECT p.id AS project_id,
                       p.delivery_person,
                       COALESCE(d.monthly_plan, p.monthly_plan) AS project_monthly_plan
                FROM projects p
                LEFT JOIN dispatch_records d
                       ON d.project_id = p.id
                      AND d.plan_month = %s
                WHERE (DATE_FORMAT(p.created_at, '%%Y-%%m') = %s
                       OR d.id IS NOT NULL
{sched_exists_sql}                      )
                  AND p.delivery_person IS NOT NULL AND TRIM(p.delivery_person) <> ''
                  AND p.delivery_person NOT REGEXP '^[0-9]+$'
                  {ba_sql}
                ORDER BY p.id
            """, params)
            projects = [dict(r) for r in cur.fetchall()]
            if not projects:
                return []

            pids = [int(p["project_id"]) for p in projects]
            ph = ", ".join(["%s"] * len(pids))

            # 2) 各负责人申报的本月计划数
            # 🔴 2026-12-03：project_manager_plans 已加 plan_month 维度 → 读「该月申报」∪「NULL 历史申报」，
            #    同一 (项目, 负责人) 同时存在两种时 **当月优先**（NULL 只作兜底）。
            #    参数顺序：pids（IN 占位）在前，month 在末尾。
            cur.execute(f"""
                SELECT project_id, manager, monthly_plan, plan_month
                FROM project_manager_plans
                WHERE project_id IN ({ph})
                  AND (plan_month = %s OR plan_month IS NULL)
                ORDER BY project_id, manager, (plan_month IS NULL) ASC
            """, list(pids) + [month])
            declared: dict[tuple[int, str], int] = {}
            for r in cur.fetchall():
                key = (int(r["project_id"]), str(r["manager"]).strip())
                if key in declared:
                    continue              # 当月行已写入（NULL 兜底行排在后）→ 忽略
                declared[key] = int(r["monthly_plan"] or 0)

            # 3) 各负责人名下『具备验收』实际完成量（2026-11 口径；含手动完成 99 行）
            #    判定条件 = process_name == COMPLETION_PROCESS_NAME **OR** process_order == 99：
            #    99 行是「提前完工但无排产计划」的补录凭据（其 process_name 仍是「附件安装」），
            #    排除它会让纯手动完成的项目在排名里显示 0 套。
            #    v7.4：叠加排产归属月作用域（该月 ∪ 未标注月），避免其他月份导入的
            #    同名工序行与手动完成占位行共同存在时把完成量重复计入。
            #    v7.8：同一条 SQL 附带算出「今日新增」（report_date = today 的那部分），
            #    保证今日增量与被统计范围（项目集合 / 月份作用域 / 工序 / 负责人归属）完全一致。
            #    ⚠️ 占位符顺序：CASE 在 SELECT 列表里 → 它的参数必须排在最前（pids / 月份之后不成立）。
            today_arg: list = []
            today_select = ""
            if today:
                today_select = (", SUM(CASE WHEN nap.report_date = %s THEN nap.actual_qty ELSE 0 END)"
                                " AS today_actual")
                today_arg.append(str(today)[:10])
            #    ⚠️ 占位符顺序必须与 SQL 文本一致：today_select → pids → 完成口径常量 → 月份作用域
            actual_args: list = (today_arg + list(pids)
                                 + [COMPLETION_PROCESS_NAME, MANUAL_COMPLETE_ORDER,
                                    SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX])
            actual_month_sql = _month_scope("pnp.", month, actual_args)
            cur.execute(f"""
                SELECT pnp.project_id, pnp.manager, SUM(nap.actual_qty) AS total_actual
                       {today_select}
                FROM process_node_plans pnp
                JOIN node_actual_progress nap ON nap.node_plan_id = pnp.id
                WHERE pnp.project_id IN ({ph})
                  AND (pnp.process_name = %s
                       OR (pnp.process_order = %s AND NOT EXISTS (
                             SELECT 1 FROM process_node_plans c
                             WHERE c.project_id = pnp.project_id
                               AND c.process_order BETWEEN %s AND %s
                               AND c.plan_month = DATE_FORMAT(pnp.plan_date, '%%Y-%%m')
                               AND c.manager <=> pnp.manager)))
                  AND pnp.manager IS NOT NULL
                  {actual_month_sql}
                GROUP BY pnp.project_id, pnp.manager
            """, tuple(actual_args))
            # {(project_id, manager): {'total': int, 'today': int}}
            actuals: dict[tuple[int, str], dict] = {}
            for r in cur.fetchall():
                actuals[(int(r["project_id"]), str(r["manager"]).strip())] = {
                    "total": int(r["total_actual"] or 0),
                    "today": int(r.get("today_actual") or 0),
                }

            # 4) 拆分并组装 (项目 × 负责人) 行
            rows: list[dict] = []
            for p in projects:
                pid = int(p["project_id"])
                raw_person = str(p["delivery_person"] or "").strip()
                names = split_managers(raw_person) or ([raw_person] if raw_person else [])
                proj_plan = int(p["project_monthly_plan"] or 0)
                # 🔴 2026-12-03 用户口径修正：**计划套数来自调度令**（项目月计划），按负责人拆分。
                #    · 有申报（人工在「多负责人管理」填的，或导入时回写的）→ 用申报值；
                #    · 无申报 → **均分兜底**（单人也走这条，等于全额），不再是 0。
                #    这样同一项目 Σ(各人 total_plan) == 项目月计划（除非有人工申报造成偏离）。
                share = split_plan_evenly(proj_plan, names)
                for nm in names:
                    key = (pid, nm)
                    plan = declared[key] if key in declared else share.get(nm, 0)
                    act = actuals.get(key) or {}
                    rows.append({
                        "project_id": pid,
                        "delivery_person": raw_person,
                        "project_monthly_plan": proj_plan,
                        "manager": nm,
                        "total_plan": plan,
                        "total_actual": int(act.get("total") or 0),
                        # v7.8：今日新增完成套数（today 未传时恒为 0）
                        "today_actual": int(act.get("today") or 0),
                    })
            return rows
    finally:
        conn.close()


def get_ranking_summary_by_month(month: str, big_area_person: str | None = None) -> list[dict]:
    """出品排名总览：按交付负责人汇总「当月(调度令月份=projects.created_at 年月)」项目。

    口径（与「生产进度总览」页面联动一致）：
    - 累计计划套数 total_plan = SUM(projects.monthly_plan)（项目级「本月计划出品」之和，
      对应生产进度总览页面各项目「本月计划」列的总和）
    - 累计完成套数 total_actual = SUM(具备验收节点 actual_qty + 手动完成 99 行 actual_qty)（2026-11 口径）
    - project_count = 当月项目数

    big_area_person 非 None 时追加 ``AND p.big_area_person = %s``（大区行级隔离）。
    排除 delivery_person 为空 / 纯数字（脏数据），避免汇总失真。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            ba_sql = " AND p.big_area_person = %s" if big_area_person else ""
            # v7.4：完成侧按月隔离的 WHERE 片段（占位符落在 act 子查询内，参数顺序见下方 params）
            _ph: list = []
            act_month_sql = _month_scope("pnp.", month, _ph)
            act_month_args = list(_ph)      # [] 或 [month]
            sql = f"""
                SELECT plan.delivery_person,
                       plan.total_plan,
                       plan.project_count,
                       COALESCE(act.total_actual, 0) AS total_actual
                FROM (
                    SELECT p.delivery_person,
                           SUM(p.monthly_plan) AS total_plan,
                           COUNT(*) AS project_count
                    FROM projects p
                    WHERE DATE_FORMAT(p.created_at, '%%Y-%%m') = %s
                      AND p.delivery_person IS NOT NULL AND TRIM(p.delivery_person) <> ''
                      AND p.delivery_person NOT REGEXP '^[0-9]+$'
                      {ba_sql}
                    GROUP BY p.delivery_person
                ) plan
                LEFT JOIN (
                    SELECT p.delivery_person, SUM(nap.actual_qty) AS total_actual
                    FROM projects p
                    JOIN process_node_plans pnp ON pnp.project_id = p.id
                         AND (pnp.process_name = '{COMPLETION_PROCESS_NAME}'
                              OR (pnp.process_order = {MANUAL_COMPLETE_ORDER} AND NOT EXISTS (
                                    SELECT 1 FROM process_node_plans c
                                    WHERE c.project_id = pnp.project_id
                                      AND c.process_order BETWEEN {SCHEDULE_ORDER_MIN} AND {SCHEDULE_ORDER_MAX}
                                      AND c.plan_month = DATE_FORMAT(pnp.plan_date, '%%Y-%%m')
                                      AND c.manager <=> pnp.manager)))
                    JOIN node_actual_progress nap ON nap.node_plan_id = pnp.id
                    WHERE DATE_FORMAT(p.created_at, '%%Y-%%m') = %s
                      AND p.delivery_person IS NOT NULL AND TRIM(p.delivery_person) <> ''
                      AND p.delivery_person NOT REGEXP '^[0-9]+$'
                      {ba_sql}
                      {act_month_sql}
                    GROUP BY p.delivery_person
                ) act ON act.delivery_person = plan.delivery_person
                ORDER BY plan.total_plan DESC
            """
            params = [month]
            if big_area_person:
                params.append(big_area_person)
            params.append(month)
            if big_area_person:
                params.append(big_area_person)
            # v7.4：完成侧同样按排产归属月隔离（该月 ∪ 未标注月）
            params.extend(act_month_args)
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


# ============================================================
# 计划外完成（v7.9）：非本月调度令、人工录入的额外完成套数
# ------------------------------------------------------------
# 表 extra_completions：id / month CHAR(7) / manager / project_name /
#                      machine_type / qty / created_at / created_by
# 口径（用户 2026-11 确认，不得自由发挥）：
#   · month = 录入时选中的月份，**只影响该月**的排名与 KPI；
#   · 行的 total_actual = 原实绩 + SUM(qty WHERE month=查询月 AND manager=该负责人)；
#   · completion_rate = (原实绩 + 额外) ÷ 累计计划 —— **只加分子、不动分母**（可能 >100%）；
#   · 排名按含额外后的完成率重排；KPI「累计完成套数」与「计划外完成套数」同步含额外。
# ============================================================
def add_extra_completion(month: str, manager: str, project_name: str,
                         machine_type: Optional[str], qty: int,
                         created_by: Optional[str] = None) -> int:
    """新增一条「计划外完成」记录 → 返回新行 id。

    Args:
        month: 归属月 'YYYY-MM'（只影响该月的排名/KPI）
        manager: 负责人（自由文本，须与排名行一致才会计入）
        project_name: 项目名称（自由填写，允许不在 projects 表）
        machine_type: 机型（可为 None）
        qty: 额外完成套数（调用方保证 > 0；DB 层不做业务校验）
        created_by: 操作人用户名

    Returns:
        int: 新记录主键 id
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO extra_completions "
                "(month, manager, project_name, machine_type, qty, created_by) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (str(month), str(manager).strip(), str(project_name).strip(),
                 (str(machine_type).strip() if machine_type else None),
                 int(qty), created_by),
            )
            new_id = cur.lastrowid
        conn.commit()
        # ⚠️ 不做 dashboard KPI 缓存失效：排序/完成率是每次请求现算（无缓存），
        #    首页 KPI 也不含计划外完成口径（extra 只影响「出品排名」页）。
        return int(new_id)
    finally:
        conn.close()


def update_extra_completion(extra_id: int, month: str, qty: int) -> bool:
    """修改一条「计划外完成」的套数 → 是否命中并更新。

    🔴 必须同时传 month，且与记录自身 month 一致才更新：
       防止前端月份被切走后误改到别的月的数据（跨月误改会污染两个月的排名/KPI）。
       月份不一致时 ``rowcount = 0``，调用方据此返回 404。

    Args:
        extra_id: 记录主键 id
        month: 归属月 'YYYY-MM'（调用方已规范化）
        qty: 修正后的套数（调用方保证 > 0；DB 层不做业务校验）

    Returns:
        bool: True = 命中并成功更新；False = id 不存在或月份不匹配
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE extra_completions SET qty = %s WHERE id = %s AND month = %s",
                (int(qty), int(extra_id), str(month)),
            )
            affected = cur.rowcount
        conn.commit()
        # ⚠️ 与 add_extra_completion 同理：排名/KPI 每次请求现算（无缓存），不需失效缓存。
        return int(affected or 0) > 0
    finally:
        conn.close()


def delete_extra_completion(extra_id: int, month: str) -> bool:
    """删除一条「计划外完成」记录 → 是否命中并删除。

    🔴 同样带 month 双条件（与 update 同一道防线）：月份不匹配 → 不删，
       返回 False 让调用方回 404，防止前端月份被切走后误删别的月的记录。

    Args:
        extra_id: 记录主键 id
        month: 归属月 'YYYY-MM'（调用方已规范化）

    Returns:
        bool: True = 命中并删除；False = id 不存在或月份不匹配
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM extra_completions WHERE id = %s AND month = %s",
                (int(extra_id), str(month)),
            )
            affected = cur.rowcount
        conn.commit()
        # 与 add/update 同理：排名与 KPI 每次请求现算，无缓存需失效。
        return int(affected or 0) > 0
    finally:
        conn.close()


def list_extra_completions(month: str, manager: Optional[str] = None) -> list[dict]:
    """当月「计划外完成」记录（按录入时间倒序；供详情弹窗明细 / 管理追溯）。

    Args:
        month: 'YYYY-MM'
        manager: 可选，按负责人过滤（详情弹窗只看某位负责人）；None = 当月全部

    Returns:
        list[dict]: [{id, month, manager, project_name, machine_type, qty, created_at, created_by}]
    """
    sql = ("SELECT id, month, manager, project_name, machine_type, qty, "
           "created_at, created_by FROM extra_completions WHERE month = %s")
    args: list = [str(month)]
    mgr = (str(manager).strip() if manager is not None else "")
    if mgr:
        sql += " AND manager = %s"
        args.append(mgr)
    sql += " ORDER BY created_at DESC, id DESC"
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(args))
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def get_extra_qty_by_manager(month: str) -> dict[str, int]:
    """当月「计划外完成」按负责人汇总 → ``{manager: total_qty}``（**一次 GROUP BY**）。

    ⚠️ 刻意不按负责人逐条查（那是 N+1）；调用方（排名）只读一次。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT manager, SUM(qty) AS qty FROM extra_completions "
                "WHERE month = %s GROUP BY manager",
                (str(month),),
            )
            return {str(r["manager"]).strip(): int(r["qty"] or 0) for r in cur.fetchall()}
    finally:
        conn.close()


def get_extra_qty_today_by_manager(month: str, today: str) -> dict[str, int]:
    """当月「计划外完成」中**录入日期 = today** 的按负责人汇总 → ``{manager: qty}``。

    用途（2026-10-30 用户要求）：出品排名的「当天 ↑ 增长标识」——
    **判据是 ``DATE(created_at) = today``**，次日自动消失；**不是**当月累计量。
    （数字本身仍含当月全部额外，只有这个标识按天判断。）

    一次 GROUP BY，不随负责人数增加查询；``month`` 与 ``today`` 都走参数绑定，
    不用 ``CURDATE()``（业务时区与库时区可能不一致）。

    Args:
        month: 'YYYY-MM'
        today: 'YYYY-MM-DD'（业务今天，由调用方传入）

    Returns:
        dict[str, int]: 录入日为 today 的额外完成套数；无记录返回空 dict
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT manager, SUM(qty) AS qty FROM extra_completions "
                "WHERE month = %s AND DATE(created_at) = %s GROUP BY manager",
                (str(month), str(today)[:10]),
            )
            return {str(r["manager"]).strip(): int(r["qty"] or 0) for r in cur.fetchall()}
    finally:
        conn.close()


def get_extra_qty_total(month: str) -> int:
    """当月「计划外完成」合计套数（KPI 用；与各行 extra_qty 之和一致）。"""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(qty), 0) AS q FROM extra_completions WHERE month = %s",
                (str(month),),
            )
            row = cur.fetchone()
            return int((row or {}).get("q") or 0)
    finally:
        conn.close()


# ============================================================
# 用户表（v5.0：大区行级数据隔离）
# users.username = 大区名（与 Excel 严格一致）；admin 的 big_area_name 为空
# ============================================================

def upsert_user(username: str, password_hash: str, role: str,
                big_area_name: str = '', status: str = 'active') -> int:
    """插入或更新用户（唯一键 username）。

    已存在时仅更新 big_area_name 与 status='active'（保留原密码哈希，不重置）。
    返回用户 id。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO users (username, password_hash, role, big_area_name, status)
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    big_area_name = VALUES(big_area_name),
                    status = 'active'
            """, (username, password_hash, role, big_area_name, status))
            conn.commit()
            cursor.execute("SELECT id FROM users WHERE username = %s", (username,))
            row = cursor.fetchone()
            return int(row['id']) if row else 0
    finally:
        conn.close()


def get_user_by_username(username: str) -> Optional[dict]:
    """按用户名查询用户（不存在返回 None）。"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM users WHERE username = %s", (username,))
            row = cursor.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


def get_user_by_id(uid: int) -> Optional[dict]:
    """按 id 查询用户（不存在返回 None）。"""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM users WHERE id = %s", (uid,))
            row = cursor.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


# ============================================================
# 提报情况总览（v7.6）：当月日期 × 负责人 矩阵的聚合事实
# ============================================================
def get_submission_board_aggregates(month_start: str, month_end: str,
                                   big_area_person: Optional[str] = None) -> dict:
    """「提报情况总览」矩阵所需的**原始事实**（2026-11 起不再在 SQL 侧按计划日聚合）。

    只读，不写任何表。**固定 3 条 SQL**（与人数/天数无关，无 N+1）：
      ① plan_rows      —— 该月排产行明细（含 node_id / plan_qty / 是否已有 actual>0）
      ② reports        —— 该月每个 (负责人, 填报日) 的填报记录数（聚合）
      ③ exception_rows —— 本批项目的**全部**异常原始行（供计数 + 有效计划日锚点共用）

    🔴 为什么不再在 SQL 里聚合计划：用户 2026-11 要求「按异常重算后的**有效计划日**
    eff_plan_date 判定」，eff 由 ``build_time_rules``（闸门 + 异常锚点）算出，SQL 无法表达 →
    由 ``ranking_service`` 计算 eff 后再聚合。原 ① plans / ④ plan_units 已合并为 plan_rows。

    口径（用户 2026-11 确认，**取代 2026-10 的自然月口径**）：
      - 🔴 **当月排产计划不隔月**：一行属于「查询月 M」当且仅当 **双条件同时成立**
          ``plan_month = M``（严格相等，``NULL`` 不匹配）
          ``AND plan_date ∈ [M-01, 次月 01)``
        四组事实（plan_rows / reports / exceptions / 覆盖计算）**统一**按此过滤：
          · 上月导入、日期落到本月 → **不算本月**（plan_month 不符）
          · 本月导入、日期落在往月（含异常延期到本月的工序）→ **不算本月**（plan_date 不符）
          · ``plan_month IS NULL`` 的历史行 → **一律不计入任何月**
        取舍说明：用户明确「每个月都会重新上传排产计划」，故历史未标注月行不再兜底计入；
        若将来需要兼容历史行，**必须另立口径**，不要在此处悄悄放宽（会重新出现隔月脏数据）。
        ⚠️ plan_rows 的日期区间过滤用的是**排产原始 plan_date**（用于圈定「本月排产行」）；
        真正的**格子归属日**由服务层用 eff_plan_date 决定（eff 跑到月外的行不落入本月任何格子）。
      - 计划：``process_node_plans``，``plan_qty > 0`` 才计为「当天有计划」。
      - 计划行白名单：``process_order BETWEEN 1 AND 11``（排产工序），这是排除非排产行的
        **唯一依据**——两类非排产行都必须靠它排除，不能靠「plan_date IS NULL」：
          · 独立工序（累计完成总数 90 / 累计发运总数 91）：``sync_independent_plans`` 建的
            占位行 plan_date 为 NULL，**但**每日填报走的 ``save_independent_fill`` 会插入
            plan_date = 填报日期、plan_qty > 0 的 90/91 行（见 database.py save_independent_fill），
            日期区间挡不住这类行；
          · 「手动完成」占位行（process_order=99）：plan_date 是完成日期，同样有日期与数量。
      - 填报：``node_actual_progress`` 必须 **join 计划行**（``project_id`` + ``node_plan_id``）
        后才能判断归属月——沿用上面同一套「plan_month + plan_date 区间 + 白名单」过滤，
        否则「本月填报上月积压行」会被错算进本月。负责人取 ``nap.manager``，为空时回退
        计划行的 ``manager``。
      - 异常：``node_exceptions.created_at`` 的日期部分落在该自然月（**提报时间**，不是 plan_date），
        **并且**其计划行满足同一套归属过滤（``created_at`` 区间与 plan 归属**两者都要满足**）。
        ``node_exceptions`` 无 manager 字段，必须 join ``process_node_plans`` 取 manager；
        计划行已不存在的历史异常无法判断归属月 → 不计入（宁可少算，不可错算）。
      - 大区隔离：``projects.big_area_person = %s``（admin 传 None 看全量）。

    同一 (项目, 工序) 的重复行用 ``COUNT(DISTINCT project_id|process_name)`` 去重，不会虚增节点数。

    Args:
        month_start: 'YYYY-MM-01'（含）
        month_end:   下月 1 日 'YYYY-MM-01'（不含）
        big_area_person: 大区负责人；None = 全量（admin / 全区哨兵）

    Returns:
        dict: {
          'plan_rows': [{'manager','project_id','process_name','node_id','plan_date','plan_qty','has_actual'}],
          'reports': [{'manager','d'(date),'cnt'}],
          'exception_rows': [{'id','project_id','node_id','process_name','plan_date','status',
                              'closed_at','planned_close_date','created_at'}],
        }
        ⚠️ 2026-11：**不再在 SQL 侧按 plan_date 聚合**。用户要求「按异常重算后的有效计划日
        （eff_plan_date）判定」，而 eff 依赖闸门/异常锚点（build_time_rules），SQL 算不出来。
        故本函数只提供**原始事实**，由 ``ranking_service`` 计算 eff 并聚合（plans / plan_units
        两组聚合已合并为 plan_rows；异常也改为返回原始行，供计数与锚点共用，避免重复查询）。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            ba_sql = " AND p.big_area_person = %s" if big_area_person else ""
            # 排产归属月（严格相等）。2026-11 用户口径：本页必须「当月排产计划不隔月」，
            # 四组聚合统一叠加 `plan_month = 查询月`，与 plan_date 的自然月区间构成**双条件**：
            #   · 上月导入、日期落到本月 → 不算本月（plan_month 不符）
            #   · 本月导入、日期落在往月 → 不算本月（plan_date 不符）
            #   · plan_month IS NULL 的历史行 → **一律不计入任何月**（用户明确「每月都会重传排产」，
            #     该取舍已在 docstring 写明；如需兼容历史行，必须另立口径，不能在此放宽）
            month_key = str(month_start)[:7]

            # ① 计划行事实（2026-11 重构：**不再按 plan_date 在 SQL 里聚合**）
            #    用户口径：提报总览必须按「异常重算后的有效计划日 eff_plan_date」判定，
            #    与工序详情（node_service.enrich_rows 用 eff_plan_date、原值留在 plan_date_plan）一致。
            #    eff_plan_date 依赖闸门/异常锚点（build_time_rules），SQL 算不出来 →
            #    这里只取**原始行**，由服务层（ranking_service）替换日期后再聚合。
            #    过滤条件与旧版一致（plan_month 严格相等 + 自然月区间 + 白名单 + 负责人非空 + 大区），
            #    **刻意不再过滤 plan_qty**：plan_qty<=0 的行仍用于「该负责人本月有排产行」。
            plan_args: list = [month_start, month_end, month_key, SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX]
            if big_area_person:
                plan_args.append(big_area_person)
            cur.execute(f"""
                SELECT n.manager AS manager,
                       n.project_id AS project_id,
                       n.process_name AS process_name,
                       n.id AS node_id,
                       n.plan_date AS plan_date,
                       n.plan_qty AS plan_qty,
                       EXISTS (SELECT 1 FROM node_actual_progress a
                                WHERE a.project_id = n.project_id
                                  AND a.node_plan_id = n.id
                                  AND a.actual_qty > 0) AS has_actual
                FROM process_node_plans n
                JOIN projects p ON p.id = n.project_id
                WHERE n.plan_date >= %s AND n.plan_date < %s
                  AND n.plan_month = %s
                  AND n.manager IS NOT NULL AND TRIM(n.manager) <> ''
                  AND n.process_order BETWEEN %s AND %s
                  {ba_sql}
                ORDER BY CONVERT(n.manager USING gbk), n.plan_date, n.id
            """, tuple(plan_args))
            plan_rows = [dict(r) for r in cur.fetchall()]

            # ② 填报事实（report_date = 当天；manager 优先取填报行自身归属）
            # 🔴 2026-11：必须 **join 计划行**并套用同一套归属过滤（plan_month + plan_date
            #    区间 + 白名单），否则无法判断这条填报属于哪个月的排产：本月填报上月积压行、
            #    或本月填报「下月导入」的行，都会被错误算进本月。join 条件用 (project_id, node_plan_id)。
            #    ⚠️ 本组**不随 eff_plan_date 改动**：填报看的是「操作发生日」，只决定它落在哪天格子。
            rep_args: list = [month_start, month_end, month_key, month_start, month_end,
                              SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX]
            if big_area_person:
                rep_args.append(big_area_person)
            cur.execute(f"""
                SELECT COALESCE(NULLIF(TRIM(nap.manager), ''), n.manager) AS manager,
                       nap.report_date AS d,
                       COUNT(*) AS cnt
                FROM node_actual_progress nap
                JOIN projects p ON p.id = nap.project_id
                JOIN process_node_plans n
                  ON n.project_id = nap.project_id AND n.id = nap.node_plan_id
                WHERE nap.report_date >= %s AND nap.report_date < %s
                  AND n.plan_month = %s
                  AND n.plan_date >= %s AND n.plan_date < %s
                  AND n.process_order BETWEEN %s AND %s
                  {ba_sql}
                GROUP BY COALESCE(NULLIF(TRIM(nap.manager), ''), n.manager), nap.report_date
            """, tuple(rep_args))
            reports = [dict(r) for r in cur.fetchall()]

            # ③ 异常原始行（2026-11 重构）：一次性取回**本批项目**的全部异常行，
            #    供服务层同时用于两件事，避免重复查询：
            #      (a) 「当天有异常提报」计数（按 created_at 日期，join 计划行取 manager）；
            #      (b) 有效计划日 eff_plan_date 的异常锚点（build_exception_anchors）。
            #    ⚠️ 这里**不加 created_at 月份过滤**（锚点需要历史全量异常），
            #       月份/归属过滤由服务层按 (a) 的口径施加。
            project_ids = sorted({int(r["project_id"]) for r in plan_rows})
            exception_rows: list = []
            if project_ids:
                for i in range(0, len(project_ids), 500):
                    chunk = project_ids[i:i + 500]
                    fmt = ",".join(["%s"] * len(chunk))
                    cur.execute(f"""
                        SELECT e.id AS id, e.project_id AS project_id, e.node_id AS node_id,
                               e.process_name AS process_name, e.plan_date AS plan_date,
                               e.status AS status, e.closed_at AS closed_at,
                               e.planned_close_date AS planned_close_date,
                               e.created_at AS created_at
                        FROM node_exceptions e
                        WHERE e.project_id IN ({fmt})
                    """, tuple(chunk))
                    exception_rows.extend(dict(r) for r in cur.fetchall())

            return {"plan_rows": plan_rows, "reports": reports,
                    "exception_rows": exception_rows}
    finally:
        conn.close()


# ============================================================
# 提报情况总览 · 人工覆盖（v7.7 新增，submission_board_overrides）
# ============================================================
# 语义：**覆盖记录，不是翻转**（用户 2026-10 确认）。
#   - 无记录              → 走自动判定（当天有计划且未填报/未提报异常 → ×）
#   - override_type='missed'  → 强制 ×（即使当天有填报/异常也判为未按时）
#   - override_type='on_time' → 强制留空（即使自动判定为漏报也清除 ×）
#   同一格再次操作到「无记录」= DELETE 该行，恢复自动判定（必须可逆）。
#
# 可编辑范围（业务侧校验，见 app/services/ranking_service.py）：
#   仅 ``has_plan = true``（当天有计划）且 ``judged = true``（日期 ≤ 昨天）的格子，
#   因为「无计划」谈不上未按时、「今天/未来」尚未判定。
SUBMISSION_OVERRIDE_MISSED = 'missed'
SUBMISSION_OVERRIDE_ON_TIME = 'on_time'
SUBMISSION_OVERRIDE_AUTO = 'auto'
SUBMISSION_OVERRIDE_TYPES = (SUBMISSION_OVERRIDE_MISSED, SUBMISSION_OVERRIDE_ON_TIME)
SUBMISSION_OVERRIDE_ACTIONS = SUBMISSION_OVERRIDE_TYPES + (SUBMISSION_OVERRIDE_AUTO,)


def _stat_date_str(value) -> str:
    """把 date / datetime / 'YYYY-MM-DD HH:MM:SS' 统一成 'YYYY-MM-DD'（空值返回 ''）。"""
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d')
    if isinstance(value, date):
        return value.strftime('%Y-%m-%d')
    return str(value).strip()[:10]


def get_submission_overrides(month_start: str, month_end: str) -> dict[tuple[str, str], str]:
    """取某自然月内「提报情况总览」的人工覆盖记录 → ``{(manager, 'YYYY-MM-DD'): override_type}``。

    只读。区间口径与 ``get_submission_board_aggregates`` 完全一致：
    ``stat_date >= month_start AND stat_date < month_end``（左闭右开）。
    同一 (manager, stat_date) 由唯一键 ``uk_mgr_date`` 保证只有一行。

    Args:
        month_start: 'YYYY-MM-01'（含）
        month_end:   下月 1 日 'YYYY-MM-01'（不含）

    Returns:
        dict: {(manager, 'YYYY-MM-DD'): 'missed' | 'on_time'}；无记录时返回空 dict。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT manager, stat_date, override_type FROM submission_board_overrides "
                "WHERE stat_date >= %s AND stat_date < %s",
                (month_start, month_end),
            )
            out: dict[tuple[str, str], str] = {}
            for r in cursor.fetchall():
                mgr = str(r.get('manager') or '').strip()
                ds = _stat_date_str(r.get('stat_date'))
                ov = str(r.get('override_type') or '').strip()
                if mgr and ds and ov in SUBMISSION_OVERRIDE_TYPES:
                    out[(mgr, ds)] = ov
            return out
    finally:
        conn.close()


def get_submission_override_records(month_start: str, month_end: str) -> list[dict]:
    """取某自然月内的人工覆盖**明细行**（含操作人与操作时间，供前端 tooltip 展示）。

    与 ``get_submission_overrides`` 是同一张表的两种视图：本函数多带
    ``updated_by`` / ``updated_at``，用于「人工调整为…（操作人 时间）」提示；
    上者是纯映射，供矩阵合并时 O(1) 查表。二者口径（区间/过滤条件）必须保持一致。

    Returns:
        list[dict]: [{'manager','date','override_type','updated_by','updated_at'}]
    """
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT manager, stat_date, override_type, updated_by, updated_at "
                "FROM submission_board_overrides "
                "WHERE stat_date >= %s AND stat_date < %s "
                "ORDER BY stat_date, manager",
                (month_start, month_end),
            )
            rows: list[dict] = []
            for r in cursor.fetchall():
                mgr = str(r.get('manager') or '').strip()
                ds = _stat_date_str(r.get('stat_date'))
                ov = str(r.get('override_type') or '').strip()
                if not mgr or not ds or ov not in SUBMISSION_OVERRIDE_TYPES:
                    continue
                updated_at = r.get('updated_at')
                if isinstance(updated_at, datetime):
                    updated_at = updated_at.strftime('%Y-%m-%d %H:%M')
                elif updated_at:
                    updated_at = str(updated_at)[:16]
                else:
                    updated_at = ''
                rows.append({
                    'manager': mgr,
                    'date': ds,
                    'override_type': ov,
                    'updated_by': str(r.get('updated_by') or '').strip(),
                    'updated_at': updated_at,
                })
            return rows
    finally:
        conn.close()


# ---------- 提报漏报快照（2026-11-16：判定后固化，后续补报不撤销） ----------
# 用户口径：「当天存在未提报情况被记录在该表后就不会消失，即使后续对该工序进行了提报」。
# 设计：访问 board 时**惰性回填**当月「昨天及更早」的漏报判定 → 落库；出数读快照 ∪ 人工覆盖。
# 唯一键 uk_date_node (stat_date, node_plan_id) 保证幂等（同一格反复判定不会新增行）。


def get_submission_miss_snapshots(month_start: str, month_end: str) -> list[dict]:
    """取某月已固化的漏报快照（供矩阵判定「这格曾经漏报过」）。

    Args:
        month_start: 'YYYY-MM-01'（含）
        month_end:   下月 1 日（不含）

    Returns:
        list[dict]: [{'stat_date','manager','project_id','process_name','node_plan_id'}]
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT stat_date, manager, project_id, process_name, node_plan_id "
                "FROM submission_miss_snapshots "
                "WHERE stat_date >= %s AND stat_date < %s "
                "ORDER BY stat_date, manager",
                (month_start, month_end),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def save_submission_miss_snapshots(rows: list[dict]) -> int:
    """批量写入漏报快照（**幂等**：唯一键冲突即忽略，重复访问不会新增行）。

    Args:
        rows: [{'stat_date','project_id','manager','process_name','node_plan_id'}]

    Returns:
        int: 实际新增的行数（0 = 全部已存在 / 入参为空）
    """
    if not rows:
        return 0
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT IGNORE INTO submission_miss_snapshots "
                "(stat_date, project_id, manager, process_name, node_plan_id) "
                "VALUES (%s, %s, %s, %s, %s)",
                [
                    (str(r["stat_date"])[:10], int(r["project_id"]),
                     (str(r["manager"]).strip() if r.get("manager") else None),
                     str(r["process_name"]), int(r["node_plan_id"]))
                    for r in rows
                ],
            )
            inserted = int(cur.rowcount or 0)
            conn.commit()
            return max(0, inserted)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def clear_submission_miss_snapshots(stat_date: str | None = None,
                                   manager: str | None = None,
                                   month_start: str | None = None,
                                   month_end: str | None = None) -> int:
    """清除漏报快照（管理员「特殊情况手动调整」用）。

    三种粒度，按传入参数自动选择：
      - ``stat_date`` + ``manager`` → 只清「某天某负责人」的固化记录（前端单元格入口）；
      - ``stat_date``（无 manager）  → 清某天的全部负责人；
      - ``month_start``/``month_end`` → 清整月（运维兜底）。

    Returns:
        int: 删除行数
    """
    conds: list[str] = []
    args: list = []
    if stat_date:
        conds.append("stat_date = %s")
        args.append(str(stat_date)[:10])
    if manager:
        conds.append("manager <=> %s")
        args.append(str(manager).strip())
    if month_start and month_end:
        conds.append("stat_date >= %s AND stat_date < %s")
        args.extend([str(month_start)[:10], str(month_end)[:10]])
    if not conds:
        return 0
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM submission_miss_snapshots WHERE " + " AND ".join(conds),
                tuple(args),
            )
            deleted = int(cur.rowcount or 0)
            conn.commit()
            return deleted
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def save_submission_overrides(items: list[dict], updated_by: str = '') -> dict:
    """批量保存「提报情况总览」人工覆盖（单事务，整批成功或整批回滚）。

    语义（覆盖记录，不是翻转）：
      - ``action='missed'``  → UPSERT override_type='missed'（本格强制 × 且无法再次改期）
      - ``action='on_time'`` → UPSERT override_type='on_time'（本格强制留空、清除 ×）
      - ``action='auto'``    → DELETE 该 (manager, stat_date) 行，恢复自动判定
    唯一键 ``uk_mgr_date (manager, stat_date)`` 保证重复提交幂等，不会产生重复行。

    Args:
        items: [{'manager': str, 'date': 'YYYY-MM-DD', 'action': 'missed'|'on_time'|'auto'}]
               非法条目（manager 空 / 日期空 / action 未知）静默跳过——
               严格校验在服务层（``ranking_service.save_submission_board_overrides``）完成，
               本层只负责落库，避免把 HTTP 语义渗进数据访问层。
        updated_by: 操作人用户名（写入 updated_by 列，可空）

    Returns:
        dict: {'upserted': int, 'deleted': int}（按**入参条数**计，不含被跳过的非法条目）
    """
    upserts: list[tuple[str, str, str, Optional[str]]] = []
    deletes: list[tuple[str, str]] = []
    operator = str(updated_by or '').strip() or None

    for it in items or []:
        row = it or {}
        mgr = str(row.get('manager') or '').strip()
        ds = _stat_date_str(row.get('date') or row.get('stat_date'))
        action = str(row.get('action') or '').strip()
        if not mgr or not ds or action not in SUBMISSION_OVERRIDE_ACTIONS:
            continue
        if action == SUBMISSION_OVERRIDE_AUTO:
            deletes.append((mgr, ds))
        else:
            upserts.append((mgr, ds, action, operator))

    if not upserts and not deletes:
        return {'upserted': 0, 'deleted': 0}

    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            # ① 恢复自动判定：先删，避免同一批里「先删后插」顺序造成的语义歧义
            for chunk in _chunked(deletes, size=500):
                placeholders = ','.join(['(%s, %s)'] * len(chunk))
                flat: list = [v for pair in chunk for v in pair]
                cursor.execute(
                    "DELETE FROM submission_board_overrides "
                    f"WHERE (manager, stat_date) IN ({placeholders})",
                    tuple(flat),
                )
            # ② 强制标记：单条多值 UPSERT（重复提交同一格只更新、不新增行）
            for chunk in _chunked(upserts, size=500):
                cursor.executemany(
                    "INSERT INTO submission_board_overrides "
                    "(manager, stat_date, override_type, updated_by) "
                    "VALUES (%s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE override_type = VALUES(override_type), "
                    "updated_by = VALUES(updated_by), updated_at = NOW()",
                    chunk,
                )
            conn.commit()
            return {'upserted': len(upserts), 'deleted': len(deletes)}
    except pymysql.err.ProgrammingError as exc:
        # 1146 Table doesn't exist：目标库未执行 v7.7 DDL。
        # 写操作**不降级**（否则会静默丢数据），转成可读的运行时错误由路由层转 503。
        conn.rollback()
        if getattr(exc, 'args', [None])[0] == 1146:
            raise RuntimeError(
                "表 submission_board_overrides 不存在：请先执行 "
                "backend/scripts/migrate_v77_submission_board_overrides.py"
                f"（原始错误：{exc}）"
            ) from exc
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ============================================================
# 问题管控看板（v7.10，2026-11）
# ------------------------------------------------------------
# 数据源：**复用 node_exceptions**（工序里提报的异常），不新建业务表；
# 仅新增 node_exceptions.severity（high/medium/low，默认 medium）。
# 字段映射：项目名 ← projects.project_name；来源部门 ← projects.big_area_person（大区）；
#          问题描述 ← reason_detail；责任人 ← handler；解决时间 ← planned_close_date；
#          当前状态 ← status（pending 计划中 / processing 执行中 / closed 已完成）。
# 按月口径与「异常记录」一致：DATE_FORMAT(created_at,'%Y-%m') = month。
# ============================================================
ISSUE_SEVERITIES = ("high", "medium", "low")
ISSUE_STATUSES = ("pending", "processing", "closed")


def get_issue_board_rows(month: Optional[str] = None, status: Optional[str] = None,
                         severity: Optional[str] = None,
                         project_id: Optional[int] = None,
                         keyword: Optional[str] = None,
                         big_area_person: Optional[str] = None,
                         today: Optional[str] = None) -> list[dict]:
    """问题管控看板：**一条 SQL** 取当月异常 + 项目名/大区（无 N+1）。

    排序（用户要求「高风险/超期优先」）：
      ① 超期未关闭优先（status<>'closed' 且 planned_close_date < today）
      ② severity 高 > 中 > 低
      ③ 解决时间升序（无解决时间的排最后）
      ④ id 升序（稳定排序，避免同条件抖动）

    Args:
        month: 'YYYY-MM'（按 **created_at 提报月**，与异常记录页同口径）；None = 全部
        status: pending / processing / closed
        severity: high / medium / low
        project_id: 单项目过滤
        keyword: 模糊匹配（项目名 / 问题描述 / 工序 / 责任人）
        big_area_person: 大区隔离（None = 全量，admin）
        today: 基准日 'YYYY-MM-DD'（由调用方传入，禁止 SQL 里 CURDATE）

    Returns:
        list[dict]: 每行含 id / project_id / project_name / area / process_name /
            reason_detail / severity / handler / planned_close_date / status /
            created_at / closed_at / set_seq
    """
    sql = (
        "SELECT e.id AS id, e.project_id AS project_id, p.project_name AS project_name, "
        "       p.big_area_person AS area, e.process_name AS process_name, "
        "       e.reason_detail AS reason_detail, e.severity AS severity, "
        "       e.handler AS handler, e.planned_close_date AS planned_close_date, "
        "       e.status AS status, e.created_at AS created_at, e.closed_at AS closed_at, "
        "       e.set_seq AS set_seq "
        "FROM node_exceptions e JOIN projects p ON p.id = e.project_id "
        "WHERE 1=1"
    )
    args: list = []
    m = str(month).strip()[:7] if month else ""
    if m:
        sql += " AND DATE_FORMAT(e.created_at, '%%Y-%%m') = %s"
        args.append(m)
    if status:
        sql += " AND e.status = %s"
        args.append(str(status).strip())
    if severity:
        sql += " AND e.severity = %s"
        args.append(str(severity).strip())
    if project_id:
        sql += " AND e.project_id = %s"
        args.append(int(project_id))
    if big_area_person:
        sql += " AND p.big_area_person = %s"
        args.append(big_area_person)
    kw = str(keyword).strip() if keyword else ""
    if kw:
        like = f"%{kw}%"
        sql += (" AND (p.project_name LIKE %s OR e.reason_detail LIKE %s"
                " OR e.process_name LIKE %s OR e.handler LIKE %s)")
        args.extend([like, like, like, like])
    today_s = str(today)[:10] if today else ""
    if today_s:
        sql += (" ORDER BY (CASE WHEN e.status <> 'closed' AND e.planned_close_date IS NOT NULL"
                " AND e.planned_close_date < %s THEN 0 ELSE 1 END),"
                " (CASE e.severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END),"
                " (e.planned_close_date IS NULL), e.planned_close_date, e.id")
        args.append(today_s)
    else:
        sql += (" ORDER BY (CASE e.severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END),"
                " (e.planned_close_date IS NULL), e.planned_close_date, e.id")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(args))
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


if __name__ == '__main__':
    init_database()
    print("Database initialization test passed.")
