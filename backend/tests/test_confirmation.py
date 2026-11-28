"""展位确认链路测试：草稿方案误确认修复、面积预留、受理号与确认回执。

覆盖：
1. 关联草稿/待确认方案不能确认展位（修复只查方案存在的根因）
2. 其他展位的审核结论不能代签
3. 审核方案签出限本展位的面积预留，撤回签结后预留退出
4. 提交确认出具受理号（幂等），确认展位出具确认回执（不重复签发）
5. 使用结果交还方案设计
6. 审核撤回后进场资格失效，确认被拒
7. 受理号查询：预留去向、当时所用方案、当前进场资格、面积可否补办
8. 场馆余量争用：原预留退出后新申请可办，未退出则余量不足被拒
"""
import sys
import unittest

import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services import exhibition, service_for
from app.store import store


def make_venue(name: str, area: str) -> dict:
    svc = service_for("venue")
    for row in store.rows("venue"):
        if row.get("场馆名称") == name:
            return row
    venue, errs = svc.create_entry({
        "场馆名称": name, "可用面积": area, "层高限制": "8米", "地面承重": "3吨/㎡",
        "登记编号": f"VENU-T{len(store.rows('venue')):03d}", "负责人": "测试",
        "生效版本": "v1.0", "备注说明": "确认链路测试场馆",
    })
    assert venue is not None, errs
    return venue


def make_booth(booth_no: str, area: str, venue_name: str) -> dict:
    svc = service_for("booth")
    booth, errs = svc.create_entry({
        "展位编号": booth_no, "面积尺寸": area, "开口方向": "东", "所属区域": venue_name,
        "登记编号": f"BOOT-T{len(store.rows('booth')):03d}", "负责人": "测试",
        "生效版本": "v1.0", "备注说明": "确认链路测试展位",
    })
    assert booth is not None, errs
    return booth


def make_design(booth_no: str, style: str = "测试风") -> dict:
    svc = service_for("design")
    design, errs = svc.create_entry({
        "设计风格": style, "结构材料": "木结构", "搭建高度": "3", "用电负荷": "10",
        "登记编号": f"DESI-T{len(store.rows('design')):03d}", "负责人": "测试",
        "生效版本": "v1.0", "备注说明": booth_no,
    })
    assert design is not None, errs
    return design


class TestDraftDesignCannotConfirmBooth(unittest.TestCase):
    """修复根因：确认请求只查方案存在，草稿被错误放行。"""

    @classmethod
    def setUpClass(cls):
        cls.venue = make_venue("T馆草稿确认厅", "2000")

    def test_draft_design_cannot_confirm(self):
        """只有关联草稿方案时，确认展位必须被拒绝。"""
        booth = make_booth("BOOT-T01", "100", "T馆草稿确认厅")
        make_design("BOOT-T01")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth["id"], "提交确认")
        entry, msg = booth_svc.run_action(booth["id"], "确认展位")
        self.assertIsNone(entry, f"草稿方案不能签发展位确认: {msg}")
        self.assertIn("审核", msg)
        self.assertEqual(store.find("booth", booth["id"])["status"], "待确认")

    def test_pending_design_cannot_confirm(self):
        """待确认方案同样不能作为审核凭据。"""
        booth = make_booth("BOOT-T02", "100", "T馆草稿确认厅")
        design = make_design("BOOT-T02")
        design_svc = service_for("design")
        design_svc.run_action(design["id"], "提交确认")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth["id"], "提交确认")
        entry, msg = booth_svc.run_action(booth["id"], "确认展位")
        self.assertIsNone(entry, f"待确认方案不能签发展位确认: {msg}")

    def test_other_booth_review_cannot_substitute(self):
        """其他展位的已审核方案不能代签本展位确认。"""
        booth_a = make_booth("BOOT-T03", "100", "T馆草稿确认厅")
        design_a = make_design("BOOT-T03")
        design_svc = service_for("design")
        design_svc.run_action(design_a["id"], "审核方案")
        # BOOT-T04 没有任何自己的方案，只有 BOOT-T03 的已审核方案存在
        booth_b = make_booth("BOOT-T04", "100", "T馆草稿确认厅")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth_b["id"], "提交确认")
        entry, msg = booth_svc.run_action(booth_b["id"], "确认展位")
        self.assertIsNone(entry, f"其他展位的审核结论不能代签: {msg}")

    def test_confirmed_design_allows_confirm(self):
        """本展位已审核方案可以确认展位。"""
        booth = make_booth("BOOT-T05", "100", "T馆草稿确认厅")
        design = make_design("BOOT-T05")
        design_svc = service_for("design")
        design_svc.run_action(design["id"], "审核方案")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth["id"], "提交确认")
        entry, msg = booth_svc.run_action(booth["id"], "确认展位")
        self.assertIsNotNone(entry, f"已审核方案应允许确认: {msg}")
        self.assertEqual(entry["status"], "已确认")


