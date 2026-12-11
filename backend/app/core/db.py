# -*- coding: utf-8 -*-
"""数据库访问层：封装原 database.py 的 pymysql 连接与节点表读写。

沿用现有表结构（process_node_plans / node_actual_progress / node_exceptions 等），不重新设计。
风险等级与整体进度均由 node_plans + node_actuals 实时计算，弃用 processes 表。
"""
import functools
import logging
import os
from typing import Any, Callable

from .cache import TTLCache
from .db_pool import get_connection as _pooled_get_connection
from .config import (COMPLETION_PROCESS_NAME, MYSQL_CONFIG,
                   SCHEDULE_PROCESS_NAMES)  # MYSQL_CONFIG 仍对外 re-export（脚本/排障会 `db.MYSQL_CONFIG`）
from .timeutil import business_today

logger = logging.getLogger(__name__)

# v7.2 排产工序白名单区间（与根 database.py 同源，顺序由 SCHEDULE_PROCESS_NAMES 保证）：
# 排产导入写出的行满足 process_order = index+1，即 1..len(SCHEDULE_PROCESS_NAMES)。
# ⚠️ 判定「有没有排产计划」必须用它，不能用「process_name NOT IN (90,91)」——
#    「手动完成」占位行（process_order=99, process_name='附件安装'）也满足后者，会造成假阳性。
SCHEDULE_ORDER_MIN = 1
SCHEDULE_ORDER_MAX = len(SCHEDULE_PROCESS_NAMES)

# 「手动完成」占位行的 process_order（与根 database.py 同源）：
# 提前完工但无排产计划的项目用该行补录产出（process_name 仍是「附件安装」，
# 与排产第 9 道工序同名，因此**只能靠 process_order 区分**）。
# 排产计划总览据此展示「手动完成」痕迹（原实现完全不可见）。
MANUAL_COMPLETE_ORDER = 99


def _env_float(name: str, default: float) -> float:
    """读取浮点型环境变量（非法值回退默认，避免启动即崩）。"""
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        logger.warning("环境变量 %s=%r 不是数字，回退默认值 %s", name, raw, default)
        return default


# ---------- 首页 KPI 短缓存（2026-10 性能优化） ----------
# 背景：get_dashboard_stats 为算 4 个数字，要把**全部项目**的风险判定（排产/实际/异常/工期）
#       跑一遍（limit=100000），单次约 0.5s。首页每次刷新都调 → 加 30 秒 TTL 内存缓存。
# 一致性：
#   * key 必须含 month + big_area_person —— 大区行级隔离，绝不能按 month 单独建键。
#   * 写操作（排产导入/填报保存/异常提报关闭/项目增删改/调度令导入）由
#     ``_invalidates_dashboard`` 装饰器主动清空，改数据后首页立即变化（同副本内）。
#   * 多副本部署时各副本独立缓存，最坏延迟 = TTL（默认 30s）；可用环境变量
#     DASHBOARD_STATS_TTL_SECONDS 调整，设 0 则完全关闭缓存（A/B 比对用）。
DASHBOARD_STATS_TTL_SECONDS = _env_float("DASHBOARD_STATS_TTL_SECONDS", 30.0)
_dashboard_cache = TTLCache("dashboard_stats", DASHBOARD_STATS_TTL_SECONDS, max_entries=256)


def invalidate_dashboard_stats() -> int:
    """失效首页 KPI 缓存（全部月份 × 全部大区），返回清除条数。

    写操作后调用；也可供脚本/运维在数据订正后手动清空。
    """
    cleared = _dashboard_cache.invalidate()
    if cleared:
        logger.debug("已失效首页 KPI 缓存 %d 条", cleared)
    return cleared


