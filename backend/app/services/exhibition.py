"""会展布展协作引擎：跨模块面积/功率配额校验、DAG拓扑推进、变更传播回退、
交场门禁、冲突检测和执行历史重建。

所有领域规则集中在这里，每个模块 service 通过本引擎完成跨模块校验和联动。
"""
from __future__ import annotations

import copy
import time
from collections import deque
from typing import Any

from app.store import store


def parse_area(value: Any) -> float:
    """解析面积数值，兼容 '600' / '600平米' / '600㎡' 等写法。"""
    try:
        return float(str(value).replace("平米", "").replace("㎡", "").strip())
    except (ValueError, AttributeError):
        return 0.0


# ---------- 面积配额 ----------

def check_venue_capacity(vendor_id: int) -> dict[str, Any]:
    """校验场馆内所有展位面积之和是否超过场馆可用面积。"""
    venue = store.find("venue", vendor_id)
    if venue is None:
        return {"ok": False, "reason": f"场馆 {vendor_id} 不存在", "quota": {}}

    try:
        venue_area = float(str(venue.get("可用面积", "0")).replace("平米", "").replace("㎡", "").strip())
    except (ValueError, AttributeError):
        return {"ok": False, "reason": "场馆可用面积字段无法解析", "quota": {}}

    all_booths = store.rows("booth")
    booth_areas: list[dict[str, Any]] = []
    total_booth_area = 0.0
    for booth in all_booths:
        booth_venue = str(booth.get("所属区域", ""))
        if booth_venue == str(venue.get("场馆名称", "")):
            try:
                area_text = str(booth.get("面积尺寸", "0")).replace("平米", "").replace("㎡", "").strip()
                area = float(area_text)
            except (ValueError, AttributeError):
                area = 0.0
            total_booth_area += area
            booth_areas.append({
                "booth_no": booth.get("展位编号", ""),
                "area": area,
                "status": booth.get("status", ""),
            })

    ok = total_booth_area <= venue_area
    return {
        "ok": ok,
        "reason": "" if ok else f"展位总面积 {total_booth_area}㎡ 超过场馆可用面积 {venue_area}㎡",
        "quota": {
            "venue_area": venue_area,
            "total_booth_area": total_booth_area,
            "remaining": venue_area - total_booth_area,
            "booths": booth_areas,
        },
    }


# ---------- 功率配额 ----------

def check_electrical_quota(booth_no: str) -> dict[str, Any]:
    """校验展位用电回路额定功率之和是否超过展位分配的设计负荷。"""
    booth = store.find_booth(booth_no)
    if booth is None:
        return {"ok": False, "reason": f"展位 {booth_no} 不存在", "quota": {}}

    designs = store.rows("design")
    design_load = 0.0
    for design in designs:
        d_booth = str(design.get("备注说明", ""))
        if d_booth == booth_no:
            try:
                design_load = float(str(design.get("用电负荷", "0")).replace("kW", "").strip())
            except (ValueError, AttributeError):
                design_load = 0.0
            break

    circuits = store.booth_electrical(booth_no)
    total_power = 0.0
    circuit_details: list[dict[str, Any]] = []
    for circuit in circuits:
        try:
            power = float(str(circuit.get("额定功率", "0")).replace("kW", "").replace("W", "").strip())
        except (ValueError, AttributeError):
            power = 0.0
        total_power += power
        circuit_details.append({
            "circuit_id": circuit.get("回路编号", ""),
            "power": power,
            "status": circuit.get("status", ""),
        })

    ok = True
    reason = ""
    if design_load > 0 and total_power > design_load:
        ok = False
        reason = f"用电回路总功率 {total_power}kW 超过展位 {booth_no} 的设计负荷 {design_load}kW"

    return {
        "ok": ok,
        "reason": reason,
        "quota": {
            "booth_no": booth_no,
            "design_load": design_load,
            "total_circuit_power": total_power,
            "over_draw": total_power - design_load if total_power > design_load else 0,
            "circuits": circuit_details,
        },
    }


# ---------- DAG 拓扑推进 ----------

def detect_cycle(nodes: list[dict[str, Any]]) -> list[str] | None:
    """检测前置节点依赖图中是否存在环，有环返回环上节点名称列表。"""
    name_to_id: dict[str, int] = {}
    for node in nodes:
        name = str(node.get("节点名称", ""))
        if name:
            name_to_id[name] = int(node.get("id", 0))

    graph: dict[str, list[str]] = {}
    for node in nodes:
        name = str(node.get("节点名称", ""))
        if not name:
            continue
        pred_text = str(node.get("前置节点", "")).strip()
        preds = [p.strip() for p in pred_text.split(",") if p.strip()]
        graph[name] = preds

    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {name: WHITE for name in graph}
    parent: dict[str, str | None] = {name: None for name in graph}

    def dfs(u: str) -> bool:
        color[u] = GRAY
        for v in graph.get(u, []):
            if v not in color:
                color[v] = WHITE
                parent[v] = u
                if dfs(v):
                    return True
            elif color.get(v) == GRAY:
                return True
        color[u] = BLACK
        return False

    for node_name in graph:
        if color.get(node_name) == WHITE:
            if dfs(node_name):
                # Find cycle by traversing back
                return [node_name]
    return None