class TestReservationLifecycle(unittest.TestCase):
    """面积预留：审核签出、撤回退出、确认核销。"""

    @classmethod
    def setUpClass(cls):
        cls.venue = make_venue("T馆预留厅", "2000")

    def test_review_signs_reservation_for_own_booth(self):
        """审核方案后为名下展位签出限本展位的面积预留。"""
        booth = make_booth("BOOT-T10", "120", "T馆预留厅")
        design = make_design("BOOT-T10")
        design_svc = service_for("design")
        entry, msg = design_svc.run_action(design["id"], "审核方案")
        self.assertIsNotNone(entry, msg)
        rsv = store.active_reservation_for_booth("BOOT-T10")
        self.assertIsNotNone(rsv, "审核通过应签出面积预留")
        self.assertEqual(rsv["booth_no"], "BOOT-T10")
        self.assertEqual(rsv["design_id"], design["id"])
        self.assertEqual(rsv["area"], 120.0)
        self.assertEqual(rsv["venue_name"], "T馆预留厅")
        self.assertEqual(rsv["status"], "生效中")

    def test_review_is_idempotent_for_reservation(self):
        """重复审核不重复签出预留。"""
        booth = make_booth("BOOT-T11", "100", "T馆预留厅")
        design = make_design("BOOT-T11")
        design_svc = service_for("design")
        design_svc.run_action(design["id"], "审核方案")
        design_svc.run_action(design["id"], "审核方案")
        active = [r for r in store.reservations
                  if r["design_id"] == design["id"] and r["status"] == "生效中"]
        self.assertEqual(len(active), 1, "同一方案只应有一笔生效中预留")

    def test_withdraw_releases_reservation(self):
        """审核员撤回签结后，原预留退出，面积回池。"""
        booth = make_booth("BOOT-T12", "150", "T馆预留厅")
        design = make_design("BOOT-T12")
        design_svc = service_for("design")
        design_svc.run_action(design["id"], "审核方案")
        rsv = store.active_reservation_for_booth("BOOT-T12")
        self.assertIsNotNone(rsv)
        entry, msg = design_svc.run_action(design["id"], "撤回记录")
        self.assertIsNotNone(entry, msg)
        self.assertEqual(rsv["status"], "已退出")
        self.assertIsNone(store.active_reservation_for_booth("BOOT-T12"))
        # 面积回池：余量恢复
        capacity = exhibition.venue_application_capacity("T馆预留厅")
        self.assertNotIn("BOOT-T12", str([r for r in store.reservations
                                          if r["status"] == "生效中"]))

    def test_confirm_consumes_reservation(self):
        """确认展位后预留被核销，面积改由已确认展位计入。"""
        booth = make_booth("BOOT-T13", "100", "T馆预留厅")
        design = make_design("BOOT-T13")
        design_svc = service_for("design")
        design_svc.run_action(design["id"], "审核方案")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth["id"], "提交确认")
        entry, msg = booth_svc.run_action(booth["id"], "确认展位")
        self.assertIsNotNone(entry, msg)
        rsv = store.latest_reservation_for_booth("BOOT-T13")
        self.assertEqual(rsv["status"], "已核销")