def _invalidates_dashboard(fn: Callable) -> Callable:
    """写操作装饰器：执行后失效首页 KPI 缓存（异常也失效，宁可多算一次）。

    注意：用 functools.wraps 保留原函数签名与 ``__wrapped__``，不影响桥接层
    ``getattr(_fn, "__wrapped__", _fn)`` 的既有调用约定。
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        finally:
            invalidate_dashboard_stats()

    return wrapper


def get_connection():
    """获取池化 pymysql 连接（**每次调用不再新建 TCP 连接**，close() 即归还）。

    语义与改造前完全一致：``autocommit=True`` + ``DictCursor`` + ``utf8mb4``。
    调用方无需改动 —— ``PooledDB`` 连接的 ``close()`` 就是「归还到池」。
    """
    return _pooled_get_connection(autocommit=True)


# ---------- 节点计划 / 实际进度（v4.0 表） ----------

def get_node_plans(project_id: int, manager: str | None = None,
                   month: str | None = None) -> list[dict]:
    """查询工序节点计划（含 id/project_id/process_name/plan_date/plan_qty/process_order/manager）。

    多负责人（v6.0）：manager=None 返回该项目全部行（汇总视图）；
    manager='张三' 只返回该负责人名下行（单人视图）。
    按月隔离（v7.4）：month='YYYY-MM' 只返回「该月导入的行 ∪ 未标注月行」；None=不限定月份。
    """
    from database import get_node_plans as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, manager, month)


def get_node_actuals(project_id: int) -> dict:
    """查询节点实际进度：{node_plan_id: {actual_qty, report_date, ...}}。"""
    from database import get_node_actuals as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id)


def get_node_plans_batch(project_ids: list[int],
                         month: str | None = None) -> dict[int, list[dict]]:
    """批量查询多个项目的工序节点计划：{project_id: [plan, ...]}（消除列表页 N+1）。

    v7.4：month 按月隔离（该月 ∪ 未标注月）；项目列表的「整体进度/风险」由此结果聚合，
    必须传入当前列表月份，否则跨月行相加会让进度虚高。
    """
    from database import get_node_plans_batch as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_ids, month)


def get_node_actuals_batch(project_ids: list[int]) -> dict[int, dict]:
    """批量查询多个项目节点实际进度：{project_id: {node_plan_id: {...}}}。"""
    from database import get_node_actuals_batch as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_ids)


def get_attachment_plans_by_month(month_start: str, month_end: str, month: str | None = None,
                                  big_area_person: str | None = None) -> list[dict]:
    """取某月内所有『具备验收』工序节点计划（＋手动完成 99 行；出品排名统计源）。"""
    from database import get_attachment_plans_by_month as _fn
    return getattr(_fn, "__wrapped__", _fn)(month_start, month_end, month, big_area_person)


def get_ranking_summary_by_month(month: str, big_area_person: str | None = None) -> list[dict]:
    """出品排名总览聚合：累计计划套数=SUM(monthly_plan)；累计完成套数=SUM(具备验收 actual ＋ 手动完成 99 行 actual)。"""
    from database import get_ranking_summary_by_month as _fn
    return getattr(_fn, "__wrapped__", _fn)(month, big_area_person)


def get_actuals_by_node_ids(node_ids: list[int]) -> dict:
    """批量取节点实际进度：{node_plan_id: actual_qty}（消除 N+1）。"""
    from database import get_actuals_by_node_ids as _fn
    return getattr(_fn, "__wrapped__", _fn)(node_ids)


def get_delivery_persons_by_projects(project_ids: list[int]) -> dict[int, str]:
    """批量取项目交付负责人：{project_id: delivery_person}。"""
    from database import get_delivery_persons_by_projects as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_ids)


def get_all_plans_by_month_and_person(month_start: str, month_end: str, person: str,
                                      big_area_person: str | None = None,
                                      month: str | None = None) -> list[dict]:
    """取某负责人当月全部工序节点计划（含项目名/机号/厂家，供逾期/提前明细）。

    v7.4.x：month 传入时叠加排产归属月隔离，语义已收紧为**严格 plan_month = month**
    （``plan_month IS NULL`` 的未标注月历史残留行一律排除），避免旧导入行混入详情页。
    """
    from database import get_all_plans_by_month_and_person as _fn
    return getattr(_fn, "__wrapped__", _fn)(month_start, month_end, person,
                                            big_area_person, month)


@_invalidates_dashboard
def insert_node_plans(project_id: int, plans: list[dict], manager: str | None = None,
                      durations: list[dict] | None = None,
                      plan_month: str | None = None) -> int:
    """批量写入节点计划（**整体覆盖式**）。

    多负责人（v6.0）：manager 非 None 时只覆盖该负责人名下的排产工序行（并吸收历史 NULL 行），
    实现各负责人分别导入、互不覆盖。manager=None 时覆盖该项目全部排产工序行。
    durations：按「套」的工序计划时长/相对下料偏移，与 plan 行同范围覆盖式重建。
    plan_month：排产归属月 'YYYY-MM'，只作为**标记 + 读取口径**；导入本身不分月份，
    一律整体覆盖旧计划（旧行先归档到 process_node_plans_history 再删除，历史可回溯/恢复）。
    """
    from database import insert_node_plans as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, plans, manager, durations, plan_month)


# ---------- 排产上传台账（schedule_imports，v7.2 新增） ----------
# ⚠️ 根 database.py 新增函数必须在此同步 re-export，否则 `db.xxx` 抛 AttributeError → FastAPI 默认 500。

@_invalidates_dashboard
def upsert_schedule_import(project_id: int, plan_month: str, manager: str = "",
                           row_count: int = 0, source_file: str = "") -> None:
    """写入「项目 × 排产归属月 × 负责人」上传台账（重复导入幂等覆盖）。"""
    from database import upsert_schedule_import as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, plan_month, manager, row_count, source_file)


def get_schedule_imports(plan_month: str) -> dict[int, dict]:
    """按归属月取上传台账 → {project_id: {'managers': [...], 'row_count': int}}。"""
    from database import get_schedule_imports as _fn
    return getattr(_fn, "__wrapped__", _fn)(plan_month)


def get_last_schedule_months() -> dict[int, str]:
    """取每个项目最近一次排产上传的归属月 → {project_id: 'YYYY-MM'}。"""
    from database import get_last_schedule_months as _fn
    return getattr(_fn, "__wrapped__", _fn)()


def get_schedule_import_months() -> list[dict]:
    """返回已留档的排产归属月列表（倒序）。"""
    from database import get_schedule_import_months as _fn
    return getattr(_fn, "__wrapped__", _fn)()


def get_node_plans_history(project_id: int, plan_month: str | None = None,
                           manager: str | None = None, limit: int = 5000) -> list[dict]:
    """读取已归档的排产明细（历史月份回溯）。"""
    from database import get_node_plans_history as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, plan_month, manager, limit)


def get_project_process_durations(project_id: int, manager: str | None = None,
                                 month: str | None = None) -> dict:
    """读取项目「按套工序时长/偏移」并按 (工序, 计划日) 归并（无数据返回 {}）。

    v7.4：month 与读到的计划行同一月份口径，避免「计划行按月过滤、时长跨月混用」。
    """
    from database import get_project_process_durations as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, manager, month)


def list_project_process_durations(project_id: int, manager: str | None = None,
                                  month: str | None = None) -> list[dict]:
    """读取项目「按套工序时长/偏移」的**原始行**（含 set_seq，不归并）。

    「第 N 套」展示层的唯一数据源：逐套明细，供 node_service.build_set_index 聚合。
    ⚠️ 判定层仍用 ``get_project_process_durations``（中位数归并），两者互不影响。
    """
    from database import list_project_process_durations as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, manager, month)


def get_project_process_durations_batch(project_ids: list[int],
                                        month: str | None = None) -> dict[int, dict]:
    """批量读取多项目「按套工序时长/偏移」并归并（消除列表页 N+1）。"""
    from database import get_project_process_durations_batch as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_ids, month)


def get_plans_and_actuals_batch(project_ids: list[int]) -> tuple[dict, dict]:
    """批量取「项目全部计划行 + 实际进度」（一次往返）：→ (plans_by_pid, actuals_by_pid)。

    提报情况总览算 eff_plan_date 用；合并成一条 UNION ALL 查询以控制 SQL 条数。
    """
    from database import get_plans_and_actuals_batch as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_ids)


def get_actuals_rich_by_node_ids(node_ids: list[int]) -> dict:
    """批量取节点实际进度（含 report_date）：{node_plan_id: {actual_qty, report_date}}。"""
    from database import get_actuals_rich_by_node_ids as _fn
    return getattr(_fn, "__wrapped__", _fn)(node_ids)


@_invalidates_dashboard
def delete_all_node_plans(project_id: int) -> None:
    """彻底清空项目全部节点计划（含独立工序）。"""
    from database import delete_all_node_plans as _fn
    _fn(project_id)


@_invalidates_dashboard
def upsert_node_actual(project_id: int, node_plan_id: int, process_name: str,
                       actual_qty: int, report_date: str,
                       manager: str | None = None) -> None:
    """写入/更新单个节点实际进度。多负责人（v6.0）：manager 标注归属负责人。"""
    from database import upsert_node_actual as _fn
    getattr(_fn, "__wrapped__", _fn)(project_id, node_plan_id, process_name,
                                     actual_qty, report_date, manager)


@_invalidates_dashboard
def upsert_manual_complete(project_id: int, complete_qty: int, complete_date: str,
                           manager: str | None = None) -> int:
    """手动完成：按日期 upsert 一条『附件安装』节点计划 + 实际完成，返回 node_plan_id。

    manager（v6.0 多负责人）必须写入，否则出品排名按 pnp.manager IS NOT NULL
    过滤会漏掉手动完成数据。桥接根目录 database.py 的 upsert_manual_complete。
    """
    from database import upsert_manual_complete as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, complete_qty, complete_date, manager)


@_invalidates_dashboard
def save_independent_fill(project_id: int, process_name: str,
                          fill_qty: int, report_date: str,
                          manager: str | None = None) -> int:
    """独立工序（累计完成总数/累计发运总数）逐日填报：按日期 find-or-create node_plan + upsert actual。

    桥接根目录 database.py 的 save_independent_fill（路由层通过本桥接调用）。
    多负责人（v6.0）：manager 非 None 时限定在该负责人名下 find-or-create，互不覆盖。
    """
    from database import save_independent_fill as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, process_name, fill_qty,
                                            report_date, manager)


@_invalidates_dashboard
def move_independent_fill_date(project_id: int, process_name: str,
                               node_plan_id: int, new_report_date: str,
                               new_qty: int | None = None) -> int:
    """独立工序「已完成」记录改日期/数量（管理员用）：移动 plan_date + actual.report_date，
    目标日期已有记录则合并；new_qty 非 None 时同步数量。桥接根目录 database.py 的同名函数。
    """
    from database import move_independent_fill_date as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, process_name, node_plan_id, new_report_date, new_qty)


# ---------- 按段填报（v7.1 行级化，node_segment_progress） ----------

@_invalidates_dashboard
def upsert_node_segment(project_id: int, node_plan_id: int,
                        segment_total: int, segment_done: int) -> None:
    """写入/更新某套（计划行）的分段进度（总段数/已完成段数）。

    桥接根目录 database.py 的 upsert_node_segment（路由层通过本桥接调用）。
    段数唯一挂在 node_plan_id 上（uk_node_seg）；独立记录不折算、不写 actual_qty。
    """
    from database import upsert_node_segment as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, node_plan_id,
                                            segment_total, segment_done)


def get_node_segments(project_id: int) -> list[dict]:
    """查询项目全部按段填报行（行级化）：node_plan_id/segment_total/segment_done。

    桥接根目录 database.py 的 get_node_segments（总览/详情组装段进度用）。
    """
    from database import get_node_segments as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id)


@_invalidates_dashboard
def delete_node_segment(project_id: int, node_plan_id: int) -> int:
    """删除某套（计划行）的按段填报记录（「取消按段提报」用）。

    桥接根目录 database.py 的 delete_node_segment：只清 node_segment_progress，
    **不改** actual_qty / report_date —— 已填完成套数是既成事实，取消后状态自然回落到
    按 actual_qty 的常规判定（取消按段不影响进度百分比与排名口径）。
    返回实际删除行数（0 = 本来没有按段记录，幂等）。
    """
    from database import delete_node_segment as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, node_plan_id)


def get_node_segments_batch(project_ids: list[int]) -> dict:
    """批量查询多项目的按段填报行 → {project_id: {node_plan_id: (total, done)}}。

    桥接根目录 database.py 的 get_node_segments_batch（项目列表一次性取回，避免 N+1）。
    """
    from database import get_node_segments_batch as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_ids)


# ---------- 多负责人管理（v6.0） ----------

def split_managers(delivery_person: str | None) -> list[str]:
    """把「交付负责人」按 '/'（含全角'／'）拆分为负责人列表（去空+去重+保序）。"""
    from database import split_managers as _fn
    return getattr(_fn, "__wrapped__", _fn)(delivery_person)


@_invalidates_dashboard
def get_manager_plan_sets_from_schedule(project_id: int, plan_month: str) -> list[dict]:
    """从排产行推导各负责人计划套数（每道工序 SUM(plan_qty) 的最大值）。"""
    from database import get_manager_plan_sets_from_schedule as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, plan_month)


def sync_manager_plans_from_schedule(project_id: int, plan_month: str,
                                     manager: str | None = None,
                                     explicit_plan: int = 0,
                                     project_monthly_plan: int = 0) -> dict:
    """导入后按负责人回写 project_manager_plans（upsert 覆盖、不累加；合计不符只 WARN）。"""
    from database import sync_manager_plans_from_schedule as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, plan_month, manager,
                                            explicit_plan, project_monthly_plan)


def upsert_manager_monthly_plan(project_id: int, manager: str, monthly_plan: int,
                                plan_month: str | None = None) -> None:
    """写入/更新「某负责人 对 某项目」的本月计划数（2026-12-03 起带 plan_month 维度）。"""
    from database import upsert_manager_monthly_plan as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, manager, monthly_plan, plan_month)


def get_manager_monthly_plan_map(project_id: int, month: str | None = None) -> dict[str, int]:
    """取项目各负责人本月计划数映射：{负责人: monthly_plan}（未申报者不在结果中）。

    month（2026-12-03）：指定排产归属月时，取「该月申报」∪「NULL 历史申报」，同一负责人当月优先；
    不传则取该负责人最新一月的申报（历史行为）。
    """
    from database import get_manager_monthly_plan_map as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, month=month)


def get_schedule_month_summary(project_id: int, manager: str | None = None) -> dict:
    """项目排产的「月份分布」概览（v7.4）：{months, last_plan_month, legacy_rows}。

    只统计排产工序白名单行（process_order 1..11）；供详情页展示
    「本月是否已导入 / 数据是否为历史结转」。
    """
    from database import get_schedule_month_summary as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, manager)


def get_manual_completes(project_id: int, month: str | None = None) -> list[dict]:
    """列出手动完成记录（process_order=99）+ 实际完成量，供「手动完成」弹窗展示/修改。

    month='YYYY-MM' 时只返回「完成月」（plan_date 所在月）匹配的记录；None=全部。
    """
    from database import get_manual_completes as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, month)


@_invalidates_dashboard
def delete_manual_complete(project_id: int, node_plan_id: int) -> int:
    """删除一条手动完成记录（99 占位行）**并级联删除同批手动补录的 11 道工序行**。

    只允许删 process_order=99 且属于该项目的行；级联条件 = 同项目 + order 1..11 +
    同 plan_date + 同 manager（NULL 安全）。返回实际删除的计划行数（0=未命中）。
    """
    from database import delete_manual_complete as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, node_plan_id)


def list_project_managers(project_id: int, month: str | None = None) -> list[dict]:
    """列出项目负责人清单及概况（供「多负责人管理」弹窗使用）。

    每项：manager / monthly_plan / plan_rows / has_imported
    v7.4：传 month 时 plan_rows / has_imported 回答「该负责人**本月**是否已导入排产」。
    """
    from database import list_project_managers as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, month)


def add_extra_completion(month: str, manager: str, project_name: str,
                         machine_type: str | None, qty: int,
                         created_by: str | None = None) -> int:
    """新增「计划外完成」记录 → 新行 id（桥接根目录 database.py 同名函数）。"""
    from database import add_extra_completion as _fn
    return getattr(_fn, "__wrapped__", _fn)(month, manager, project_name,
                                            machine_type, qty, created_by)


def update_extra_completion(extra_id: int, month: str, qty: int) -> bool:
    """修改「计划外完成」套数 → 是否命中（id + month 双条件，跨月误改返回 False）。"""
    from database import update_extra_completion as _fn
    return getattr(_fn, "__wrapped__", _fn)(extra_id, month, qty)


def delete_extra_completion(extra_id: int, month: str) -> bool:
    """删除「计划外完成」记录 → 是否命中（id + month 双条件，跨月误删返回 False）。"""
    from database import delete_extra_completion as _fn
    return getattr(_fn, "__wrapped__", _fn)(extra_id, month)


def list_extra_completions(month: str, manager: str | None = None) -> list[dict]:
    """当月「计划外完成」记录（倒序；manager 非空时按负责人过滤）。"""
    from database import list_extra_completions as _fn
    return getattr(_fn, "__wrapped__", _fn)(month, manager)


def get_extra_qty_by_manager(month: str) -> dict[str, int]:
    """当月「计划外完成」按负责人汇总 → {manager: qty}（一次 GROUP BY）。"""
    from database import get_extra_qty_by_manager as _fn
    return getattr(_fn, "__wrapped__", _fn)(month)


def get_extra_qty_today_by_manager(month: str, today: str) -> dict[str, int]:
    """当月「计划外完成」中**录入日 = today** 的按负责人汇总（排名「当天 ↑」标识用）。"""
    from database import get_extra_qty_today_by_manager as _fn
    return getattr(_fn, "__wrapped__", _fn)(month, today)


def get_extra_qty_total(month: str) -> int:
    """当月「计划外完成」合计套数。"""
    from database import get_extra_qty_total as _fn
    return getattr(_fn, "__wrapped__", _fn)(month)


def get_ranking_manager_rows_by_month(month: str,
                                      big_area_person: str | None = None,
                                      today: str | None = None) -> list[dict]:
    """出品排名（v6.0 多负责人）：返回当月每个 (项目 × 负责人) 的计划/完成明细行。

    与 get_ranking_summary_by_month 的区别：按 '/' 拆分后，每位负责人各占一行，
    使出品排名能把多位负责人的数据分别展示、分别排名。桥接根目录 database.py 同名函数。

    v7.8：新增 ``today``（'YYYY-MM-DD'，由调用方用 business_today() 传入，禁 SQL CURDATE()）。
    传入后每行附带 ``today_actual`` = 该 (项目 × 负责人) 今日新增完成套数；不传则为 0。
    """
    from database import get_ranking_manager_rows_by_month as _fn
    return getattr(_fn, "__wrapped__", _fn)(month, big_area_person, today)


# ---------- 项目（复用于项目列表/详情） ----------

def get_all_projects(status_filter=None, big_area_person: str | None = None) -> list[dict]:
    from database import get_all_projects as _fn
    return getattr(_fn, "__wrapped__", _fn)(status_filter, big_area_person)


def get_project_by_id(project_id: int) -> dict | None:
    from database import get_project_by_id as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id)
def get_all_persons(big_area_person: str | None = None,
                    month: str | None = None) -> list[str]:
    """交付负责人下拉的取数（2026-11 统一口径：**只展示查询月内有项目的负责人**）。

    背景：用户反馈各页面下拉口径不一致——首页按拼音排序但取的是「所有历史负责人」，
    导致「上月有、当月已无项目」的人仍出现在下拉里；排产计划总览连拼音排序都没有。

    🔴 口径必须与**首页项目列表**同源（用户 2026-11-03 反馈）：
       列表的月份口径是 ``projects.created_at 年月 ∪ dispatch_records.plan_month``
       （见 ``get_projects_filtered`` 的 month 语义）。
       最初版本误用「当月有**排产计划**」（``process_node_plans.plan_month``），
       结果「11 月有项目、但排产还没导到 11 月」的负责人（如宋斌、张云飞）被漏掉，
       而下拉里本该有他们 —— 因为列表里明明能看到他们的项目。

    口径（用户确认，全部页面统一）：
      - ``month`` 非空 → ``projects`` 中满足**列表同款月口径**的项目的 ``delivery_person``：
        ``DATE_FORMAT(p.created_at, '%Y-%m') = month``
        **或** 存在 ``dispatch_records`` 快照 ``plan_month = month``。
      - ``month`` 为空 → 保持历史行为（``projects.delivery_person`` 全量），向后兼容。
      - 排序统一 ``CONVERT(x USING gbk)`` 拼音升序，与 ``/managers``、``/node-plans`` 一致。
      - ``big_area_person`` 语义不变：非 None 时只返回该大区下的负责人（行级隔离）。

    Args:
        big_area_person: 大区负责人（None = 全量，admin）
        month: 'YYYY-MM'；None = 全量历史负责人（旧行为）

    Returns:
        list[str]: 负责人姓名（去重、非空、拼音升序）
    """
    conn = get_connection()
    try:
        month_key = (str(month).strip()[:7] if month else "")
        with conn.cursor() as cur:
            if month_key:
                # 当月有项目的负责人：与首页列表同一套月口径（created_at 月 ∪ 调度令快照月）
                sql = (
                    "SELECT DISTINCT p.delivery_person AS person FROM projects p "
                    "WHERE p.delivery_person IS NOT NULL AND TRIM(p.delivery_person) <> '' "
                    "  AND (DATE_FORMAT(p.created_at, '%%Y-%%m') = %s "
                    "       OR EXISTS (SELECT 1 FROM dispatch_records d "
                    "                  WHERE d.project_id = p.id AND d.plan_month = %s) "
                    # 2026-12-03：与项目列表同源 —— 该月有真实排产行的项目，其负责人也要出现在下拉里
                    "       OR EXISTS (SELECT 1 FROM process_node_plans n "
                    "                  WHERE n.project_id = p.id AND n.plan_month = %s "
                    "                    AND n.process_order BETWEEN 1 AND 11))"
                )
                params: list = [month_key, month_key, month_key]
                if big_area_person:
                    sql += " AND p.big_area_person = %s"
                    params.append(big_area_person)
                sql += " ORDER BY CONVERT(p.delivery_person USING gbk)"
                cur.execute(sql, params)
                return [row["person"] for row in cur.fetchall()]

            # 兼容路径：无 month → 沿用 projects.delivery_person 全量（旧行为）
            sql = (
                "SELECT DISTINCT delivery_person FROM projects "
                "WHERE delivery_person IS NOT NULL AND delivery_person != ''"
            )
            params = []
            if big_area_person:
                sql += " AND big_area_person = %s"
                params.append(big_area_person)
            sql += " ORDER BY CONVERT(delivery_person USING gbk)"
            cur.execute(sql, params)
            return [row["delivery_person"] for row in cur.fetchall()]
    finally:
        conn.close()


def get_all_big_area_persons() -> list[str]:
    """获取所有项目的大区负责人（去重、非空、排序）。"""
    from database import get_all_big_area_persons as _fn
    return getattr(_fn, "__wrapped__", _fn)()


def get_dashboard_stats(month: str | None = None, big_area_person: str | None = None) -> dict:
    """首页总览统计：与项目列表风险口径完全一致（复用 get_projects_filtered 实时计算）。

    不再基于 processes 表旧 risk_level 统计——直接复用项目列表的
    node_plans + node_actuals 实时风险判定结果，保证两者 100% 一致。
    month: 调度令月份（created_at 年月），透传给列表过滤。
    big_area_person: 大区负责人（大区行级隔离；admin 传 None 看全量）。

    性能（2026-10）：结果按 (month, big_area_person) 缓存 DASHBOARD_STATS_TTL_SECONDS 秒。
        首次/过期后仍走原实现（结果逐项相同）；写过数据后由 ``_invalidates_dashboard``
        立即失效。缓存关闭（TTL=0）时行为与改造前完全一致。
    """
    key = (month or "", big_area_person or "")
    cached = _dashboard_cache.get(key)
    if cached is not None:
        return dict(cached)          # 返回副本，避免调用方改动污染缓存

    items, _ = get_projects_filtered(
        keyword="", person="", status="", skip=0, limit=100000, month=month,
        big_area_person=big_area_person,
    )
    stats = {
        "total_projects": len(items),
        "warning_projects": sum(1 for p in items if p.get("risk_level") == "warning"),
        "delayed_projects": sum(1 for p in items if p.get("risk_level") == "delayed"),
        # 异常项目数（第 4 态，2026-11）：与列表 status=exception 的筛选结果**必然相等**
        # （同一数据源 + 同一 risk_level 单源判定）。
        # 恒等式：normal + warning + delayed + exception == total_projects（四态互斥）。
        "exception_projects": sum(1 for p in items if p.get("risk_level") == "exception"),
        "monthly_plan_total": sum(int(p.get("monthly_plan", 0) or 0) for p in items),
    }
    _dashboard_cache.set(key, dict(stats))
    return stats



# ---------- 手动添加 / 调度令导入 复用封装 ----------

@_invalidates_dashboard
def upsert_project(data: dict, mapped_fields=None):
    """插入或更新项目（四字段唯一键），返回 (project_id, is_new)。

    mapped_fields: 本次 Excel 已映射的系统字段集合（覆盖保护用）；None=不过滤。
    """
    from database import upsert_project as _fn
    return getattr(_fn, "__wrapped__", _fn)(data, mapped_fields)


@_invalidates_dashboard
def sync_independent_plans(project_id: int, contract_count) -> int:
    """同步项目两条独立工序节点计划（累计完成总数 / 累计发运总数）。"""
    from database import sync_independent_plans as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, contract_count)


@_invalidates_dashboard
def update_independent_contract_qty(project_id: int, contract_count) -> int:
    """非破坏性同步独立工序「合同占位行」的 plan_qty（只改 plan_date IS NULL 的占位行）。"""
    from database import update_independent_contract_qty as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, contract_count)


def get_duplicate_project(project_name: str, factory_name: str,
                          delivery_person: str, machine_type: str):
    """四字段组合查重：名称+厂家+负责人+机型 全部一致才算重复。"""
    from database import get_duplicate_project as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_name, factory_name, delivery_person, machine_type)
def insert_import_log(file_name: str, total: int, success: int, error: int, error_details: str = ""):
    """记录导入日志。"""
    from database import insert_import_log as _fn
    return getattr(_fn, "__wrapped__", _fn)(file_name, total, success, error, error_details)


# ---------- 月度调度令快照（dispatch_records）桥接 ----------
# ⚠️ 根 database.py 新增函数必须在此同步 re-export，否则调用方报
#    AttributeError: module 'app.core.db' has no attribute 'xxx' → FastAPI 500。

@_invalidates_dashboard
def upsert_dispatch_record(project_id: int, plan_month: str, data: dict,
                           source_file: str = "", is_approx: int = 0) -> None:
    """写入/更新「项目 × 调度令归属月」快照。"""
    from database import upsert_dispatch_record as _fn
    return getattr(_fn, "__wrapped__", _fn)(project_id, plan_month, data, source_file, is_approx)


def get_dispatch_records(plan_month: str) -> dict:
    """按归属月取全部快照 → {project_id: 快照行}。"""
    from database import get_dispatch_records as _fn
    return getattr(_fn, "__wrapped__", _fn)(plan_month)


def get_dispatch_months() -> list:
    """已留档的调度令月份列表（倒序）。"""
    from database import get_dispatch_months as _fn
    return getattr(_fn, "__wrapped__", _fn)()


# ---------- 项目列表：搜索/筛选 + 服务端分页 ----------

def _plan_date_key(value) -> str | None:
    """把 plan_date（date / datetime / str）统一成 'YYYY-MM-DD'；None 原样返回。

    用于两步法的键比较：两步都在 Python 侧比较，必须与 MySQL 的 ``DATE`` 语义一致
    （同一天不同时间视为同一天；``None`` 不参与匹配）。
    """
    if value is None:
        return None
    return str(value)[:10]


def _real_schedule_project_ids(cur) -> set[int]:
    """「曾经上传过真实排产」的项目 id 集合 —— **两步法**（2026-12-11 性能改造）。

    为什么改（生产卡顿主因）：
      原实现是一条 ``SELECT DISTINCT x.project_id ... NOT EXISTS (相关子查询)``：
      外层 ``process_order BETWEEN 1 AND 11`` **没有可用索引** → 全表扫 + ``Using temporary``，
      并对每行做一次内层匹配（``uk_proj_proc_date_mgr`` 的第 2 列是 ``process_name``，
      用不到 plan_date/manager）。本地 3k 行就要 **1.5s**，且被列表/导出/KPI 三处**无条件**调用，
      随历史数据增长而恶化（用户反馈「用一段时间后加载卡顿」）。
      改后实测：**1547ms → 约 70ms**，结果集**逐元素完全相同**。

    口径（与改造前严格一致，不得放宽）：
      一行 ``order 1..11`` 若与任一 ``order=99``（手动完成痕迹行）**同 project + 同 plan_date +
      同 manager**，则该行是「手动补录」而非上传证据，不计入；
      其余行计入 → 取其 ``project_id``。

    语义等价性要点（与 SQL 的 ``<=>`` / ``=`` 逐条对齐）：
      * ``manager``：Python ``==`` 对 ``None``/字符串的判定与 ``<=>`` 一致（``None==None`` 真、
        ``None==''`` 假），故**不做任何归一**，保留 ``None`` 与 ``''`` 的区分；
      * ``plan_date``：SQL ``c.plan_date = x.plan_date`` 在任一为 NULL 时恒不成立 →
        **plan_date 为 NULL 的行永远无法匹配 99 行，因此恒计为真实排产**；
        故 99 键集只取 ``plan_date IS NOT NULL``，而 1..11 行的 NULL 日期行直接计入。

    Args:
        cur: 已打开的 cursor（复用调用方连接，不额外开连接）

    Returns:
        set[int]: 项目 id 集合
    """
    # ① 手动完成键集（99 行，通常十几~几百行 → 5ms 量级）
    cur.execute(
        "SELECT DISTINCT project_id, plan_date, manager FROM process_node_plans "
        "WHERE process_order = %s AND plan_date IS NOT NULL",
        (MANUAL_COMPLETE_ORDER,),
    )
    manual_keys = {
        (int(r["project_id"]), _plan_date_key(r["plan_date"]), r["manager"])
        for r in cur.fetchall()
    }

    # ② 排产键集（1..11 行，去重后通常一两千行 → 60~70ms）
    cur.execute(
        "SELECT DISTINCT project_id, plan_date, manager FROM process_node_plans "
        "WHERE process_order BETWEEN %s AND %s",
        (SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX),
    )
    ids: set[int] = set()
    for r in cur.fetchall():
        pid = int(r["project_id"])
        dkey = _plan_date_key(r["plan_date"])
        if dkey is None:
            ids.add(pid)          # 无计划日 → SQL 语义上不可能匹配 99 行 → 计为真实排产
            continue
        if (pid, dkey, r["manager"]) not in manual_keys:
            ids.add(pid)
    return ids


def _month_schedule_ids(cur, month: str) -> set[int]:
    """本月「**真实导入过排产**」的项目 id 集合（**唯一判据**，2026-11-12）。

    口径（项目列表 `has_schedule_plan` 与「手动完成是否允许」共用这一份，绝不另写第三套）：
      ① ``process_node_plans`` 里 ``order 1..11`` 且 ``plan_month = month`` 的行；
         但**排除手动补录**：同 (project_id, plan_date, manager) 存在 99 痕迹行的 1..11 行
         是「手动完成补全出来的」，不算上传；
      ② ``schedule_imports.plan_month = month``（上传台账，最强证据）。

    参数是**已打开的 cursor**（供 `get_projects_filtered` 复用同一连接，不额外开连接）。

    Returns:
        set[int]: 本月真实导入过排产的项目 id
    """
    ids: set[int] = set()
    if not month:
        return ids
    # 🔴 2026-12-11 性能改造（与 `_real_schedule_project_ids` 同一根因、同一手法）：
    #    原 SQL `plan_month = m AND order 1..11 AND NOT EXISTS(99...)` 同样因 **process_order 无索引**
    #    退化成 `type=ALL rows=3238 Using temporary`（本地 205~217ms/次，且被列表请求调用两次）。
    #    改为两步法后 3~20ms，集合逐元素完全相同。
    # ① 手动完成键集：99 行 plan_month 恒为 NULL，其归属月 = plan_date 的 'YYYY-MM'
    cur.execute(
        "SELECT DISTINCT project_id, plan_date, manager FROM process_node_plans "
        "WHERE process_order = %s AND plan_date IS NOT NULL "
        "  AND DATE_FORMAT(plan_date, '%%Y-%%m') = %s",
        (MANUAL_COMPLETE_ORDER, month),
    )
    manual_keys = {
        (int(r["project_id"]), _plan_date_key(r["plan_date"]), r["manager"])
        for r in cur.fetchall()
    }
    # ② 本月排产键集
    cur.execute(
        "SELECT DISTINCT project_id, plan_date, manager FROM process_node_plans "
        "WHERE plan_month = %s AND process_order BETWEEN %s AND %s",
        (month, SCHEDULE_ORDER_MIN, SCHEDULE_ORDER_MAX),
    )
    for r in cur.fetchall():
        pid = int(r["project_id"])
        dkey = _plan_date_key(r["plan_date"])
        if dkey is None or (pid, dkey, r["manager"]) not in manual_keys:
            ids.add(pid)
    # ③ 上传台账（最强证据）
    cur.execute(
        "SELECT DISTINCT project_id FROM schedule_imports WHERE plan_month = %s",
        (month,),
    )
    ids |= {int(r["project_id"]) for r in cur.fetchall()}
    return ids


def get_month_schedule_project_ids(month: str) -> set[int]:
    """本月真实导入过排产的项目 id 集合（对外入口；内部复用 ``_month_schedule_ids``）。

    用途：``POST /api/projects/{pid}/manual-complete`` 的守卫 —— 让「列表说本月未上传」
    与「允许手动完成」永远一致（同一个函数、同一套 SQL）。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            return _month_schedule_ids(cur, month)
    finally:
        conn.close()


