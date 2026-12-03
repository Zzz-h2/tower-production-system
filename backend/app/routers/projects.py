# -*- coding: utf-8 -*-
"""项目相关 API：列表（搜索/筛选/分页）、手动添加、详情、节点计划、预警。"""
from datetime import date, datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..core import db
from ..core.deps import get_current_user, get_scope_big_area, require_admin, require_project_access
from ..core.timeutil import business_today
from ..schemas import ManualCompleteRequest, ProjectUpdateRequest
from ..services.node_service import build_overview, build_process_detail, enrich_rows
from ..services.business_logic import (judge_project_risk, has_active_exception,
                                       has_warning_exception)

router = APIRouter(prefix="/api/projects", tags=["projects"])


# ============ 手动添加项目请求体 ============
class ProjectCreate(BaseModel):
    """手动添加项目：5 必填 + 选填；服务端做非空/整数校验。

    ⚠️ 与 ProjectUpdateRequest / database 白名单保持一致；漏声明字段会被 Pydantic 静默忽略。
    """
    project_name: Optional[str] = None       # 项目名称 *
    machine_type: Optional[str] = None         # 机型 *
    factory_name: Optional[str] = None         # 钢塔厂家 *
    delivery_person: Optional[str] = None      # 交付负责人 *
    big_area_person: Optional[str] = None      # 大区负责人（选填）
    contract_count: Optional[int] = None       # 合同总数（选填；此前漏声明 → 新增时不落库）
    monthly_plan: Optional[int] = None          # 本月计划出品数量 *
    last_month_output: Optional[int] = None    # 截止上月出品（选填）
    plan_start_date: Optional[str] = None      # 计划开工日期（选填）
    plan_end_date: Optional[str] = None        # 计划交付日期（选填）


@router.get("")
def list_projects(
    keyword: Optional[str] = None,
    person: Optional[str] = None,
    status: Optional[str] = None,
    page: int = 1,
    page_size: int = 10,
    month: Optional[str] = None,
    big_area_person: Optional[str] = None,
    user: dict = Depends(get_current_user),
):
    """项目列表（总览页）：支持模糊搜索、负责人/大区负责人/状态筛选、调度令月份过滤、服务端分页。

    行级隔离：big_area 用户强制只看本大区（忽略前端 big_area_person 参数）；admin 透传前端筛选。
    """
    scope = get_scope_big_area(user)
    eff = scope if user["role"] == "big_area" else big_area_person
    page = max(1, int(page))
    page_size = max(1, int(page_size))
    skip = (page - 1) * page_size
    items, total = db.get_projects_filtered(
        keyword, person, status, skip, page_size, month, eff
    )
    # 兜底字段，保证前端渲染不报错
    for p in items:
        p.setdefault("progress_pct", 0)
        # 「整体进度」hover 的分母：已完成套数 / 本月计划套数（与 progress_pct 同源）
        p.setdefault("att_plan_qty", 0)
        p.setdefault("risk_level", "normal")
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/export")
def export_projects(month: Optional[str] = None, user: dict = Depends(get_current_user)):
    """导出指定调度令月份计划完成情况（全量，不分页）。

    口径与列表/KPI 完全一致：按 projects.created_at 年月过滤，进度为「具备验收」实时完成率（2026-11 起）。
    行级隔离：big_area 用户导出仅本大区；admin 导出全量。
    """
    scope = get_scope_big_area(user)
    items, total = db.get_projects_filtered(None, None, None, 0, 100000, month, scope)
    result = []
    for p in items:
        result.append({
            "project_name": p.get("project_name", ""),
            "machine_type": p.get("machine_type", ""),
            "factory_name": p.get("factory_name", ""),
            "contract_count": p.get("contract_count"),
            "last_month_output": int(p.get("last_month_output", 0) or 0),
            "monthly_plan": int(p.get("monthly_plan", 0) or 0),
            "progress_pct": float(p.get("progress_pct", 0.0) or 0.0),
            "delivery_person": p.get("delivery_person", ""),
            "big_area_person": p.get("big_area_person", ""),
            # 风险状态（2026-11）：与列表/ KPI 同一 risk_level 单源，导出不再缺"风险状态"列
            "risk_level": p.get("risk_level", "normal") or "normal",
        })
    return {"month": month, "total": total, "items": result}