def build_dag_order(nodes: list[dict[str, Any]]) -> list[str]:
    """返回拓扑排序后的节点名称列表。"""
    name_to_node: dict[str, dict[str, Any]] = {}
    for node in nodes:
        name = str(node.get("节点名称", ""))
        if name:
            name_to_node[name] = node

    pred_counts: dict[str, int] = {}
    successors: dict[str, list[str]] = {}
    for node in nodes:
        name = str(node.get("节点名称", ""))
        if not name:
            continue
        pred_text = str(node.get("前置节点", "")).strip()
        preds = [p.strip() for p in pred_text.split(",") if p.strip()]
        pred_counts[name] = len(preds)
        for pred in preds:
            successors.setdefault(pred, []).append(name)

    queue: deque[str] = deque()
    for name in name_to_node:
        if pred_counts.get(name, 0) == 0:
            queue.append(name)

    result: list[str] = []
    while queue:
        current = queue.popleft()
        result.append(current)
        for succ in successors.get(current, []):
            pred_counts[succ] -= 1
            if pred_counts[succ] == 0:
                queue.append(succ)

    return result


def validate_dag_advance(node_id: int) -> dict[str, Any]:
    """检查进度节点是否可以推进（所有前置节点必须已完成）。"""
    node = store.find("construction", node_id)
    if node is None:
        return {"ok": False, "reason": f"进度节点 {node_id} 不存在"}

    all_nodes = store.rows("construction")
    dag_order = build_dag_order(all_nodes)

    node_name = str(node.get("节点名称", ""))
    pred_text = str(node.get("前置节点", "")).strip()
    preds = [p.strip() for p in pred_text.split(",") if p.strip()]

    # 检测环
    cycle = detect_cycle(all_nodes)
    if cycle:
        return {"ok": False, "reason": f"前置依赖存在环：{cycle}", "cycle": cycle}

    # 检查每个前置节点是否已确认
    unfinished_preds: list[str] = []
    for pred_name in preds:
        pred_node = None
        for n in all_nodes:
            if str(n.get("节点名称", "")) == pred_name:
                pred_node = n
                break
        if pred_node and pred_node.get("status") != "已确认":
            unfinished_preds.append(pred_name)

    if unfinished_preds:
        return {
            "ok": False,
            "reason": f"前置节点未完成：{'、'.join(unfinished_preds)}，不能跳过前置节点",
            "unfinished_predecessors": unfinished_preds,
        }

    return {
        "ok": True,
        "reason": "前置条件已满足",
        "node": node_name,
        "predecessors": preds,
        "dag_order": dag_order,
    }


def topological_advance(node_id: int) -> dict[str, Any]:
    """推进进度节点（含 DAG 前置校验）。"""
    validation = validate_dag_advance(node_id)
    if not validation["ok"]:
        return validation

    node = store.find("construction", node_id)
    before_state = copy.deepcopy(node)
    node["status"] = "已确认"
    node["pending"] = False
    node["完成日期"] = validation.get("timestamp", "")

    store.event_log.record(
        module="construction",
        entry_id=node_id,
        action="拓扑推进",
        before=before_state,
        after=copy.deepcopy(node),
        extra={"node_name": node.get("节点名称", ""), "dag_order": validation.get("dag_order", [])},
    )
    return {"ok": True, "reason": f"节点 {node.get('节点名称', '')} 已推进", "node": node, "validation": validation}


# ---------- 安全巡检门禁 ----------

def check_safety_gate(booth_no: str) -> dict[str, Any]:
    """检查展位安全巡检是否全部通过（所有巡检记录状态为已确认）。"""
    inspections = store.booth_safety(booth_no)
    failed: list[dict[str, Any]] = []
    for insp in inspections:
        if insp.get("status") != "已确认":
            failed.append({
                "id": insp.get("id"),
                "point": insp.get("检查点位", ""),
                "level": insp.get("隐患等级", ""),
                "status": insp.get("status", ""),
            })

    return {
        "ok": len(failed) == 0,
        "reason": "" if len(failed) == 0 else f"展位 {booth_no} 有 {len(failed)} 条巡检未通过",
        "total_inspections": len(inspections),
        "failed_inspections": failed,
    }


# ---------- 验收签收门禁 ----------