def get_projects_filtered(keyword: str | None = None, person: str | None = None,
                          status: str | None = None, skip: int = 0, limit: int = 10,
                          month: str | None = None, big_area_person: str | None = None,
                          today=None):
    """项目搜索/筛选 + 服务端分页。

    status 语义为「风险等级」（normal/warning/delayed/exception），由 node_plans + node_actuals
    实时计算（与详情页/节点预警口径一致），因此**不能**下推到 SQL 的 projects.status
    （生命周期字段 in_progress/completed）。
    实现：取全量项目 → keyword/person/big_area_person 内存过滤 → 计算 risk_level/progress_pct →
    风险等级内存过滤 → 切片分页。
    month: 调度令归属月份（'YYYY-MM'），口径 = projects.created_at 年月 ∪ dispatch_records.plan_month；
           命中快照的项目以该月快照口径覆盖 monthly_plan/last_month_output，三页联动共享。
    big_area_person: 大区负责人 精确相等过滤。
    today: 基准日（None → 业务时区今天）。本函数是「列表入口」，**在此取一次**后逐层透传，
           下游不再各自取业务今天（避免跨零点请求出现两个"今天"）。

    🔴 项目级风险等级四态互斥：``exception > delayed > warning > normal``，
       判定单源 = ``business_logic.judge_project_risk``（与 routers/projects.py 详情页共用）。
    """
    # status 不再作为生命周期条件下推，统一取全量项目（big_area_person 下推 SQL 做行级隔离）
    rows = get_all_projects(None, big_area_person)
    # 基准日：本入口取一次，逐层透传（禁止 SQL CURDATE / 各处 date.today()）
    today_date = business_today() if today is None else today

    # ★ 按调度令月份过滤：口径 = 「创建月」∪「月度调度令快照（dispatch_records）」
    #   历史实现只看 created_at，导致「8/9 月建过的项目在 10 月调度令中再次出现」时
    #   走 upsert 的 UPDATE 分支、created_at 保持不变 → 被当月筛选吞掉
    #   （实测：10 月调度令 51 条只显示 38 条）。快照表按月留档后，命中快照的项目
    #   同样计入当月，并用**该月口径**覆盖计划数列（各月计划数互不覆盖）。
    month_sched_ids: set[int] = set()      # month 为空时保持空集（下面复用）
    if month:
        rec_map = get_dispatch_records(month)
        created_ids = {p["id"] for p in rows if str(p.get("created_at", ""))[:7] == month}
        # 🔴 2026-12-03：**该月有真实排产行**的项目也算当月（与出品排名第 1 步、排产总览同源）。
        #    背景：按月隔离后项目可以「9/10/11 月建档、12 月才导入排产」，且当月没有调度令记录；
        #    原先只认 created_at ∪ dispatch，这类项目在列表里根本不存在 →
        #    ① 排产总览「本月已上传」少算、② 排名与列表的项目集合不一致（Σ计划对不上）。
        #    `get_month_schedule_project_ids` 内部已排除「手动完成补出来的 1..11 行」，不会把
        #    纯手动完成项目误判为「本月已上传排产」。
        # 2026-12-11：这里算出来的月集合**复用到后面的 has_schedule_plan 判断**，
        # 避免同一请求里把 `_month_schedule_ids` 跑两遍（原先是 ~200ms × 2）。
        month_sched_ids = get_month_schedule_project_ids(month)
        keep_ids = created_ids | set(rec_map.keys()) | set(month_sched_ids)
        rows = [p for p in rows if p["id"] in keep_ids]

        # 月度口径覆盖：必须在下方 compute_real_overdue / KPI 汇总之前生效
        for p in rows:
            rec = rec_map.get(p["id"])
            if not rec:
                continue
            p["monthly_plan"] = int(rec.get("monthly_plan") or 0)
            p["last_month_output"] = int(rec.get("last_month_output") or 0)
            if rec.get("contract_count") is not None:
                p["contract_count"] = rec["contract_count"]
            p["dispatch_month"] = month
            p["is_approx"] = bool(rec.get("is_approx"))

    # keyword：项目名称 或 机型 模糊包含（忽略大小写）
    if keyword:
        kw = str(keyword).strip().lower()
        rows = [
            p for p in rows
            if kw in str(p.get("project_name", "")).lower()
            or kw in str(p.get("machine_type", "")).lower()
        ]

    # person：交付负责人 精确相等
    if person:
        pname = str(person).strip()
        rows = [p for p in rows if str(p.get("delivery_person", "")) == pname]

    # big_area_person：大区负责人 精确相等
    if big_area_person:
        bname = str(big_area_person).strip()
        rows = [p for p in rows if str(p.get("big_area_person", "")) == bname]

    # 风险等级 + 整体进度：基于 node_plans + node_actuals 实时计算（弃用 processes 表）
    from ..services.node_service import enrich_rows, build_exception_anchors
    from ..services.business_logic import (judge_project_risk, has_active_exception,
                                           has_warning_exception)

    # 一次性批量查询（消除 N+1：原逻辑每项目 2 次 DB 往返 → 现在全程仅 3 次）
    # v7.4：三处批量查询统一带上当前列表月份 —— 「整体进度 / 风险等级」必须与列表的
    #       月份口径一致，否则跨月共存的排产行会被相加、进度虚高。
    all_pids = [p["id"] for p in rows]
    plans_map = get_node_plans_batch(all_pids, month)             # 1 次查询
    actuals_map = get_node_actuals_batch(all_pids)               # 1 次查询
    durations_map = get_project_process_durations_batch(all_pids, month)   # 1 次查询（工序时间规则升级）
    # 按段填报（v7.1 行级化）：批量取回全部项目的段进度 → 参与节点状态判定
    # （按段提报未填满的行 → 进行中，不再判「逾期未完成」；表缺失/查询失败不阻塞列表）
    try:
        seg_map_by_pid = get_node_segments_batch(all_pids)   # 1 次查询
    except Exception as e:  # noqa: BLE001 — 按段填报为增强功能，失败不阻塞
        import logging
        logging.getLogger(__name__).warning("get_node_segments_batch 失败：%s", e)
        seg_map_by_pid = {}

    # 异常暂停（2026-10）：批量取回全部项目的异常（含已关闭），避免逐项目 N+1。
    # 与详情页同口径：**生效中**异常 → 该套后续工序暂停（不计逾期/风险）；
    # 已关闭异常 → 以解决时间重算后续工序计划日（按新计划日判逾期）；
    # 已到期失效（expired）→ 暂停失效、**不**重算计划日（expired ≠ closed），按原计划日判逾期。
    # 缺表/查询失败 → 降级为「无异常」，风险口径回到改动前行为（不阻塞列表）。
    try:
        exc_map_by_pid = get_node_exceptions_batch(all_pids)   # 1 次查询
    except Exception as e:  # noqa: BLE001 — 异常暂停为增强判定，失败回退原规则
        import logging
        logging.getLogger(__name__).warning("get_node_exceptions_batch 失败：%s", e)
        exc_map_by_pid = {}

    # ---- 排产上传状态（v7.2：台账 + 归属月双口径，替代原「有非独立工序行」的臆测）----
    # ① 口径修正：判定「有排产计划」必须用排产工序白名单（process_order 1..11）。
    #    原口径 process_name NOT IN (90,91) 会被「手动完成」占位行（process_order=99,
    #    process_name='附件安装'）命中 → 只做过手动完成、从未导过排产的项目显示「已上传排产」。
    # ② 月份维度：即使口径修对，白名单也只能回答「曾经传过没有」；列表是按月看的，
    #    必须回答「本月传了没有」→ 以 schedule_imports 台账（排产导入成功即落一条）为准，
    #    叠加 process_node_plans.plan_month 命中作兜底。
    #    未传 month 时（跨月视图）退回「曾经传过」口径，保持历史行为。
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # 🔴 2026-12-03（方案 A 配套）：`has_schedule_plan_ever`（历史是否真上传过排产）
            #    要**排除手动完成补出来的 1..11 行**，否则「只做过手动完成」的项目会被
            #    误判为「曾上传排产」（QA 断言 A2：手动完成后 ever 必须为 False）。
            # 🔴 2026-12-11 性能改造：改用 `_real_schedule_project_ids`（两步法键集差集），
            #    口径逐条对齐、结果集逐元素相同，耗时 1547ms → 约 70ms
            #    （原 DISTINCT + 相关 NOT EXISTS 因 process_order 无索引而全表扫 + 临时表）。
            has_schedule_ids = _real_schedule_project_ids(cur)

            # 🔴 2026-11-12：判据抽到 `_month_schedule_ids`（唯一来源），
            #    同时供 `get_month_schedule_project_ids`（手动完成守卫）复用，
            #    保证「列表说本月未上传」⇔「允许手动完成」永远一致。
            # 复用上面（月口径过滤阶段）已算好的集合，不再重复查询
            month_schedule_ids: set[int] = month_sched_ids

            # 「上次上传：X月」提示源（同一连接内取，不额外开连接）
            cur.execute(
                "SELECT project_id, MAX(plan_month) AS m FROM schedule_imports GROUP BY project_id"
            )
            last_schedule_months = {
                int(r["project_id"]): str(r["m"]) for r in cur.fetchall() if r["m"]
            }

            # ---- 手动完成痕迹（process_order=99 占位行）----
            # 背景：提前完工但没有排产计划的项目走「手动完成」补录，写入的是
            # process_order=99 / process_name='附件安装' 的占位行（plan_month 恒为 NULL）。
            # 该行既不进排产白名单（1..11）、也不进上传台账 → 排产总览此前**完全看不到痕迹**，
            # 管理员无法判断这些项目是「漏传」还是「已手动完成」。
            # 这里按 plan_date 的归属月聚合，供前端展示「手动完成」状态。
            cur.execute(
                "SELECT DISTINCT project_id, DATE_FORMAT(plan_date, '%%Y-%%m') AS m "
                "FROM process_node_plans WHERE process_order = %s AND plan_date IS NOT NULL",
                (MANUAL_COMPLETE_ORDER,),
            )
            manual_months: dict[int, set] = {}
            for r in cur.fetchall():
                if r["m"]:
                    manual_months.setdefault(int(r["project_id"]), set()).add(str(r["m"]))
    finally:
        conn.close()

    for p in rows:
        pid = p["id"]
        p["has_schedule_plan"] = (pid in month_schedule_ids) if month else (pid in has_schedule_ids)
        # 历史是否传过（白名单口径）+ 最近一次上传归属月，供前端区分
        # 「本月未上传 · 上次上传 9 月」与「从未上传」两种不同状态。
        p["has_schedule_plan_ever"] = pid in has_schedule_ids
        p["schedule_upload_month"] = last_schedule_months.get(pid)

        # 手动完成痕迹（v7.3）：供排产总览展示「手动完成」，避免提前完工项目被误读为漏传。
        #   has_manual_complete          —— 曾经手动完成过（任何月份）
        #   manual_complete_month        —— 最近一次手动完成的归属月（'YYYY-MM'）
        #   manual_completed_this_month  —— 该手动完成是否落在当前查询月份（无 month 时恒 False）
        _mmonths = manual_months.get(pid) or set()
        p["has_manual_complete"] = bool(_mmonths)
        p["manual_complete_month"] = max(_mmonths) if _mmonths else None
        p["manual_completed_this_month"] = bool(month and month in _mmonths)

        plans = plans_map.get(pid, [])
        actuals = actuals_map.get(pid, {})
        _dur = durations_map.get(pid)
        _exc_rows = exc_map_by_pid.get(pid) or []
        nodes = enrich_rows(plans, actuals, today_date, durations=_dur,
                            seg_map=seg_map_by_pid.get(pid) or {},
                            exceptions=build_exception_anchors(
                                _exc_rows, _dur, plans, today=today_date))

        # ---- 风险等级（四态互斥：exception > delayed > warning > normal）----
        # 🔴 单源 = business_logic.judge_project_risk（与 routers/projects.py 详情页共用同一函数）
        # 项目级「生效中异常」用 **原始异常表** 判定（不依赖 durations 能否反推所属套）：
        # 无时长数据的存量项目同样能进 exception 态（PRD 明确口径）。
        # 2026-10：预警期（计划关闭日当天）异常不再让项目进 exception 态 ——
        # 项目整体转「预警」（warning），次日超期才按 exception/delayed 判。
        _has_active_exc = has_active_exception(_exc_rows, today_date, exclude_warning=True)
        _has_warning_exc = has_warning_exception(_exc_rows, today_date)
        p["has_active_exception"] = _has_active_exc or _has_warning_exc   # 含预警期（前端标记用）
        p["has_warning_exception"] = _has_warning_exc
        p["risk_level"] = judge_project_risk(
            nodes, int(p.get("monthly_plan") or 0), today_date,
            has_active_exception=_has_active_exc,
            has_warning_exception=_has_warning_exc,
        )

        # 整体进度：取「具备验收」工序进度（2026-11 口径由「附件安装」改为「具备验收」）
        # 🔴 手动完成占位行（process_order=99，process_name 仍是「附件安装」）必须一并计入：
        #    它是「提前完工但无排产计划」的补录凭据，排除会让纯手动项目进度恒为 0。
        # 🔴 2026-11-12：手动完成现在会同时写「11 道工序行（含具备验收）」+「99 痕迹行」，
        #    两者代表同一笔完成量。若都计入会**双倍计数**（completed_sets=2×套数、remaining 少算）。
        #    去重规则：同 (plan_date, manager) 已存在「具备验收」行时，99 行不再重复计入；
        #    老数据（只有 99、没有 11 行）仍照常计入。
        # 🔴 2026-12-03（方案 A，用户拍板）：99 痕迹行**只在「该月完全没有真实排产行」时**才计入完成。
        #    某月一旦有真实排产（order 1..11，同项目 + 同月 + 同负责人），99 行不再计入 ——
        #    否则「先手动完成补录、后又导入同月排产」会把两笔完成叠加
        #    （实测过的反例：99 qty=3 + 导入验收 plan=2/actual=0 → 旧口径 progress 60% / completed 3，
        #     期望 0% / 0）。
        #    ⚠️ 红线：**该月无任何 1..11 行**（纯手动完成项目）时 99 照常计入，不能被误剔。
        #    月份口径：99 行 plan_month 恒为 NULL，其归属月 = plan_date 的 'YYYY-MM'。
        _sched_months = {
            (str(n.get("plan_month") or ""), str(n.get("manager") or "").strip())
            for n in plans
            if SCHEDULE_ORDER_MIN <= int(n.get("process_order") or 0) <= SCHEDULE_ORDER_MAX
        }

        def _counts_toward_completion(n: dict) -> bool:
            """该计划行是否计入「完成套数 / 整体进度」。"""
            if n.get("process_name") == COMPLETION_PROCESS_NAME:
                return True          # 具备验收行永远计入
            if int(n.get("process_order") or 0) != MANUAL_COMPLETE_ORDER:
                return False         # 其它工序不参与完成口径
            _m = str(n.get("plan_date") or "")[:7]
            if not _m:
                return True          # 无完成日期 → 无法判月，保留旧行为（计入）
            return (_m, str(n.get("manager") or "").strip()) not in _sched_months

        comp_plans = [n for n in plans if _counts_toward_completion(n)]
        att_plan_qty = sum(int(n["plan_qty"] or 0) for n in comp_plans)
        att_actual_qty = sum(
            int(actuals.get(n["id"], {}).get("actual_qty", 0) or 0)
            for n in comp_plans
        )
        p["progress_pct"] = float(round(att_actual_qty / att_plan_qty * 100, 1)) if att_plan_qty else 0.0

        # 已完成 / 剩余套数：复用上面已算好的 att_actual_qty，不新增查询
        p["completed_sets"] = att_actual_qty
        # v7.5（2026-11）：把「整体进度」的分母一并返回，前端进度条 hover 展示
        #   「已完成 X 套 / 本月计划 Y 套」，X/Y 与 progress_pct **同源同分母**，
        #   保证 100% ↔ X==Y、16.7% ↔ 1/6，用户不会再看到「3/25 却是满条」的口径错位。
        # 注意：此处必须用 att_plan_qty（具备验收计划合计；字段名为兼容旧前端保留），**不是** contract_count
        #   （合同总数）也不是 monthly_plan（本月计划出品，语义不同）——三者不可互换。
        p["att_plan_qty"] = att_plan_qty
        # 剩余口径：contract_count = 项目总数（用户口径 2026-08-31 澄清）；
        # monthly_plan 是「本月待完成套数」，语义不同，**不做回退**
        _total = int(p.get("contract_count") or 0)
        p["remaining_sets"] = max(0, _total - att_actual_qty)

    # status 按风险等级在内存过滤（all / None / 其它值 → 不过滤）
    # 🔴 2026-11：白名单必须含 exception，否则「筛选异常」恒返回空、KPI 与列表对不上。
    if status in ("normal", "warning", "delayed", "exception"):
        rows = [p for p in rows if p.get("risk_level") == status]

    total = len(rows)
    items = rows[skip: skip + limit]
    return items, total