@router.post("")
def create_project(payload: ProjectCreate, user: dict = Depends(require_admin)):
    """手动添加项目：四字段唯一键查重；新项目自动初始化工序 + 风险。（仅 admin）"""
    data = payload.model_dump()

    # 1) 5 必填非空校验
    for f in ["project_name", "machine_type", "factory_name", "delivery_person"]:
        if not data.get(f) or not str(data[f]).strip():
            raise HTTPException(status_code=400, detail=f"字段 {f} 不能为空")
    if data.get("monthly_plan") is None:
        raise HTTPException(status_code=400, detail="本月计划出品数量不能为空")
    try:
        data["monthly_plan"] = int(data["monthly_plan"])
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="本月计划出品数量必须为整数")
    # 与原版 Streamlit _render_add_project_form 一致：本月计划出品必须为正整数
    if data["monthly_plan"] <= 0:
        raise HTTPException(status_code=400, detail="本月计划出品必须大于 0")
    if data.get("last_month_output") is not None:
        try:
            data["last_month_output"] = int(data["last_month_output"])
        except (ValueError, TypeError):
            data["last_month_output"] = 0
    else:
        data["last_month_output"] = 0

    # 2) 四字段唯一键查重（名称+厂家+负责人+机型）
    dup = db.get_duplicate_project(
        data["project_name"], data["factory_name"],
        data["delivery_person"], data["machine_type"],
    )
    if dup:
        raise HTTPException(
            status_code=409,
            detail="该项目已存在（名称+厂家+负责人+机型重复）",
        )

    # 3) 写入（upsert 返回 (project_id, is_new)）
    pid, is_new = db.upsert_project(data)
    # 废弃 processes 表初始化与 risk_level 写入：风险等级由 node_plans+node_actuals 实时计算

    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目创建后未找到")
    return project


@router.get("/persons")
def list_persons(month: Optional[str] = None, user: dict = Depends(get_current_user)):
    """交付负责人下拉（统一口径，2026-11）。

    - ``month`` 非空 → 只返回**该排产归属月内有排产计划**的负责人
      （上月有、当月无的人不再出现；排产白名单 process_order 1..11）；
    - ``month`` 为空 → 兼容旧行为（projects 全量交付负责人）；
    - 排序：拼音升序（``CONVERT(... USING gbk)``），与其它下拉一致。

    行级隔离：big_area 用户仅返回本大区的负责人；admin 返回全量。
    """
    return {"items": db.get_all_persons(big_area_person=get_scope_big_area(user),
                                        month=month)}


@router.get("/big-area-persons")
def list_big_area_persons(user: dict = Depends(get_current_user)):
    """返回所有大区负责人（去重排序，供主页面下拉框使用；与筛选结果隔离）。

    行级隔离：big_area 用户仅返回自己所属大区；admin 返回全量。
    """
    if user.get("role") == "big_area":
        name = user.get("big_area_name")
        return {"items": [name] if name else []}
    return {"items": db.get_all_big_area_persons()}


@router.get("/{pid}")
def get_project(pid: int, month: Optional[str] = None,
                user: dict = Depends(get_current_user)):
    """项目详情（基本信息 / 进度 / 风险）。行级隔离：非本大区项目返回 404 防探测。

    排产按月隔离（v7.4）：带 month 时进度/风险按该排产归属月口径计算（该月 ∪ 未标注月行），
    与「节点计划」页同月一致；不带 month 时保持跨月汇总的历史行为。
    """
    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_access(project, user)

    mth = month.strip() if month and month.strip() else None
    # 基准日：本入口取一次，逐层透传（禁止 SQL CURDATE / date.today()）
    today = business_today()
    # 风险等级：基于 node_plans + node_actuals 实时判定
    plans = db.get_node_plans(pid, None, mth)
    actuals = db.get_node_actuals(pid)
    durations = db.get_project_process_durations(pid, None, mth)   # 工序时间规则升级：按套时长/偏移
    # 按段填报（v7.1 行级化）：按段提报的行（已完成段数>0）→ 进行中，不判「逾期未完成」（与弹窗口径一致）
    from ..services.node_service import load_node_segments, load_exception_context
    _exc_anchors, _exc_by_node = load_exception_context(pid, durations, plans, today=today)
    rows = enrich_rows(plans, actuals, today, durations=durations,
                       seg_map=load_node_segments(pid),
                       exceptions=_exc_anchors, node_exceptions=_exc_by_node)

    # 风险等级（四态互斥：exception > delayed > warning > normal）
    # 🔴 判定单源 = business_logic.judge_project_risk（与 db.get_projects_filtered 共用）
    # 「项目级生效中异常」直接复用本请求已加载的 _exc_by_node（条目带 active，不额外查库）。
    # 2026-10：预警期异常 → 项目转「预警」（与列表同口径，单源判定）
    _has_active_exc = has_active_exception(_exc_by_node, today, exclude_warning=True)
    _has_warning_exc = has_warning_exception(_exc_by_node, today)
    project["has_warning_exception"] = _has_warning_exc
    project["risk_level"] = judge_project_risk(
        rows, int(project.get("monthly_plan") or 0), today,
        has_active_exception=_has_active_exc,
        has_warning_exception=_has_warning_exc,
    )

    return project