class TestAcceptanceAndReceipt(unittest.TestCase):
    """受理号与确认回执：出具、查询、幂等。"""

    @classmethod
    def setUpClass(cls):
        cls.venue = make_venue("T馆回执厅", "2000")

    def _prepare_reviewed(self, booth_no: str, area: str = "100"):
        booth = make_booth(booth_no, area, "T馆回执厅")
        design = make_design(booth_no)
        design_svc = service_for("design")
        design_svc.run_action(design["id"], "审核方案")
        return booth, design

    def test_submit_issues_acceptance_no(self):
        """提交确认后出具受理号，重复提交不重复受理。"""
        booth, _ = self._prepare_reviewed("BOOT-T20")
        booth_svc = service_for("booth")
        _, msg1 = booth_svc.run_action(booth["id"], "提交确认")
        self.assertIn("受理号", msg1)
        acc1 = store.pending_acceptance_for_booth("BOOT-T20")
        self.assertIsNotNone(acc1)
        _, msg2 = booth_svc.run_action(booth["id"], "提交确认")
        acc2 = store.pending_acceptance_for_booth("BOOT-T20")
        self.assertEqual(acc1["受理号"], acc2["受理号"], "重复提交应复用同一受理号")
        self.assertIn("请勿重复提交", msg2)

    def test_confirm_issues_receipt_with_design_snapshot(self):
        """确认展位出具回执，记录当时所用方案，使用结果交还方案设计。"""
        booth, design = self._prepare_reviewed("BOOT-T21")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth["id"], "提交确认")
        entry, msg = booth_svc.run_action(booth["id"], "确认展位")
        self.assertIsNotNone(entry, msg)
        self.assertIn("确认回执", msg)
        receipt = store.receipt_for_booth("BOOT-T21")
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["design_id"], design["id"])
        self.assertEqual(receipt["design_snapshot"]["设计风格"], "测试风")
        self.assertTrue(receipt["受理号"].startswith("ACC-"))
        # 使用结果交还方案设计
        design_row = store.find("design", design["id"])
        self.assertIn("BOOT-T21", str(design_row.get("使用结果", "")))
        self.assertIn(receipt["回执编号"], str(design_row.get("使用结果", "")))

    def test_receipt_not_duplicated_on_reconfirm(self):
        """重复确认不重复签发回执。"""
        booth, _ = self._prepare_reviewed("BOOT-T22")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth["id"], "提交确认")
        booth_svc.run_action(booth["id"], "确认展位")
        count_before = len([r for r in store.receipts if r["booth_no"] == "BOOT-T22"])
        entry, msg = booth_svc.run_action(booth["id"], "确认展位")
        self.assertIsNotNone(entry, msg)
        count_after = len([r for r in store.receipts if r["booth_no"] == "BOOT-T22"])
        self.assertEqual(count_before, 1)
        self.assertEqual(count_after, 1, "原回执不应重复签发")
        self.assertIn("不重复出具", msg)

    def test_acceptance_query_shows_design_and_qualification(self):
        """受理号查询：当时所用方案与当前进场资格。"""
        booth, design = self._prepare_reviewed("BOOT-T23")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth["id"], "提交确认")
        booth_svc.run_action(booth["id"], "确认展位")
        acc = store.latest_acceptance_for_booth("BOOT-T23")
        result = exhibition.confirmation_status_by_acceptance(acc["受理号"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["design_used"]["id"], design["id"])
        self.assertEqual(result["entry_qualification"]["status"], "有效")
        self.assertIsNotNone(result["receipt"])
        self.assertFalse(result["receipt_duplicated"])

    def test_unknown_acceptance_no(self):
        """不存在的受理号查询失败。"""
        result = exhibition.confirmation_status_by_acceptance("ACC-9999")
        self.assertFalse(result["ok"])


class TestWithdrawConflictScenario(unittest.TestCase):
    """冲突场景：提交确认后审核员撤回签结，预留是否仍能用。

    已审核方案签了限本展位的面积预留 → 策展人据此提交确认（受理号）→
    审核员撤回签结 → 确认被拒（进场需有效审核）→ 预留退出、面积回池 →
    新申请人争用同馆余量可办 → 原申请人补办审核时余量已被争用。
    """

    @classmethod
    def setUpClass(cls):
        cls.venue = make_venue("T馆冲突厅", "500")

    def test_withdraw_conflict_full_flow(self):
        booth_svc = service_for("booth")
        design_svc = service_for("design")

        # 1. 已审核方案为策展人签出限本展位的面积预留（300㎡/500㎡）
        booth = make_booth("BOOT-T30", "300", "T馆冲突厅")
        design = make_design("BOOT-T30")
        design_svc.run_action(design["id"], "审核方案")
        rsv = store.active_reservation_for_booth("BOOT-T30")
        self.assertIsNotNone(rsv, "审核通过应签出限本展位的面积预留")

        # 2. 策展人据此提交确认，拿到受理号，尚没收到确认结果
        _, submit_msg = booth_svc.run_action(booth["id"], "提交确认")
        self.assertIn("受理号", submit_msg)
        acc = store.pending_acceptance_for_booth("BOOT-T30")
        self.assertIsNotNone(acc)
        self.assertEqual(acc["design_id"], design["id"], "受理应记录策展人所据的方案")

        # 3. 审核员这时撤回签结：同一展位的两笔操作冲突，预留退出
        design_svc.run_action(design["id"], "撤回记录")
        self.assertEqual(rsv["status"], "已退出", "撤回签结后原预留应退出")

        # 4. 审核已撤掉后，现场进场还要有有效审核：确认被拒
        entry, msg = booth_svc.run_action(booth["id"], "确认展位")
        self.assertIsNone(entry, "审核撤回后确认展位必须被拒绝")
        self.assertIn("撤回", msg)
        self.assertIsNone(store.receipt_for_booth("BOOT-T30"), "不应签发回执")

        # 5. 受理号查询：预留已退出、面积可补办审核和进场、进场资格未确认
        status = exhibition.confirmation_status_by_acceptance(acc["受理号"])
        self.assertTrue(status["ok"])
        self.assertEqual(status["reservation_status"], "已退出")
        self.assertTrue(status["area_reusable_for_reapply"],
                        "预留退出后这块面积应可用于补办审核和进场")
        self.assertEqual(status["entry_qualification"]["status"], "未确认")
        self.assertEqual(status["design_used"]["status"], "已撤回")
        self.assertIsNone(status["receipt"])

        # 6. 新申请人提交同一场馆另一笔争用余量的申请（400㎡）
        #    原预留已退出 → 余量 500㎡ 够用 → 办理结果：通过
        booth_new = make_booth("BOOT-T31", "400", "T馆冲突厅")
        design_new = make_design("BOOT-T31")
        entry_new, msg_new = design_svc.run_action(design_new["id"], "审核方案")
        self.assertIsNotNone(entry_new, f"原预留已退出，新申请应能签出预留: {msg_new}")
        rsv_new = store.active_reservation_for_booth("BOOT-T31")
        self.assertIsNotNone(rsv_new)

        # 7. 原策展人补办审核：余量已被新申请争用（500-400=100 < 300）→ 被拒
        design_svc.run_action(design["id"], "提交确认")
        entry_re, msg_re = design_svc.run_action(design["id"], "审核方案")
        self.assertIsNone(entry_re, "余量被争用后补办审核应因余量不足被拒")
        self.assertIn("余量不足", msg_re)

        # 8. 新申请确认展位：签发回执且不重复
        booth_svc.run_action(booth_new["id"], "提交确认")
        entry_c, msg_c = booth_svc.run_action(booth_new["id"], "确认展位")
        self.assertIsNotNone(entry_c, msg_c)
        booth_svc.run_action(booth_new["id"], "确认展位")
        receipts_new = [r for r in store.receipts if r["booth_no"] == "BOOT-T31"]
        self.assertEqual(len(receipts_new), 1, "回执不应重复签发")

        # 9. 原预留保持已退出，不会因后续操作复活
        self.assertEqual(rsv["status"], "已退出")

    def test_capacity_blocked_when_reservation_held(self):
        """对照组：原预留未退出时，同馆新申请因余量不足被拒。"""
        design_svc = service_for("design")
        make_venue("T馆占留厅", "500")
        booth_a = make_booth("BOOT-T32", "300", "T馆占留厅")
        design_a = make_design("BOOT-T32")
        design_svc.run_action(design_a["id"], "审核方案")
        self.assertIsNotNone(store.active_reservation_for_booth("BOOT-T32"))

        # 同馆新申请 400㎡：余量 500-300=200 < 400 → 办理结果：余量不足被拒
        booth_b = make_booth("BOOT-T33", "400", "T馆占留厅")
        design_b = make_design("BOOT-T33")
        entry, msg = design_svc.run_action(design_b["id"], "审核方案")
        self.assertIsNone(entry, "预留未退出时新申请应因余量不足被拒")
        self.assertIn("余量不足", msg)
        self.assertEqual(store.find("design", design_b["id"])["status"], "草稿")


class TestBoothListEnrichment(unittest.TestCase):
    """展位列表与方案设计工作台的展示字段。"""

    @classmethod
    def setUpClass(cls):
        cls.venue = make_venue("T馆展示厅", "2000")

    def test_booth_list_shows_acceptance_and_qualification(self):
        """展位列表行带受理号与进场资格。"""
        booth = make_booth("BOOT-T40", "100", "T馆展示厅")
        design = make_design("BOOT-T40")
        design_svc = service_for("design")
        design_svc.run_action(design["id"], "审核方案")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth["id"], "提交确认")
        booth_svc.run_action(booth["id"], "确认展位")
        rows, _ = booth_svc.list_entries(filters={"展位编号": "BOOT-T40"})
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(str(row.get("受理号", "")).startswith("ACC-"))
        self.assertEqual(row.get("进场资格"), "有效")

    def test_design_list_shows_reservation_and_usage(self):
        """方案设计工作台行带预留状态与使用结果；草稿不显示进场资格。"""
        booth = make_booth("BOOT-T41", "100", "T馆展示厅")
        design = make_design("BOOT-T41")
        design_svc = service_for("design")
        # 草稿：预留未签出、无使用结果
        rows, _ = design_svc.list_entries(filters={"备注说明": "BOOT-T41"})
        draft_row = [r for r in rows if r["id"] == design["id"]][0]
        self.assertEqual(draft_row.get("预留状态"), "未签出")
        self.assertEqual(draft_row.get("使用结果"), "")
        # 审核并确认展位后：预留核销、使用结果回写
        design_svc.run_action(design["id"], "审核方案")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth["id"], "提交确认")
        booth_svc.run_action(booth["id"], "确认展位")
        rows, _ = design_svc.list_entries(filters={"备注说明": "BOOT-T41"})
        used_row = [r for r in rows if r["id"] == design["id"]][0]
        self.assertEqual(used_row.get("预留状态"), "已核销")
        self.assertIn("BOOT-T41", str(used_row.get("使用结果", "")))

    def test_qualification_invalid_after_withdraw(self):
        """确认后审核被撤回：进场资格失效，回执仍可查当时所用方案。"""
        booth = make_booth("BOOT-T42", "100", "T馆展示厅")
        design = make_design("BOOT-T42")
        design_svc = service_for("design")
        design_svc.run_action(design["id"], "审核方案")
        booth_svc = service_for("booth")
        booth_svc.run_action(booth["id"], "提交确认")
        booth_svc.run_action(booth["id"], "确认展位")
        receipt = store.receipt_for_booth("BOOT-T42")
        self.assertIsNotNone(receipt)
        # 审核员撤回签结
        design_svc.run_action(design["id"], "撤回记录")
        qualification = exhibition.entry_qualification("BOOT-T42")
        self.assertEqual(qualification["status"], "无效")
        self.assertIn("有效审核", qualification["reason"])
        # 已办的回执仍能查当时所用方案
        acc = store.latest_acceptance_for_booth("BOOT-T42")
        status = exhibition.confirmation_status_by_acceptance(acc["受理号"])
        self.assertEqual(status["receipt"]["回执编号"], receipt["回执编号"])
        self.assertEqual(status["design_used"]["id"], design["id"])
        self.assertEqual(status["entry_qualification"]["status"], "无效")


if __name__ == "__main__":
    unittest.main(verbosity=2)