# ---------- 项目编辑 / 删除 / 计划重排 ----------

@_invalidates_dashboard
def update_project(project_id: int, data: dict) -> None:
    """更新项目信息（仅更新 data 中出现的字段）。"""
    from database import update_project as _fn
    _fn(project_id, data)


@_invalidates_dashboard
def delete_project(project_id: int) -> None:
    """删除项目（级联删除工序/异常/里程碑等关联数据，行为与原版一致）。"""
    from database import delete_project as _fn
    _fn(project_id)
def get_node_plan_by_id(node_id: int) -> dict | None:
    """按 id 查询单个节点计划。"""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM process_node_plans WHERE id = %s", (node_id,))
            return cur.fetchone()
    finally:
        conn.close()


@_invalidates_dashboard
def create_node_exception(exc: dict) -> int:
    """新增异常记录，返回 id。

    「异常精确到套」（2026-10）：可选写入 ``set_seq`` / ``set_d0``（该异常指向第几套 +
    该套下料计划日快照），均为 **NULL 可空**——老调用方不传即写 NULL，历史行为不变
    （判定层对 set_seq IS NULL 的异常仍走中位数反推，逐条结果与改造前一致）。
    """
    params = dict(exc)
    # 老调用方（不传套号）→ 显式补 None，保证命名参数齐全、INSERT 不 KeyError
    params.setdefault("set_seq", None)
    params.setdefault("set_d0", None)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO node_exceptions
                  (project_id, node_id, process_name, plan_date, responsibility_category,
                   reason_detail, handler, planned_close_date, measures, status,
                   set_seq, set_d0)
                VALUES
                  (%(project_id)s, %(node_id)s, %(process_name)s, %(plan_date)s,
                   %(responsibility_category)s, %(reason_detail)s, %(handler)s,
                   %(planned_close_date)s, %(measures)s, %(status)s,
                   %(set_seq)s, %(set_d0)s)
                """,
                params,
            )
            return cur.lastrowid
    finally:
        conn.close()


def get_node_exceptions_by_project(project_id: int, month: str | None = None) -> list[dict]:
    """查询项目下的异常记录（按创建时间倒序）。

    🔴 2026-11-06 用户口径（方案 A：严格按月）：
      ``month`` 非空时只返回 **提报属月 = month** 的记录
      （``DATE_FORMAT(created_at, '%%Y-%%m') = month``）。
      归属键选 ``created_at``（提报时间）而不是 plan_date / planned_close_date：
        - ``plan_date`` 会因异常重算/顺延漂移（eff 改造后已不等于原排产日），不能当归属键；
        - ``planned_close_date`` 是承诺时间，不是发生时间；
        - 与「提报情况总览」的 exceptions 事实口径一致（那边就是按 DATE(created_at)）。
      ⚠️ 方案 A 的已知代价：上月提报、至今未关闭的异常，在**本月视图不再出现**
         （用户明确选择「一个月处理一个月」）。
      ``month`` 为空 → 保持历史行为（返回项目全部异常，供历史/兼容调用方）。

    Args:
        project_id: 项目 ID
        month: 'YYYY-MM'；None = 全部历史

    Returns:
        list[dict]: 异常记录行
    """
    m = str(month).strip()[:7] if month else ""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if m:
                cur.execute(
                    "SELECT * FROM node_exceptions WHERE project_id = %s "
                    "AND DATE_FORMAT(created_at, '%%Y-%%m') = %s "
                    "ORDER BY created_at DESC",
                    (project_id, m),
                )
            else:
                cur.execute(
                    "SELECT * FROM node_exceptions WHERE project_id = %s ORDER BY created_at DESC",
                    (project_id,),
                )
            return [row for row in cur.fetchall()]
    finally:
        conn.close()


def get_open_exception_processes(project_id: int, today=None) -> dict[str, int]:
    """查询项目下**生效中**异常按工序聚合的数量：{process_name: 数量}。

    用于工序卡片显示「存在异常」标签并把该工序置为预警态。
    - 生效中 = status 不为 'closed'（pending / processing 都算；NULL 视为未关闭，防御历史脏数据）
      **且** (planned_close_date IS NULL OR planned_close_date >= today)
      —— 已过计划关闭日（expired）的异常暂停失效，不再计入「存在异常」。
      🔴 today 由 Python 传入，**禁止**在 SQL 里用 CURDATE()（时区/业务日历双口径会漂）。
    - 直接用 node_exceptions.process_name（该列 NOT NULL，提报时写入），
      **不 JOIN process_node_plans**：排产重导会删旧节点，JOIN 会让历史异常查不到
    - 独立工序（累计完成/发运）若有异常也会返回，由调用方决定是否展示

    Args:
        project_id: 项目 ID
        today: 基准日（None → 业务时区今天）

    Returns:
        dict[str, int]: {process_name: 生效中异常数量}
    """
    today_s = str(today if today is not None else business_today())[:10]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT process_name, COUNT(*) AS cnt
                FROM node_exceptions
                WHERE project_id = %s
                  AND (status IS NULL OR status <> 'closed')
                  AND (planned_close_date IS NULL OR planned_close_date >= %s)
                GROUP BY process_name
                """,
                (project_id, today_s),
            )
            return {row["process_name"]: int(row["cnt"]) for row in cur.fetchall()}
    finally:
        conn.close()