@router.delete("/{pid}/node-plans")
def clear_node_plans(pid: int, user: dict = Depends(require_admin)):
    """清空项目的全部节点计划（用于重置脏数据/历史测试数据）。（仅 admin）"""
    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_access(project, user)
    db.delete_all_node_plans(pid)  # 彻底清空该项目所有节点计划（含独立工序）
    return {"message": "✅ 已清空该项目的节点计划"}


def _manual_complete_stats(pid: int, month: Optional[str] = None,
                           exclude_date: Optional[str] = None) -> dict:
    """手动完成弹窗与保存校验**共用**的完成量统计（2026-11-06 统一口径）。

    口径说明（重要）：
      - 只统计「完成判定工序」（2026-11 起为 ``具备验收``；常量见 ``core/config.COMPLETION_PROCESS_NAME``），
        并**按 process_order 区分来源**：
        · ``具备验收``（1..11）→ 排产行的实际完成量（``scheduled``）；
        · ``99`` 手动完成占位行 → ``manual``（其 process_name 仍是「附件安装」，但**必须计入**：
          它本身就是「手动补录的已完成套数」，排除会让纯手动项目恒显示 0 套）；
      - ``month`` 非空 → 只统计该月：排产行按 plan_month、99 行按 plan_date 月份
        （由 ``get_node_plans(pid, None, month)`` 统一处理）；
        ``month`` 为空 → 跨月累计（合同累计口径，历史行为）。
      - ``exclude_date`` → 保存时「同日覆盖」用：把该日期的旧值排除，避免「报满后想改小被误拒」。

    Returns:
        dict: ``{scheduled, manual, total}``（total = scheduled + manual）
    """
    plans = db.get_node_plans(pid, None, month)
    actuals = db.get_node_actuals(pid)
    scheduled = 0
    manual = 0
    completion_name = db.COMPLETION_PROCESS_NAME      # 2026-11：具备验收
    # 🔴 2026-12-03（方案 A）：99 痕迹行只在「该月无任何真实排产行」时计入 →
    #    同项目 + 同月（99 行取 plan_date 的 'YYYY-MM'）+ 同负责人存在 order 1..11 行 → 99 不计。
    #    （等价于列表 / 排名口径；红线：纯手动完成项目仍计入）
    _sched_months = {
        (str(n.get("plan_month") or ""), str(n.get("manager") or "").strip())
        for n in (plans or [])
        if 1 <= int(n.get("process_order") or 0) <= 11
    }
    for n in plans or []:
        order = int(n.get("process_order") or 0)
        is_manual_row = order == db.MANUAL_COMPLETE_ORDER
        # 完成来源只有两类：
        #   ① 排产来源 = 「具备验收」工序行（2026-11 由「附件安装」改口径）；
        #   ② 手动来源 = process_order=99 的补录行（process_name 仍是「附件安装」）。
        if not is_manual_row and str(n.get("process_name") or "") != completion_name:
            continue
        if not is_manual_row and not (1 <= order <= 11):
            continue
        if is_manual_row:
            _m = str(n.get("plan_date") or "")[:7]
            if _m and (_m, str(n.get("manager") or "").strip()) in _sched_months:
                continue      # 该月已有真实排产行 → 99 痕迹行不计入（避免与导入数据叠加）
        qty = int((actuals.get(n.get("id"), {}) or {}).get("actual_qty", 0) or 0)
        if exclude_date and str(n.get("plan_date") or "")[:10] == exclude_date:
            qty = 0
        if is_manual_row:
            manual += qty
        else:
            scheduled += qty
    return {"scheduled": scheduled, "manual": manual, "total": scheduled + manual}