def validate_checklist_signoff(checklist_id: int) -> dict[str, Any]:
    """验收签收前检查：安全巡检未通过时对应验收项不可签收。"""
    item = store.find("checklist", checklist_id)
    if item is None:
        return {"ok": False, "reason": f"验收项 {checklist_id} 不存在"}

    booth_no = str(item.get("负责班组", ""))
    safety_result = check_safety_gate(booth_no)
    if not safety_result["ok"]:
        return {
            "ok": False,
            "reason": f"展位 {booth_no} 安全巡检未通过，验收项「{item.get('验收条目', '')}」不可签收",
            "safety_check": safety_result,
        }

    return {"ok": True, "reason": "巡检已通过，可以签收", "item": item, "safety_check": safety_result}


# ---------- 交场门禁 ----------

def validate_handover(handover_id: int) -> dict[str, Any]:
    """交场确认必须消费验收清单的完整结论，未签收的验收项导致交场被拒。"""
    handover = store.find("handover", handover_id)
    if handover is None:
        return {"ok": False, "reason": f"交场单 {handover_id} 不存在"}

    booth_no = str(handover.get("遗留事项", ""))
    checklist_items = store.booth_checklist(booth_no)
    unsigned: list[dict[str, Any]] = []
    for item in checklist_items:
        if item.get("status") != "已确认":
            unsigned.append({
                "id": item.get("id"),
                "item": item.get("验收条目", ""),
                "status": item.get("status", ""),
            })

    if unsigned:
        return {
            "ok": False,
            "reason": f"展位 {booth_no} 有 {len(unsigned)} 条验收项未签收，交场被拒绝",
            "unsigned_items": unsigned,
            "checklist_total": len(checklist_items),
        }

    return {
        "ok": True,
        "reason": "验收清单全部签收，可以交场",
        "handover": handover,
        "checklist_total": len(checklist_items),
    }


def do_handover(handover_id: int) -> dict[str, Any]:
    """执行交场确认（含验收门禁校验）。"""
    validation = validate_handover(handover_id)
    if not validation["ok"]:
        return validation

    handover = store.find("handover", handover_id)
    before_state = copy.deepcopy(handover)
    handover["status"] = "已确认"
    handover["pending"] = False

    booth_no = str(handover.get("遗留事项", ""))
    store.event_log.record(
        module="handover",
        entry_id=handover_id,
        action="完成交场",
        before=before_state,
        after=copy.deepcopy(handover),
        extra={"booth_no": booth_no, "checklist_validated": True,
                "checklist_total": validation.get("checklist_total", 0)},
    )
    return {"ok": True, "reason": "交场完成", "handover": handover, "validation": validation}


# ---------- 变更传播与回退 ----------

def propagate_change_order(change_id: int) -> dict[str, Any]:
    """签发变更指令后，受影响展位的进度节点回到'待确认'并需要重新验收。"""
    change = store.find("change_order", change_id)
    if change is None:
        return {"ok": False, "reason": f"变更单 {change_id} 不存在"}

    booth_no_list = str(change.get("影响展位", "")).split(",")
    booth_no_list = [b.strip() for b in booth_no_list if b.strip()]
    affected_nodes: list[dict[str, Any]] = []
    affected_checklists: list[dict[str, Any]] = []

    for booth_no in booth_no_list:
        # 回退进度节点
        construction_nodes = store.rows("construction")
        for node in construction_nodes:
            node_booth = str(node.get("备注说明", ""))
            if booth_no in node_booth and node.get("status") == "已确认":
                node["status"] = "待确认"
                node["pending"] = True
                node["abnormal"] = True
                affected_nodes.append({"id": node.get("id"), "name": node.get("节点名称", "")})

        # 标记验收项需重新验收
        checklist_items = store.rows("checklist")
        for item in checklist_items:
            if str(item.get("负责班组", "")) == booth_no and item.get("status") == "已确认":
                item["status"] = "待确认"
                item["pending"] = True
                item["abnormal"] = True
                affected_checklists.append({"id": item.get("id"), "item": item.get("验收条目", "")})

    before_state = copy.deepcopy(change)
    change["status"] = "已确认"
    change["pending"] = False

    store.event_log.record(
        module="change_order",
        entry_id=change_id,
        action="签发变更-传播回退",
        before=before_state,
        after=copy.deepcopy(change),
        extra={
            "affected_booths": booth_no_list,
            "reverted_nodes": len(affected_nodes),
            "reverted_checklists": len(affected_checklists),
        },
    )
    store.rebuild_indices()

    return {
        "ok": True,
        "reason": f"变更已签发，{len(affected_nodes)} 个进度节点和 {len(affected_checklists)} 条验收项已回退",
        "affected_booths": booth_no_list,
        "affected_nodes": affected_nodes,
        "affected_checklists": affected_checklists,
    }


# ---------- 展品运输排期冲突检测 ----------