def get_node_exceptions_batch(project_ids: list[int]) -> dict[int, list[dict]]:
    """批量查询多项目的异常记录（**含已关闭**）→ {project_id: [异常行, ...]}。

    用途：项目列表的「风险等级 / 逾期」需要按异常的暂停与重算口径计算，逐项目查询会
    造成 N+1；此处按 900 分片一次取回。

    ⚠️ 与 ``get_open_exception_processes`` 同口径：**不 JOIN process_node_plans**
    （排产重导会删旧节点，JOIN 会让历史异常查不到），只按 project_id 过滤。
    缺表/查询失败时抛异常，由调用方决定是否降级（列表页降级为"无异常"）。

    🔴 必须取回 ``planned_close_date``（2026-11）：调用方据此判 active/expired。
       漏掉该列会让 active 判定在**列表/KPI/排名全域**退化成「永不到期」（到期不失效）。
    """
    if not project_ids:
        return {}
    by_pid: dict[int, list[dict]] = {}
    ids = [int(pid) for pid in project_ids]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            for i in range(0, len(ids), 900):
                chunk = ids[i:i + 900]
                fmt = ",".join(["%s"] * len(chunk))
                cur.execute(
                    f"SELECT id, project_id, node_id, process_name, plan_date, status, "
                    f"created_at, updated_at, closed_at, planned_close_date FROM node_exceptions "
                    f"WHERE project_id IN ({fmt})",
                    tuple(chunk),
                )
                for row in cur.fetchall():
                    by_pid.setdefault(int(row["project_id"]), []).append(dict(row))
    finally:
        conn.close()
    return by_pid