@router.get("/{pid}/manual-completes")
def list_manual_completes(pid: int, month: Optional[str] = None,
                          user: dict = Depends(get_current_user)):
    """列出该项目的手动完成记录（供「手动完成」弹窗展示 / 修改 / 减少）。（仅 admin 可改，此处只读）

    返回：
      items            [{node_plan_id, plan_date, plan_qty, actual_qty, manager, report_date}]
      contract_count   合同总数
      completed_sets   当月已完成套数（「具备验收」＋ 手动完成 99 行，与保存时的上限口径一致）
      remaining_sets   剩余未完成套数

    排产按月隔离（2026-10-10）：99 占位行无排产归属月，按 **完成时间(plan_date)所在月** 归属；
    传 month 时只返回该完成月的记录（弹窗默认按月看，避免「跨月重复展示」）。
    """
    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_access(project, user)

    mth = month.strip() if month and month.strip() else None
    items = db.get_manual_completes(pid, mth)
    total = int(project.get("contract_count") or 0)
    # 🔴 2026-11-06：统计与 items **同一个月口径**（不再用全月 get_node_plans(pid)）；
    #    99 行按「手动补录的完成量」计入，不重复也不漏。
    #    `completed_sets` = **当月**完成量（与上方明细条数同源）；
    #    `cumulative_completed` = 跨月累计（合同累计口径，与 remaining_sets 同源）。
    stats_month = _manual_complete_stats(pid, mth)
    stats_all = _manual_complete_stats(pid, None)
    return {
        "items": items,
        "month": mth,
        "contract_count": total,
        "completed_sets": stats_month["total"],
        "scheduled_completed": stats_month["scheduled"],
        "manual_completed": stats_month["manual"],
        "cumulative_completed": stats_all["total"],
        "remaining_sets": max(0, total - stats_all["total"]),
    }


@router.delete("/{pid}/manual-completes/{node_plan_id}")
def delete_manual_complete(pid: int, node_plan_id: int, user: dict = Depends(require_admin)):
    """删除一条手动完成记录（纠正误录 / 减少已录完成套数）。（仅 admin）

    2026-11-12：删除 99 痕迹行时**级联删除同批手动补录的 11 道工序行**
    （同项目 + order 1..11 + 同 plan_date + 同 manager；90/91 独立工序与其它日期的真排产绝不动）。
    整体在一个事务内完成，返回 ``deleted`` = 实际删除的计划行数（1 + 被级联的 1..11 行）。
    """
    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_access(project, user)
    deleted = db.delete_manual_complete(pid, node_plan_id)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail={"code": "MANUAL_COMPLETE_NOT_FOUND",
                    "message": "该手动完成记录不存在（或已被删除）"},
        )
    return {"message": "✅ 已删除该手动完成记录（并清理其补全的工序行）",
            "deleted": deleted, "node_plan_id": node_plan_id}