def detect_schedule_conflicts() -> list[dict[str, Any]]:
    """检测展品运输预计到达晚于布展起始时的排期冲突。"""
    transports = store.rows("transport")
    schedules = store.rows("schedule")
    conflicts: list[dict[str, Any]] = []

    for transport in transports:
        if transport.get("status") != "已确认":
            continue
        arrival = str(transport.get("预计到达", ""))
        for schedule in schedules:
            if schedule.get("status") != "已确认":
                continue
            setup_start = str(schedule.get("布展起始", ""))
            if arrival and setup_start and arrival > setup_start:
                conflicts.append({
                    "transport_id": transport.get("id"),
                    "exhibit": transport.get("展品名称", ""),
                    "arrival": arrival,
                    "schedule_id": schedule.get("id"),
                    "event": schedule.get("活动名称", ""),
                    "setup_start": setup_start,
                    "conflict": f"展品 {transport.get('展品名称', '')} 预计到达 {arrival} 晚于布展起始 {setup_start}",
                })

    return conflicts


# ---------- 执行历史重建 ----------

def booth_execution_history(booth_no: str) -> dict[str, Any]:
    """从事件日志中重建展位的完整执行历史。"""
    booth = store.find_booth(booth_no)
    events = store.event_log.for_booth(booth_no)

    # 也可能包含 booth 自身的事件
    for event in store.event_log.for_module("booth"):
        after = event.get("after") or {}
        if after.get("展位编号") == booth_no:
            if event not in events:
                events.append(event)

    events.sort(key=lambda e: e["timestamp"])

    # 汇总当前状态
    design = None
    for d in store.rows("design"):
        if str(d.get("备注说明", "")) == booth_no:
            design = d
            break

    return {
        "booth_no": booth_no,
        "booth": booth,
        "design": design,
        "events": events,
        "event_count": len(events),
        "current_safety": check_safety_gate(booth_no),
        "current_electrical": check_electrical_quota(booth_no),
        "schedule_conflicts": [c for c in detect_schedule_conflicts()
                                if booth_no in str(c)],
    }


# ---------- 幂等请求识别 ----------

def ensure_idempotent(module: str, entry_id: int, action: str) -> dict[str, Any]:
    """检查请求是否已经处理过（基于事件日志），返回已处理结果或 None。"""
    for event in reversed(store.event_log.for_module(module, entry_id)):
        if event["action"] == action:
            after = event.get("after")
            if after:
                return {"idempotent": True, "cached_result": after, "event_id": event["id"]}
    return {"idempotent": False}


# ---------- 展位确认链路：审核凭据、面积预留、受理与确认回执 ----------

def booth_review_credential(booth_no: str) -> dict[str, Any]:
    """展位的方案审核凭据：必须是本展位名下已审核（已确认）的设计方案。

    关联草稿/待确认方案不能签发确认；其他展位的审核结论不能代签
    （设计方案按备注说明精确匹配展位编号）。
    """
    linked = [d for d in store.rows("design") if str(d.get("备注说明", "")) == booth_no]
    confirmed = [d for d in linked if d.get("status") == "已确认"]
    if confirmed:
        return {"ok": True, "design": confirmed[-1], "reason": "", "linked": linked}
    if any(d.get("status") in ("草稿", "待确认") for d in linked):
        return {
            "ok": False,
            "design": None,
            "reason": f"展位 {booth_no} 的关联方案尚未通过审核，草稿/待确认方案不能签发展位确认",
            "linked": linked,
        }
    if any(d.get("status") == "已撤回" for d in linked):
        return {
            "ok": False,
            "design": None,
            "reason": f"展位 {booth_no} 的方案审核已被撤回，需补办审核后才能确认",
            "linked": linked,
        }
    return {
        "ok": False,
        "design": None,
        "reason": f"展位 {booth_no} 需要先完成方案设计并通过审核",
        "linked": linked,
    }


def venue_application_capacity(venue_name: str) -> dict[str, Any]:
    """场馆申请余量 = 可用面积 - 已确认展位面积 - 生效中预留面积。

    生效中预留只统计尚未确认展位名下的预留；已确认展位的面积由展位本身计入，
    避免预留与展位重复占量。
    """
    venue = None
    for v in store.rows("venue"):
        if str(v.get("场馆名称", "")) == venue_name:
            venue = v
            break
    if venue is None:
        return {"ok": False, "reason": f"场馆 {venue_name} 不存在", "quota": {}}

    venue_area = parse_area(venue.get("可用面积", "0"))
    if venue_area <= 0:
        return {"ok": False, "reason": "场馆可用面积字段无法解析", "quota": {}}

    confirmed_booth_area = 0.0
    for booth in store.rows("booth"):
        if str(booth.get("所属区域", "")) == venue_name and booth.get("status") == "已确认":
            confirmed_booth_area += parse_area(booth.get("面积尺寸", "0"))

    reserved_area = 0.0
    for rsv in store.reservations:
        if rsv.get("venue_name") != venue_name or rsv.get("status") != "生效中":
            continue
        booth = store.find_booth(str(rsv.get("booth_no", "")))
        if booth is not None and booth.get("status") == "已确认":
            continue
        reserved_area += float(rsv.get("area", 0.0))

    remaining = venue_area - confirmed_booth_area - reserved_area
    return {
        "ok": True,
        "reason": "",
        "quota": {
            "venue_name": venue_name,
            "venue_area": venue_area,
            "confirmed_booth_area": confirmed_booth_area,
            "reserved_area": reserved_area,
            "remaining": remaining,
        },
    }