def get_node_exception_by_id(exc_id: int) -> dict | None:
    """按 id 查询单条异常。"""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM node_exceptions WHERE id = %s", (exc_id,))
            return cur.fetchone()
    finally:
        conn.close()


@_invalidates_dashboard
def update_node_exception(exc_id: int, fields: dict) -> bool:
    """更新异常（仅允许白名单字段；status=closed 时自动写 closed_at）。"""
    allowed = {"responsibility_category", "reason_detail", "handler",
               "planned_close_date", "measures", "status",
               # 2026-11 问题管控看板：严重等级（high/medium/low 由路由层校验）
               "severity"}
    sets = [f"{k}=%({k})s" for k in fields if k in allowed]
    if not sets:
        return False
    fields["id"] = exc_id
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            sql = f"UPDATE node_exceptions SET {', '.join(sets)}, updated_at=NOW() WHERE id = %(id)s"
            if fields.get("status") == "closed" and "closed_at" not in fields:
                sql = sql.replace("updated_at=NOW()", "updated_at=NOW(), closed_at=NOW()")
            cur.execute(sql, fields)
            return cur.rowcount > 0
    finally:
        conn.close()


def get_issue_board_rows(month: str | None = None, status: str | None = None,
                         severity: str | None = None, project_id: int | None = None,
                         keyword: str | None = None,
                         big_area_person: str | None = None,
                         today: str | None = None) -> list[dict]:
    """问题管控看板数据（一条 SQL，含项目名与大区）——桥接根目录 database.py 同名函数。"""
    from database import get_issue_board_rows as _fn
    return getattr(_fn, "__wrapped__", _fn)(
        month, status, severity, project_id, keyword, big_area_person, today)