@router.post("/{pid}/manual-complete")
def manual_complete(pid: int, payload: ManualCompleteRequest, user: dict = Depends(require_admin)):
    """手动完成：为「提前完工但无排产计划」的项目补录完成数量。（仅 admin）

    2026-11-12 口径（用户：手动完成 = 整套工序都完成）：
      - 写入 99 痕迹行（判定时计入「具备验收」完成口径，保留以便区分"排产填的/手动补的"）；
      - **并补全 11 道调度工序的计划行 + 实际完成**（plan_date = 完成日期、plan_month = 该月）；
      - 之后若导入排产，`insert_node_plans` 会把这些行整体覆盖掉（与现状一致）。
    """
    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_access(project, user)

    # 🔴 2026-11-12 用户口径：**「隔月后就不受该条件影响」** —— 只有「**本月**真的导入过排产」
    #    才拒绝手动完成；历史上传过、本月没传 → 允许补录（用户截图场景：华润浮山 100MW）。
    #
    # 判据**完全复用项目列表的 `has_schedule_plan` 同一函数**（`_month_schedule_ids`）：
    #   ① `order 1..11` 且 `plan_month = 本月` 的行（**排除手动补录行**：同 plan_date+manager 有 99 行）；
    #   ② `schedule_imports.plan_month = 本月`（上传台账）。
    #   → 「列表说本月未上传」⇔「这里放行」，两处永远一致，不存在第三套判断。
    # month 取请求体（弹窗会带当前查看月份）；缺省用业务今日所在自然月，与列表默认口径一致。
    _mth = (payload.month or "").strip()[:7] or business_today().strftime("%Y-%m")
    _month_scheduled = pid in db.get_month_schedule_project_ids(_mth)
    if _month_scheduled:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "HAS_SCHEDULE_PLAN",
                "message": f"该项目 {_mth} 已上传排产计划，手动完成登记不适用（排产进度会与手动数据重复计算）；"
                           f"其他月份不受影响",
            },
        )

    # ---- 负责人解析与校验（v6.0 多负责人；手动完成必须归属，否则排名漏统计）----
    managers = db.split_managers(project.get("delivery_person"))
    mgr = payload.manager.strip() if (payload.manager and payload.manager.strip()) else None
    if len(managers) > 1:
        if not mgr:
            raise HTTPException(
                status_code=400,
                detail=f"该项目有 {len(managers)} 位负责人（{'/'.join(managers)}），请先选择本次手动完成归属的负责人",
            )
        if mgr not in managers:
            raise HTTPException(
                status_code=400,
                detail=f"负责人「{mgr}」不在该项目的负责人名单内（{'/'.join(managers)}）",
            )
    elif len(managers) == 1:
        mgr = mgr or managers[0]

    complete_date = (payload.complete_date or "").strip()
    try:
        datetime.strptime(complete_date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail={"code": "BAD_DATE", "message": "完成时间格式必须为 YYYY-MM-DD"},
        )

    try:
        complete_qty = int(payload.complete_qty)
    except (TypeError, ValueError):
        complete_qty = 0
    if complete_qty <= 0 or complete_qty != payload.complete_qty:
        raise HTTPException(
            status_code=400,
            detail={"code": "BAD_QTY", "message": "完成套数必须为正整数"},
        )

    # 剩余上限口径（用户 2026-08-31 澄清）：contract_count = 项目总数；monthly_plan = 本月待完成套数，语义不同，不做回退
    _total = int(project.get("contract_count") or 0)
    if _total <= 0:
        raise HTTPException(
            status_code=400,
            detail={"code": "NO_REMAINING",
                    "message": "该项目未设置合同总数，无法确定剩余未完成数量，请先在项目中填写合同总数"},
        )
    # 🔴 2026-11-06：与「手动完成」弹窗共用同一个统计函数（口径不会漂）。
    #    保存上限一律用**跨月累计**（合同口径）：项目总完成量不能超过合同数；
    #    并排除「同日覆盖」那条旧记录（否则报满后想改小会被误拒）。
    done = _manual_complete_stats(pid, None, exclude_date=complete_date)["total"]
    remaining = max(0, _total - done)

    if complete_qty > remaining:
        raise HTTPException(
            status_code=400,
            detail={"code": "QTY_EXCEED_REMAINING",
                    "message": f"完成套数不能超过剩余未完成 {remaining} 套"},
        )

    node_plan_id = db.upsert_manual_complete(pid, complete_qty, complete_date, mgr)
    return {
        "message": f"✅ 已手动完成 {complete_qty} 套",
        "node_plan_id": node_plan_id,
        "manager": mgr,
        "completed_sets": done + complete_qty,
        "remaining_sets": remaining - complete_qty,
    }