def sign_area_reservation(design: dict[str, Any]) -> dict[str, Any]:
    """审核方案通过后，为方案名下展位签出限本展位的面积预留（幂等）。

    同一方案重复审核不重复签出；展位尚未确认时预留占用场馆余量，余量不足拒绝签出。
    """
    design_id = int(design.get("id", 0))
    existing = store.active_reservation_for_design(design_id)
    if existing:
        return {"ok": True, "reservation": existing, "idempotent": True}

    booth_no = str(design.get("备注说明", ""))
    booth = store.find_booth(booth_no) if booth_no else None
    if booth is None:
        # 方案未关联有效展位：不属于任何展位的预留场景，审核本身不受影响
        return {"ok": True, "reservation": None, "skipped": True}

    area = parse_area(booth.get("面积尺寸", "0"))
    venue_name = str(booth.get("所属区域", ""))
    if booth.get("status") != "已确认":
        capacity = venue_application_capacity(venue_name)
        if not capacity["ok"]:
            return {"ok": False, "reason": capacity["reason"]}
        remaining = capacity["quota"]["remaining"]
        if area > remaining:
            return {
                "ok": False,
                "reason": f"场馆 {venue_name} 余量不足：剩余 {remaining}㎡，本展位预留需要 {area}㎡",
            }

    reservation = {
        "预留编号": store.next_reservation_no(),
        "booth_no": booth_no,
        "booth_id": booth.get("id"),
        "design_id": design_id,
        "venue_name": venue_name,
        "area": area,
        "status": "生效中",
        "created_at": time.time(),
        "released_at": None,
        "release_reason": "",
    }
    store.reservations.append(reservation)
    store.event_log.record(
        module="design",
        entry_id=design_id,
        action="签出面积预留",
        after=copy.deepcopy(reservation),
        extra={"booth_no": booth_no, "venue_name": venue_name},
    )
    return {"ok": True, "reservation": reservation, "idempotent": False}


def release_reservations_for_design(design_id: int, reason: str) -> list[dict[str, Any]]:
    """审核被撤回（或方案离开已确认状态）时，退出该方案签出的生效中预留。"""
    released: list[dict[str, Any]] = []
    for rsv in store.reservations_for_design(design_id):
        if rsv.get("status") != "生效中":
            continue
        rsv["status"] = "已退出"
        rsv["released_at"] = time.time()
        rsv["release_reason"] = reason
        released.append(rsv)
        store.event_log.record(
            module="design",
            entry_id=design_id,
            action="退出面积预留",
            after=copy.deepcopy(rsv),
            extra={"booth_no": str(rsv.get("booth_no", "")), "reason": reason},
        )
    return released


def accept_booth_confirmation(booth: dict[str, Any]) -> dict[str, Any]:
    """提交确认后受理，出具受理号（幂等：同一展位待办中只保留一笔受理）。"""
    booth_no = str(booth.get("展位编号", ""))
    existing = store.pending_acceptance_for_booth(booth_no)
    if existing:
        return {"ok": True, "acceptance": existing, "idempotent": True}
    if booth.get("status") == "已确认" and store.receipt_for_booth(booth_no):
        return {"ok": True, "acceptance": None, "skipped": True}

    credential = booth_review_credential(booth_no)
    design = credential.get("design")
    acceptance = {
        "受理号": store.next_acceptance_no(),
        "booth_no": booth_no,
        "booth_id": booth.get("id"),
        "design_id": design.get("id") if design else None,
        "venue_name": str(booth.get("所属区域", "")),
        "area": parse_area(booth.get("面积尺寸", "0")),
        "status": "待办",
        "created_at": time.time(),
    }
    store.acceptances.append(acceptance)
    store.event_log.record(
        module="booth",
        entry_id=int(booth.get("id", 0)),
        action="受理确认申请",
        after=copy.deepcopy(acceptance),
        extra={"booth_no": booth_no, "acceptance_no": acceptance["受理号"]},
    )
    return {"ok": True, "acceptance": acceptance, "idempotent": False}


def void_pending_acceptance(booth: dict[str, Any], reason: str) -> dict[str, Any] | None:
    """展位记录被撤回时，作废其待办受理。"""
    booth_no = str(booth.get("展位编号", ""))
    acceptance = store.pending_acceptance_for_booth(booth_no)
    if acceptance is None:
        return None
    acceptance["status"] = "已作废"
    acceptance["void_reason"] = reason
    store.event_log.record(
        module="booth",
        entry_id=int(booth.get("id", 0)),
        action="作废受理",
        after=copy.deepcopy(acceptance),
        extra={"booth_no": booth_no, "acceptance_no": acceptance["受理号"]},
    )
    return acceptance