def get_node_exceptions_by_node(node_id: int) -> list[dict]:
    """按 node_id 查询异常（供弹窗展示，按创建时间倒序）。"""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM node_exceptions WHERE node_id = %s ORDER BY created_at DESC",
                (node_id,),
            )
            return [row for row in cur.fetchall()]
    finally:
        conn.close()


@_invalidates_dashboard
def delete_exception_by_id(exception_id: int) -> int:
    """删除单条异常记录（**仅** node_exceptions 该行，不动实际进度/计划行）。

    桥接根目录 ``database.py`` 的同名函数。
    ⚠️ 根 database.py 新增函数必须在此同步 re-export，否则 ``db.delete_exception_by_id``
    抛 AttributeError → FastAPI 默认 500（本项目最高频踩坑点）。

    语义（与业务口径一致）：
      - 删除异常 = 该异常的「暂停 / 已关闭后重算计划日」影响**同时解除**；
        判定逻辑（services/business_logic.py）一行不改，下次读取自然回到无异常口径。
      - 幂等：记录不存在 / 已被删除 → 返回 0（由路由层决定 404）。

    Args:
        exception_id: 异常记录主键（node_exceptions.id）

    Returns:
        int: 实际删除行数（1 = 成功，0 = 不存在或已被删除）
    """
    from database import delete_exception_by_id as _fn
    return getattr(_fn, "__wrapped__", _fn)(int(exception_id))