@router.put("/{pid}")
def update_project(pid: int, payload: ProjectUpdateRequest, user: dict = Depends(require_admin)):
    """编辑项目信息（仅更新提交的字段；空项目名/非法整数返回 400）。（仅 admin，归属兜底）"""
    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_access(project, user)

    data = {k: v for k, v in payload.model_dump().items() if v is not None}
    if "project_name" in data and not str(data["project_name"]).strip():
        raise HTTPException(status_code=400, detail="项目名称不能为空")
    for f in ("last_month_output", "monthly_plan", "contract_count"):
        if f in data and data[f] is not None:
            try:
                data[f] = int(data[f])
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail=f"字段 {f} 必须为整数")
            if data[f] < 0:
                raise HTTPException(status_code=400, detail=f"字段 {f} 不能为负数")

    if data:
        db.update_project(pid, data)

    # 合同总数变更后，同步独立工序「合同占位行」的 plan_qty（只改 plan_date IS NULL 的占位行，
    # 不触碰用户已填报的日期行），保证任何读取占位行的路径与项目主表一致。
    if "contract_count" in data:
        db.update_independent_contract_qty(pid, data["contract_count"])

    # 废弃 processes 表工序重排与 risk_level 写入：风险等级由 node_plans+node_actuals 实时计算

    return db.get_project_by_id(pid)


@router.delete("/{pid}")
def delete_project(pid: int, user: dict = Depends(require_admin)):
    """删除项目（含工序/异常/里程碑等关联数据，行为与原版一致）。（仅 admin，归属兜底）"""
    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_access(project, user)
    db.delete_project(pid)
    return {"message": f"✅ 项目「{project['project_name']}」已删除", "id": pid}


@router.get("/{pid}/managers")
def list_project_managers(pid: int, month: Optional[str] = None,
                          user: dict = Depends(get_current_user)):
    """项目的负责人清单（供「多负责人管理」弹窗 / 详情筛选器使用）。行级隔离：非本大区项目返回 404。

    返回：{project_id, delivery_person, managers: [{manager, monthly_plan, plan_rows, has_imported}]}
    排产按月隔离（v7.4）：带 month 时 plan_rows / has_imported 表示「该负责人本月是否已导入排产」。
    """
    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_access(project, user)
    mth = month.strip() if month and month.strip() else None
    return {
        "project_id": pid,
        "delivery_person": project.get("delivery_person") or "",
        "project_monthly_plan": int(project.get("monthly_plan") or 0),
        "month": mth,
        "managers": db.list_project_managers(pid, mth),
    }


class ManagerPlanRequest(BaseModel):
    """设置某负责人对本项目的本月计划数。"""
    monthly_plan: int


@router.put("/{pid}/managers/{manager}/monthly-plan")
def set_manager_monthly_plan(pid: int, manager: str, payload: ManagerPlanRequest,
                             month: Optional[str] = None,
                             user: dict = Depends(require_admin)):
    """写入/更新「某负责人 对 某项目」申报的本月计划数（方案P：独立申报，不校验求和）。（仅 admin）

    month（2026-12-03）：申报归属月 'YYYY-MM'。传入 → 写按月记录（跨月互不覆盖）；
    不传 → 写「历史未按月」记录（plan_month=NULL，读取时作兜底），保持旧行为。
    """
    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_access(project, user)
    mgr = (manager or "").strip()
    if not mgr:
        raise HTTPException(status_code=400, detail="负责人姓名不能为空")
    val = int(payload.monthly_plan or 0)
    if val < 0:
        raise HTTPException(status_code=400, detail="本月计划数不能为负")
    mth = (month or "").strip()[:7] or None
    db.upsert_manager_monthly_plan(pid, mgr, val, plan_month=mth)
    return {"message": f"✅ 已设置负责人「{mgr}」本月计划数为 {val}",
            "manager": mgr, "monthly_plan": val, "plan_month": mth}