def issue_confirmation_receipt(booth: dict[str, Any]) -> dict[str, Any]:
    """按展位和方案审核凭据签发展位确认回执（幂等，不重复签发）。

    回执记录当时所用方案；核销本展位预留；使用结果交还方案设计模块。
    """
    booth_no = str(booth.get("展位编号", ""))
    credential = booth_review_credential(booth_no)
    if not credential["ok"]:
        return {"ok": False, "reason": credential["reason"]}
    design = credential["design"]

    # 幂等：本展位已用同一方案签发过回执，直接返回原回执，不重复签发
    for rcp in store.receipts:
        if rcp.get("booth_no") == booth_no and rcp.get("design_id") == design.get("id"):
            return {"ok": True, "receipt": rcp, "idempotent": True,
                    "reason": "回执已签发，不重复出具"}

    acceptance = store.pending_acceptance_for_booth(booth_no)
    if acceptance is None:
        acceptance = accept_booth_confirmation(booth)["acceptance"]

    receipt = {
        "回执编号": store.next_receipt_no(),
        "受理号": acceptance["受理号"],
        "booth_no": booth_no,
        "booth_id": booth.get("id"),
        "venue_name": str(booth.get("所属区域", "")),
        "area": parse_area(booth.get("面积尺寸", "0")),
        "design_id": design.get("id"),
        "design_snapshot": {
            "设计风格": design.get("设计风格", ""),
            "结构材料": design.get("结构材料", ""),
            "搭建高度": design.get("搭建高度", ""),
            "用电负荷": design.get("用电负荷", ""),
            "登记编号": design.get("登记编号", ""),
        },
        "issued_at": time.time(),
    }
    store.receipts.append(receipt)
    acceptance["status"] = "已办结"
    acceptance["receipt_no"] = receipt["回执编号"]

    # 核销本展位的生效中预留（面积改由已确认展位本身计入）
    reservation = store.active_reservation_for_booth(booth_no)
    if reservation is not None:
        reservation["status"] = "已核销"
        reservation["released_at"] = time.time()
        reservation["release_reason"] = f"展位确认回执 {receipt['回执编号']} 核销"

    # 使用结果交还方案设计：方案工作台可看到方案被哪张回执使用
    before_design = copy.deepcopy(design)
    design["使用结果"] = f"已用于展位 {booth_no} 确认（回执 {receipt['回执编号']}）"
    store.event_log.record(
        module="design",
        entry_id=int(design.get("id", 0)),
        action="确认使用登记",
        before=before_design,
        after=copy.deepcopy(design),
        extra={"booth_no": booth_no, "receipt_no": receipt["回执编号"]},
    )
    store.event_log.record(
        module="booth",
        entry_id=int(booth.get("id", 0)),
        action="签发确认回执",
        after=copy.deepcopy(receipt),
        extra={"booth_no": booth_no, "receipt_no": receipt["回执编号"],
               "acceptance_no": acceptance["受理号"]},
    )
    return {"ok": True, "receipt": receipt, "acceptance": acceptance, "idempotent": False}


def entry_qualification(booth_no: str) -> dict[str, Any]:
    """当前进场资格：展位已确认且当时所用方案的审核仍然有效。

    审核被撤回后，现场进场仍需有效审核，资格随即失效。
    """
    booth = store.find_booth(booth_no)
    if booth is None:
        return {"status": "无", "valid": False, "reason": f"展位 {booth_no} 不存在"}
    if booth.get("status") != "已确认":
        return {"status": "未确认", "valid": False,
                "reason": f"展位 {booth_no} 当前为{booth.get('status', '')}，未确认无进场资格"}
    credential = booth_review_credential(booth_no)
    if credential["ok"]:
        return {"status": "有效", "valid": True, "reason": ""}
    return {"status": "无效", "valid": False,
            "reason": f"{credential['reason']}；现场进场需有效审核"}


def confirmation_status_by_acceptance(acceptance_no: str) -> dict[str, Any]:
    """受理号查询：受理状态、预留去向、回执与当前进场资格、面积可否补办审核和进场。"""
    acceptance = store.find_acceptance(acceptance_no)
    if acceptance is None:
        return {"ok": False, "reason": f"受理号 {acceptance_no} 不存在"}

    booth_no = str(acceptance.get("booth_no", ""))
    booth = store.find_booth(booth_no)
    receipt = store.receipt_for_acceptance(acceptance_no)
    reservation = store.latest_reservation_for_booth(booth_no)

    design_used = None
    design_id = (receipt or acceptance).get("design_id")
    if design_id is not None:
        design = store.find("design", int(design_id))
        if design is not None:
            design_used = {
                "id": design.get("id"),
                "设计风格": design.get("设计风格", ""),
                "登记编号": design.get("登记编号", ""),
                "status": design.get("status", ""),
            }

    # 面积已退出占用且展位尚未确认时，这块面积可用于补办审核和进场
    area_reusable = (
        booth is not None
        and booth.get("status") != "已确认"
        and (reservation is None or reservation.get("status") == "已退出")
    )
    receipt_count = len(store.receipts_for_acceptance(acceptance_no))

    return {
        "ok": True,
        "acceptance": acceptance,
        "booth_no": booth_no,
        "booth_status": booth.get("status") if booth else None,
        "reservation": reservation,
        "reservation_status": reservation.get("status") if reservation else "无预留",
        "receipt": receipt,
        "receipt_count": receipt_count,
        "receipt_duplicated": receipt_count > 1,
        "design_used": design_used,
        "entry_qualification": entry_qualification(booth_no),
        "area_reusable_for_reapply": area_reusable,
    }


