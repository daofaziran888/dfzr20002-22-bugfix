"""展位编排领域服务：分配校验、面积核算、展位状态联动各模块。"""
from __future__ import annotations

from typing import Any

from app.services import exhibition
from app.services.base import BaseModuleService
from app.store import store


class BoothService(BaseModuleService):
    MODULE = "booth"
    ENTITY = "展位"
    OPERATION_TERM = "确认展位"
    LIST_FIELDS = ["展位编号", "面积尺寸", "开口方向", "所属区域", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["展位编号", "面积尺寸", "开口方向", "所属区域"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认展位": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []
    RELATED_MODULES = ["electrical", "design", "safety", "checklist", "handover"]

    def validate_entry(self, values: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        booth_no = str(values.get("展位编号", "")).strip()
        if not booth_no:
            errors.append("展位编号不能为空")
        else:
            existing = store.find_booth(booth_no)
            if existing:
                errors.append(f"展位编号 {booth_no} 已存在")
        return errors

    def validate_action(self, entry_id: int, action: str) -> tuple[bool, str]:
        if action == "确认展位":
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return False, "展位不存在"
            booth_no = str(entry.get("展位编号", ""))
            # 确认请求必须消费本展位名下的方案审核凭据：
            # 关联草稿/待确认方案不能放行，其他展位的审核结论不能代签
            credential = exhibition.booth_review_credential(booth_no)
            if not credential["ok"]:
                return False, credential["reason"]
            # 无生效中预留且展位尚未确认时，确认前校验场馆余量
            if entry.get("status") != "已确认" \
                    and store.active_reservation_for_booth(booth_no) is None:
                venue_name = str(entry.get("所属区域", ""))
                capacity = exhibition.venue_application_capacity(venue_name)
                if not capacity["ok"]:
                    return False, capacity["reason"]
                area = exhibition.parse_area(entry.get("面积尺寸", "0"))
                remaining = capacity["quota"]["remaining"]
                if area > remaining:
                    return False, f"场馆 {venue_name} 余量不足：剩余 {remaining}㎡，展位需要 {area}㎡"
        return True, ""

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is None:
            return None, message

        if action == "提交确认":
            # 受理确认申请并出具受理号，供展位列表按号查询办理进度
            result = exhibition.accept_booth_confirmation(entry)
            acceptance = result.get("acceptance")
            if acceptance is None:
                message = f"{message}，展位已确认并签发过回执，无需重复受理"
            elif result.get("idempotent"):
                message = f"{message}，受理号 {acceptance['受理号']}（已受理，请勿重复提交）"
            else:
                message = f"{message}，受理号 {acceptance['受理号']}"
        elif action == "确认展位":
            # 按展位和方案审核凭据出具展位确认回执，使用结果交还方案设计
            result = exhibition.issue_confirmation_receipt(entry)
            if not result["ok"]:
                return None, result["reason"]
            receipt = result["receipt"]
            if result.get("idempotent"):
                message = f"{message}，确认回执 {receipt['回执编号']}（回执已签发，不重复出具）"
            else:
                message = f"{message}，确认回执 {receipt['回执编号']}"
        elif action == "撤回记录":
            voided = exhibition.void_pending_acceptance(entry, "展位记录被撤回")
            if voided is not None:
                message = f"{message}，受理 {voided['受理号']} 已作废"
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
            info = exhibition.booth_confirmation_status(str(item.get("展位编号", "")))
            item["受理号"] = info.get("acceptance_no", "")
            item["进场资格"] = info.get("entry_qualification", {}).get("status", "")
            enriched.append(item)
        return enriched, total

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        confirmed = [r for r in rows if r.get("status") == "已确认"]
        base["confirmed_booths"] = [r.get("展位编号") for r in confirmed]
        # 计算总面积
        total_area = 0.0
        for booth in confirmed:
            try:
                area = float(str(booth.get("面积尺寸", "0")).replace("平米", "").replace("㎡", "").strip())
                total_area += area
            except (ValueError, AttributeError):
                pass
        base["total_confirmed_area"] = total_area
        return base