@router.get("/{pid}/node-plans")
def get_node_plans_overview(pid: int, manager: Optional[str] = None,
                            month: Optional[str] = None,
                            user: dict = Depends(get_current_user)):
    """节点计划总览（指标 / 工序卡片 / 时间轴 / 可见工序）。行级隔离：非本大区项目返回 404。

    多负责人（v6.0）：
      - manager 为空   → 汇总视图：全部负责人数据，月计划用 projects.monthly_plan 判定；
      - manager='张三' → 单人视图：仅该负责人名下行，月计划用其申报值判定。

    排产按月隔离（v7.4）：
      - month='YYYY-MM' → 只返回「该月导入的排产行」∪「未标注月行（独立工序 / 手动完成 /
        v7.4 前的历史行）」，其他月份的行被隔离，避免跨月共用同一 (工序, 计划日) 时数量翻倍；
      - month 为空 → 不限定月份（跨月汇总，行为与 v7.4 之前一致）。
      响应额外返回月份口径元信息，供前端区分「本月已导入」「历史结转」：
        month / month_imported / last_plan_month / plan_months / legacy_rows / carry_over
    """
    project = db.get_project_by_id(pid)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_access(project, user)

    mgr = manager.strip() if manager and manager.strip() else None
    mth = month.strip() if month and month.strip() else None
    plans = db.get_node_plans(pid, mgr, mth)
    # actuals 按 node_plan_id 索引：plans 已按负责人过滤，多余 actual 项不会被引用，无需再过滤
    actuals = db.get_node_actuals(pid)

    if mgr:
        # 单人视图：用该负责人自己申报的本月计划数
        monthly_plan = int(db.get_manager_monthly_plan_map(pid, month=mth).get(mgr, 0))
    else:
        # 汇总视图：用项目整体本月计划数
        monthly_plan = int(project.get("monthly_plan") or 0)

    result = build_overview(pid, plans, actuals, monthly_plan=monthly_plan,
                            contract_count=project.get("contract_count"),
                            durations=db.get_project_process_durations(pid, mgr, mth))
    result["manager"] = mgr                          # 当前口径（null=汇总）
    result["managers"] = db.list_project_managers(pid, mth)  # 供前端渲染筛选器

    # ---- v7.4 月份口径元信息（供前端提示「本月未导入 / 历史结转」）----
    meta = db.get_schedule_month_summary(pid, mgr)
    month_imported = bool(mth and meta["months"].get(mth))
    result["month"] = mth
    result["month_imported"] = month_imported
    result["last_plan_month"] = meta["last_plan_month"]
    result["plan_months"] = sorted(meta["months"].keys(), reverse=True)
    result["legacy_rows"] = meta["legacy_rows"]
    # carry_over：选了月份、本月尚未导入，但页面上还有「未标注月」的历史排产行（= 上月结转）
    result["carry_over"] = bool(mth) and (not month_imported) and meta["legacy_rows"] > 0
    return result


@router.get("/{pid}/nodes/{process_name}")
def get_process_nodes(pid: int, process_name: str, manager: Optional[str] = None,
                      month: Optional[str] = None,
                      user: dict = Depends(get_current_user)):
    """某工序节点列表（四分组 + 富化行）。行级隔离：非本大区项目返回 404。

    多负责人（v6.0）：带 manager 时只看该负责人名下的该工序节点（单独查看 / 单独提报）。
    排产按月隔离（v7.4）：带 month 时只取该月导入的行 ∪ 未标注月行。
    """
    project = db.get_project_by_id(pid)
    require_project_access(project, user)
    mgr = manager.strip() if manager and manager.strip() else None
    mth = month.strip() if month and month.strip() else None
    plans = db.get_node_plans(pid, mgr, mth)
    actuals = db.get_node_actuals(pid)
    return build_process_detail(process_name, plans, actuals,
                                contract_count=project.get("contract_count"),
                                durations=db.get_project_process_durations(pid, mgr, mth),
                                project_id=pid,
                                # 「第 N 套」套明细（2026-10）与计划行同口径：同负责人、同归属月
                                manager=mgr, month=mth)