def booth_confirmation_status(booth_no: str) -> dict[str, Any]:
    """展位列表展示用：最新受理号、回执编号、预留状态与当前进场资格。"""
    booth = store.find_booth(booth_no)
    if booth is None:
        return {"ok": False, "reason": f"展位 {booth_no} 不存在"}
    acceptance = store.latest_acceptance_for_booth(booth_no)
    receipt = store.receipt_for_booth(booth_no)
    reservation = store.latest_reservation_for_booth(booth_no)
    return {
        "ok": True,
        "booth_no": booth_no,
        "acceptance_no": acceptance.get("受理号", "") if acceptance else "",
        "acceptance_status": acceptance.get("status", "") if acceptance else "",
        "receipt_no": receipt.get("回执编号", "") if receipt else "",
        "receipt_count": len([r for r in store.receipts if r.get("booth_no") == booth_no]),
        "reservation_status": reservation.get("status", "") if reservation else "",
        "entry_qualification": entry_qualification(booth_no),
    }


# ---------- 配额综合视图 ----------

# ---------- 跨模块关联查询 ----------

def booth_venue_info(booth_no: str) -> dict[str, Any]:
    """查找展位所属的场馆信息（展位→场馆）。"""
    booth = store.find_booth(booth_no)
    if booth is None:
        return {"ok": False, "reason": f"展位 {booth_no} 不存在"}
    venue_name = str(booth.get("所属区域", ""))
    for venue in store.rows("venue"):
        if str(venue.get("场馆名称", "")) == venue_name:
            return {"ok": True, "booth": booth, "venue": venue, "venue_name": venue_name}
    return {"ok": False, "reason": f"展位 {booth_no} 的场馆 {venue_name} 不存在", "booth": booth}


def exhibitor_booth_info(exhibitor_id: int) -> dict[str, Any]:
    """查找参展商关联的展位信息（参展商→展位）。"""
    exhibitor = store.find("exhibitor", exhibitor_id)
    if exhibitor is None:
        return {"ok": False, "reason": f"参展商 {exhibitor_id} 不存在"}
    remark = str(exhibitor.get("备注说明", ""))
    booth = store.find_booth(remark) if remark else None
    return {
        "ok": True,
        "exhibitor": exhibitor,
        "booth": booth,
        "booth_no": remark,
        "linked": booth is not None,
    }


def design_booth_info(design_id: int) -> dict[str, Any]:
    """查找设计方案对应的展位信息（设计→展位）。"""
    design = store.find("design", design_id)
    if design is None:
        return {"ok": False, "reason": f"设计方案 {design_id} 不存在"}
    remark = str(design.get("备注说明", ""))
    booth = store.find_booth(remark) if remark else None
    return {
        "ok": True,
        "design": design,
        "booth": booth,
        "booth_no": remark,
        "linked": booth is not None,
    }


def material_design_info(material_id: int) -> dict[str, Any]:
    """查找物料对应的设计方案信息（物料→设计）。"""
    material = store.find("material", material_id)
    if material is None:
        return {"ok": False, "reason": f"物料 {material_id} 不存在"}
    remark = str(material.get("备注说明", ""))
    designs = store.rows("design")
    matched_design = None
    for design in designs:
        if str(design.get("备注说明", "")) == remark:
            matched_design = design
            break
    booth = store.find_booth(remark) if remark else None
    return {
        "ok": True,
        "material": material,
        "design": matched_design,
        "booth": booth,
        "booth_no": remark,
        "linked": matched_design is not None,
    }


def incident_venue_info(incident_id: int) -> dict[str, Any]:
    """查找突发事件对应的场馆信息（事件→场馆）。"""
    incident = store.find("incident", incident_id)
    if incident is None:
        return {"ok": False, "reason": f"事件记录 {incident_id} 不存在"}
    location = str(incident.get("发生位置", ""))
    matched_venue = None
    for venue in store.rows("venue"):
        if str(venue.get("场馆名称", "")) in location or location in str(venue.get("场馆名称", "")):
            matched_venue = venue
            break
    booth_no = location.split("顶部")[0] if "顶部" in location else location
    booth = store.find_booth(booth_no) if booth_no else None
    if booth and not matched_venue:
        venue_name = str(booth.get("所属区域", ""))
        for venue in store.rows("venue"):
            if str(venue.get("场馆名称", "")) == venue_name:
                matched_venue = venue
                break
    return {
        "ok": True,
        "incident": incident,
        "venue": matched_venue,
        "booth": booth,
        "linked": matched_venue is not None or booth is not None,
    }