# ---------- 用户（认证：大区行级隔离 v5.0） ----------

# 用户查询短缓存（2026-10 性能优化）：
# 每个需认证的请求都会经 deps.get_current_user → get_user_by_id 查一次 users 表
# （一次建连 + 一次查询）。用户信息读多写极少 → 30 秒 TTL 内存缓存。
# 失效：upsert_user（新建/改角色/改大区/改状态）同步清空；TTL ≤ 60s 兜底，
#       保证「用户被删除/停用/改角色/改密码」最迟 30 秒内对所有新请求生效。
USER_CACHE_TTL_SECONDS = _env_float("USER_CACHE_TTL_SECONDS", 30.0)
_user_cache = TTLCache("user_by_id", USER_CACHE_TTL_SECONDS, max_entries=2048)


def invalidate_user_cache(uid: int | None = None) -> int:
    """失效用户缓存：``uid`` 给定则只清该用户，否则清空全部。"""
    if uid is None:
        return _user_cache.invalidate()
    return _user_cache.invalidate(int(uid))


@_invalidates_dashboard
def upsert_user(username: str, password_hash: str, role: str,
                big_area_name: str = '', status: str = 'active') -> int:
    """插入或更新用户（唯一键 username；已存在保留原密码哈希），返回用户 id。

    写后清空用户缓存：角色 / 大区 / 状态变更必须立刻对新请求生效。
    """
    from database import upsert_user as _fn
    try:
        return getattr(_fn, "__wrapped__", _fn)(username, password_hash, role,
                                                big_area_name, status)
    finally:
        invalidate_user_cache()


def get_user_by_username(username: str) -> dict | None:
    """按用户名查询用户（不存在返回 None）。"""
    from database import get_user_by_username as _fn
    return getattr(_fn, "__wrapped__", _fn)(username)


def get_user_by_id(uid: int) -> dict | None:
    """按 id 查询用户（不存在返回 None）。

    性能（2026-10）：USER_CACHE_TTL_SECONDS（默认 30s）进程内缓存，命中 0 次查库；
    返回**副本**，调用方改动不会污染缓存。写用户（upsert_user）后立即失效。
    """
    try:
        key = int(uid)
    except (TypeError, ValueError):
        from database import get_user_by_id as _fn_raw
        return getattr(_fn_raw, "__wrapped__", _fn_raw)(uid)

    cached = _user_cache.get(key)
    if cached is not None:
        return dict(cached)

    from database import get_user_by_id as _fn
    user = getattr(_fn, "__wrapped__", _fn)(key)
    if user:
        _user_cache.set(key, dict(user))
    return user



def get_closed_exceptions_by_project(project_id: int) -> list[dict]:
    """查询项目下所有已关闭的历史异常记录（按关闭时间倒序）。"""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, project_id, node_id, process_name, plan_date,
                       responsibility_category, reason_detail, handler,
                       planned_close_date, measures, status, created_at, updated_at, closed_at
                FROM node_exceptions
                WHERE project_id = %s AND status = 'closed'
                ORDER BY closed_at DESC, updated_at DESC
                """,
                (project_id,),
            )
            return [row for row in cur.fetchall()]
    finally:
        conn.close()


# ---------- 提报情况总览（v7.6） ----------

def get_submission_board_aggregates(month_start: str, month_end: str,
                                    big_area_person: str | None = None) -> dict:
    """「提报情况总览」矩阵的 3 组聚合事实（计划 / 填报 / 异常，按 负责人×日期）。

    实现与口径见根 ``database.py`` 同名函数（仅 3 条 GROUP BY 查询，无 N+1）。
    """
    from database import get_submission_board_aggregates as _fn
    return getattr(_fn, "__wrapped__", _fn)(month_start, month_end, big_area_person)


# ---------- 提报情况总览 · 人工覆盖（v7.7） ----------
# ⚠️ 根 database.py 新增函数必须在此同步 re-export，否则 `db.xxx`
#    抛 AttributeError → FastAPI 默认 500（本项目最高频的坑）。

def get_submission_overrides(month_start: str, month_end: str) -> dict:
    """某自然月的人工覆盖映射 → {(manager, 'YYYY-MM-DD'): 'missed' | 'on_time'}。"""
    from database import get_submission_overrides as _fn
    return getattr(_fn, "__wrapped__", _fn)(month_start, month_end)


def get_submission_override_records(month_start: str, month_end: str) -> list[dict]:
    """某自然月的人工覆盖明细行（含 updated_by/updated_at，供前端 tooltip）。"""
    from database import get_submission_override_records as _fn
    return getattr(_fn, "__wrapped__", _fn)(month_start, month_end)


@_invalidates_dashboard
def get_submission_miss_snapshots(month_start: str, month_end: str) -> list[dict]:
    """取某月已固化的提报漏报快照（判定后固化，供矩阵读快照）。"""
    from database import get_submission_miss_snapshots as _fn
    return getattr(_fn, "__wrapped__", _fn)(month_start, month_end)


def save_submission_miss_snapshots(rows: list[dict]) -> int:
    """批量写入漏报快照（INSERT IGNORE，幂等）。"""
    from database import save_submission_miss_snapshots as _fn
    return getattr(_fn, "__wrapped__", _fn)(rows)


def clear_submission_miss_snapshots(stat_date: str | None = None,
                                   manager: str | None = None,
                                   month_start: str | None = None,
                                   month_end: str | None = None) -> int:
    """清除漏报快照（管理员手动调整 / 撤销固化）。"""
    from database import clear_submission_miss_snapshots as _fn
    return getattr(_fn, "__wrapped__", _fn)(stat_date, manager, month_start, month_end)


def save_submission_overrides(items: list[dict], updated_by: str = "") -> dict:
    """批量保存人工覆盖（'missed'/'on_time' → UPSERT，'auto' → DELETE），单事务。

    Returns:
        dict: {'upserted': int, 'deleted': int}
    """
    from database import save_submission_overrides as _fn
    return getattr(_fn, "__wrapped__", _fn)(items, updated_by)