@router.get("/{pid}/alerts")
def get_alerts(pid: int, month: Optional[str] = None,
               user: dict = Depends(get_current_user)):
    """节点预警列表（异常 / 逾期未完成 / 部分完成 / 进行中 重点节点）。行级隔离：非本大区项目返回 404。

    排产按月隔离（v7.4）：带 month 时只看该月导入的行 ∪ 未标注月行。
    「异常」排在最前（第 4 态，优先级 异常 > 逾期 > 预警 > 进行中）。
    """
    project = db.get_project_by_id(pid)
    require_project_access(project, user)
    mth = month.strip() if month and month.strip() else None
    today = business_today()          # 本入口取一次，逐层透传
    plans = db.get_node_plans(pid, None, mth)
    actuals = db.get_node_actuals(pid)
    from ..services.node_service import enrich_rows, load_node_segments, load_exception_context
    _dur = db.get_project_process_durations(pid, None, mth)
    _exc_anchors, _exc_by_node = load_exception_context(pid, _dur, plans, today=today)
    rows = enrich_rows(plans, actuals, today, durations=_dur,
                       seg_map=load_node_segments(pid),
                       exceptions=_exc_anchors, node_exceptions=_exc_by_node)
    from ..core.config import INDEPENDENT_PROCESS_NAMES
    # 独立工序（累计完成/累计发运）不参与预警：无日期语义，仅作为参考指标
    # count_as_overdue=False（待下料 / 法兰到货）也不进预警，避免出现不该有的延期项
    # 🔴 2026-11：focus 必须显式纳入 "exception"——异常行 level=0 且 count_as_overdue=False，
    #    若不纳入，异常工序会从「当前预警」列表**整体消失**（第 4 态没有可见入口）。
    focus = [
        r for r in rows
        if r["status"] in ("exception", "overdue", "warning", "in_progress")
        and r["process_name"] not in INDEPENDENT_PROCESS_NAMES
        and (r.get("count_as_overdue", True) or r["status"] == "exception")
    ]
    focus.sort(key=lambda r: {"exception": 0, "overdue": 1, "warning": 2, "in_progress": 3}[r["status"]])

    # 携带节点异常提报（按 node_id 分组，供预警「管理」按钮展示）
    # 🔴 2026-11-06：必须按 month 过滤（方案 A），否则本月节点会挂出历史各月异常，
    #    出现「has_exception=true 但列表是别的月份」的口径不一致。
    exceptions = db.get_node_exceptions_by_project(pid, mth)
    exc_map = {}
    for e in exceptions:
        exc_map.setdefault(e["node_id"], []).append(e)

    items = []
    for r in focus:
        item = {**r}
        item["exceptions"] = exc_map.get(r["id"], [])
        item["has_exception"] = len(item["exceptions"]) > 0
        items.append(item)

    return {"items": items, "total": len(items)}


@router.get("/{pid}/milestone-backward")
def milestone_backward(pid: int, deadline: str = None, month: str = None,
                       user: dict = Depends(get_current_user)):
    """里程碑倒排：给定交付截止日，返回倒排计划与偏差分析。行级隔离：非本大区项目返回 404。

    2026-11-06：新增 ``month`` —— 「当前工序状态」只用该月排产行计算（与详情页同口径）；
    不传 month 时保持历史行为（全部月份汇总）。
    """
    if not deadline:
        raise HTTPException(status_code=400, detail="缺少 deadline 参数")
    try:
        dl = date.fromisoformat(deadline)
    except ValueError:
        raise HTTPException(status_code=400, detail="deadline 格式应为 YYYY-MM-DD")
    project = db.get_project_by_id(pid)
    require_project_access(project, user)
    from ..services import milestone as milestone_svc
    mth = str(month).strip()[:7] if month and str(month).strip() else None
    return milestone_svc.build_milestone_backward(pid, dl, month=mth)


class MilestoneBackwardRequest(BaseModel):
    """里程碑倒排请求体：交付截止日 + 可选的自定义工序工期。"""
    delivery_deadline: str
    custom_durations: Optional[dict[str, int]] = None
    month: Optional[str] = None      # 2026-11-06：排产归属月（不传=全部月份汇总，历史兼容）


@router.post("/{pid}/milestone-backward")
def milestone_backward_with_durations(pid: int, req: MilestoneBackwardRequest,
                                      user: dict = Depends(get_current_user)):
    """里程碑倒排（支持按工序自定义工期）：delivery_deadline + custom_durations。行级隔离。"""
    try:
        dl = date.fromisoformat(req.delivery_deadline)
    except ValueError:
        raise HTTPException(status_code=400, detail="delivery_deadline 格式应为 YYYY-MM-DD")
    project = db.get_project_by_id(pid)
    require_project_access(project, user)
    if req.custom_durations:
        for name, days in req.custom_durations.items():
            if not isinstance(days, int) or days < 1 or days > 365:
                raise HTTPException(status_code=400, detail=f"工序 {name} 工期必须是 1~365 的整数")
    from ..services import milestone as milestone_svc
    mth = str(req.month).strip()[:7] if req.month and str(req.month).strip() else None
    return milestone_svc.build_milestone_backward(pid, dl, req.custom_durations, month=mth)