def handover_schedule_info(handover_id: int) -> dict[str, Any]:
    """查找交场确认对应的排期信息（交场→排期）。"""
    handover = store.find("handover", handover_id)
    if handover is None:
        return {"ok": False, "reason": f"交场单 {handover_id} 不存在"}
    schedules = store.rows("schedule")
    active_schedule = None
    for schedule in schedules:
        if schedule.get("status") == "已确认":
            active_schedule = schedule
            break
    booth_no = str(handover.get("遗留事项", ""))
    booth = store.find_booth(booth_no) if booth_no else None
    return {
        "ok": True,
        "handover": handover,
        "schedule": active_schedule,
        "booth": booth,
        "linked": active_schedule is not None,
    }


def cross_module_snapshot(booth_no: str) -> dict[str, Any]:
    """跨模块全局快照：查询展位的全链路关联数据。"""
    booth = store.find_booth(booth_no)
    if booth is None:
        return {"ok": False, "reason": f"展位 {booth_no} 不存在"}

    venue_name = str(booth.get("所属区域", ""))
    venue = None
    for v in store.rows("venue"):
        if str(v.get("场馆名称", "")) == venue_name:
            venue = v
            break

    exhibitors = [e for e in store.rows("exhibitor")
                  if str(e.get("备注说明", "")) == booth_no]
    designs = [d for d in store.rows("design")
               if str(d.get("备注说明", "")) == booth_no]
    materials = [m for m in store.rows("material")
                 if str(m.get("备注说明", "")) == booth_no]
    electricals = store.booth_electrical(booth_no)
    safeties = store.booth_safety(booth_no)
    lightings = [l for l in store.rows("lighting")
                 if booth_no in str(l.get("备注说明", ""))]
    audio_visuals = [av for av in store.rows("audio_visual")
                     if booth_no in str(av.get("备注说明", ""))]
    furnitures = [f for f in store.rows("furniture")
                  if booth_no in str(f.get("备注说明", ""))]
    constructions = [c for c in store.rows("construction")
                     if booth_no in str(c.get("备注说明", ""))]
    checklists = store.booth_checklist(booth_no)
    change_orders = [co for co in store.rows("change_order")
                     if booth_no in str(co.get("影响展位", ""))]
    handovers = store.booth_handover(booth_no)
    incidents = [inc for inc in store.rows("incident")
                 if booth_no in str(inc.get("发生位置", ""))]

    return {
        "ok": True,
        "booth_no": booth_no,
        "booth": booth,
        "venue": venue,
        "exhibitors": exhibitors,
        "designs": designs,
        "materials": materials,
        "electricals": electricals,
        "safeties": safeties,
        "lightings": lightings,
        "audio_visuals": audio_visuals,
        "furnitures": furnitures,
        "constructions": constructions,
        "checklists": checklists,
        "change_orders": change_orders,
        "handovers": handovers,
        "incidents": incidents,
        "module_count": sum(1 for v in [
            booth, venue, exhibitors, designs, materials, electricals,
            safeties, lightings, audio_visuals, furnitures, constructions,
            checklists, change_orders, handovers, incidents
        ] if v),
    }


# ---------- 配额综合视图 ----------

def quota_summary() -> dict[str, Any]:
    """全场面积配额与功率配额的综合结论。"""
    venues = store.rows("venue")
    booths = store.rows("booth")
    quota_results: list[dict[str, Any]] = []

    for venue in venues:
        if venue.get("status") != "已确认":
            continue
        v_result = check_venue_capacity(int(venue.get("id", 0)))
        quota_results.append({
            "venue": venue.get("场馆名称", ""),
            "venue_id": venue.get("id"),
            **v_result,
        })

    booth_power_results: list[dict[str, Any]] = []
    for booth in booths:
        if booth.get("status") != "已确认":
            continue
        booth_no = str(booth.get("展位编号", ""))
        if booth_no:
            p_result = check_electrical_quota(booth_no)
            if p_result.get("quota"):
                booth_power_results.append(p_result)

    schedule_conflicts = detect_schedule_conflicts()
    dag_cycle = detect_cycle(store.rows("construction"))

    return {
        "area_quotas": quota_results,
        "power_quotas": booth_power_results,
        "schedule_conflicts": schedule_conflicts,
        "schedule_conflict_count": len(schedule_conflicts),
        "dag_cycle": dag_cycle,
        "dag_ok": dag_cycle is None,
        "overall_ok": all(q.get("ok", True) for q in quota_results)
                       and all(p.get("ok", True) for p in booth_power_results)
                       and len(schedule_conflicts) == 0
                       and dag_cycle is None,
    }