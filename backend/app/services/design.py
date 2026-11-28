"""方案设计领域服务：搭建合规校验、用电负荷与展位关联、审核方案后联动物料领用。"""
from __future__ import annotations

from typing import Any

from app.services import exhibition
from app.services.base import BaseModuleService
from app.store import store


class DesignService(BaseModuleService):
    MODULE = "design"
    ENTITY = "设计方案"
    OPERATION_TERM = "审核方案"
    LIST_FIELDS = ["设计风格", "结构材料", "搭建高度", "用电负荷", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["设计风格", "结构材料", "搭建高度", "用电负荷"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"审核方案": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []
    RELATED_MODULES = ["booth", "electrical", "material"]

    def validate_entry(self, values: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        try:
            height = float(str(values.get("搭建高度", "0")).replace("米", "").replace("m", "").strip())
            if height <= 0:
                errors.append("搭建高度必须大于0")
        except (ValueError, AttributeError):
            errors.append("搭建高度格式不正确")
        try:
            load = float(str(values.get("用电负荷", "0")).replace("kW", "").replace("W", "").strip())
            if load <= 0:
                errors.append("用电负荷必须大于0")
        except (ValueError, AttributeError):
            errors.append("用电负荷格式不正确")
        return errors

    def validate_action(self, entry_id: int, action: str) -> tuple[bool, str]:
        if action == "审核方案":
            design = store.find(self.MODULE, entry_id)
            if design is None:
                return False, "设计方案不存在"
            # 审核通过将为名下展位签出限本展位的面积预留，先校验场馆余量
            booth_no = str(design.get("备注说明", ""))
            booth = store.find_booth(booth_no) if booth_no else None
            if booth is not None and booth.get("status") != "已确认" \
                    and store.active_reservation_for_design(entry_id) is None:
                venue_name = str(booth.get("所属区域", ""))
                capacity = exhibition.venue_application_capacity(venue_name)
                if not capacity["ok"]:
                    return False, capacity["reason"]
                area = exhibition.parse_area(booth.get("面积尺寸", "0"))
                remaining = capacity["quota"]["remaining"]
                if area > remaining:
                    return False, (f"场馆 {venue_name} 余量不足：剩余 {remaining}㎡，"
                                   f"本展位预留需要 {area}㎡")
        return True, ""

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is None:
            return None, message

        if entry.get("status") == "已确认" and action == "审核方案":
            # 审核通过：为名下展位签出限本展位的面积预留（幂等）
            result = exhibition.sign_area_reservation(entry)
            if not result["ok"]:
                return None, result["reason"]
            reservation = result.get("reservation")
            if reservation is not None:
                if result.get("idempotent"):
                    message = f"{message}，面积预留 {reservation['预留编号']}（已签出，不重复签发）"
                else:
                    message = f"{message}，面积预留 {reservation['预留编号']}"
        elif entry.get("status") != "已确认":
            # 审核被撤回（或方案离开已确认状态）：退出已签出的预留，面积回池
            released = exhibition.release_reservations_for_design(
                entry_id, f"方案{action}后审核失效")
            if released:
                message = f"{message}，预留 {released[0]['预留编号']} 已退出"
        return entry, message

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows, total = super().list_entries(
            filters=filters, keyword=keyword, status=status, page=page, size=size)
        enriched: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            reservations = store.reservations_for_design(int(item.get("id", 0)))
            item["预留状态"] = reservations[-1]["status"] if reservations else "未签出"
            item.setdefault("使用结果", "")
            enriched.append(item)
        return enriched, total

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        confirmed = [r for r in rows if r.get("status") == "已确认"]
        total_load = sum(
            float(str(r.get("用电负荷", "0")).replace("kW", "").replace("W", "").strip())
            for r in confirmed
            if str(r.get("用电负荷", "0")).replace("kW", "").replace("W", "").strip()
        )
        base["total_design_load_kw"] = total_load
        return base
