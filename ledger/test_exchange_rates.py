import json
from decimal import Decimal
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

from .domain import MissingExchangeRate, ReviewRequired, assemble
from .management.commands.runworker import process
from .models import Audit, Batch, MonthlyExchangeRate
from .sheets import APPROVAL, BILL, Sheets, build_rows
from .tests import RULES, source

MONTH = "2026-12"
READY_BL = "202612030050"
FAILED_BL = "202612030048"
URL = "/bl-cost/api/exchange-rates/"


def sheets_with_rates(rates=()):
    rule = [["0"] * 3 for _ in range(20)]
    for row, key in ((0, "hourly"), (9, "free_boxes"), (10, "box_cny"), (14, "vat")):
        rule[row][2] = RULES[key]
    rule[15:20] = RULES["free_hours"]
    costs = [["0"] for _ in range(18)]
    for row, key in ((0, "hourly_cny"), (2, "opp_cny"), (4, "box_cny"), (7, "cbm_cny"),
                     (10, "sticker_cny"), (11, "sewing_cny"), (15, "barcode_krw")):
        costs[row][0] = RULES["costs"][key]
    client = object.__new__(Sheets)
    client.values = Mock(return_value=(rule, costs, rates))
    return client


class ExchangeRateTests(TestCase):
    def awaiting(self, bl=READY_BL):
        original = source()
        original["bl"] = bl
        original["children"][0].update(ware_err="", box_field="12")
        for product in original["products"]:
            product["work"] = "작업시간 : 5"
        return Batch.objects.create(
            bl=bl, state="review", collected_at=timezone.now(), orders=assemble(original), source=original,
            error="2026-12의 적용 환율이 없습니다. 월별 환율 탭에 등록해 주세요.", revision=3,
        )

    def post(self, bls, rate="205.5", month=MONTH):
        return self.client.post(URL, json.dumps({"month": month, "rate": rate, "bls": bls}), content_type="application/json")

    def test_legacy_missing_exchange_is_actionable_in_single_and_group_results(self):
        batch = self.awaiting()
        Batch.objects.create(bl=FAILED_BL, state="error", error="다른 BL과 1688 오더넘버가 중복됩니다.")
        detail = self.client.get(f"/bl-cost/api/batches/{batch.id}/").json()
        group = self.client.get(f"/bl-cost/api/bulk-lookups/?bl={READY_BL}&bl={FAILED_BL}").json()
        self.assertEqual(detail["exchange_month"], MONTH)
        self.assertEqual([item["exchange_month"] for item in group["batches"]], [MONTH, None])

    def test_new_bl_uses_registered_month_for_exchange_and_billing_rows(self):
        bl = "168812219101"
        batch = Batch.objects.create(bl=bl, state="fetching")
        original = dict(source(), bl=bl, registered_date="2026-12-08")
        original["children"][0].update(ware_err="", box_field="12")
        client = sheets_with_rates()
        with (patch("ledger.management.commands.runworker.Jungpan") as jp,
              patch("ledger.management.commands.runworker.Sheets", return_value=client)):
            jp.return_value.__enter__.return_value.collect.return_value = original
            process(batch)
        batch.refresh_from_db()
        self.assertEqual(batch.error, str(MissingExchangeRate(MONTH)))
        detail = self.client.get(f"/bl-cost/api/batches/{batch.id}/").json()
        self.assertEqual(detail["exchange_month"], MONTH)
        with patch("ledger.views.Sheets") as sheets:
            for wrong_month in ("2026-11", "1688-12"):
                self.assertEqual(self.post([bl], month=wrong_month).status_code, 400)
            sheets.assert_not_called()
        with patch("ledger.views.Sheets", return_value=client):
            response = self.post([bl])
        self.assertEqual(response.status_code, 200, response.content)
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.rules["month"]), ("approved", MONTH))
        self.assertEqual(build_rows(batch)[BILL][0][:2], [MONTH, bl])

    def test_one_rate_resumes_selected_originals_and_leaves_failed_and_settled_bls_alone(self):
        waiting = [self.awaiting(), self.awaiting("202612040001")]
        not_selected = self.awaiting("202612040002")
        failed = Batch.objects.create(bl=FAILED_BL, state="error", error="중복 청구를 보류했습니다.", revision=4)
        settled = Batch.objects.create(bl="202612030051", state="saved", rules=RULES, revision=7, sheet_result={"verified": True})
        selection = [batch.bl for batch in waiting] + [failed.bl, settled.bl]
        client = sheets_with_rates()
        with patch("ledger.views.Sheets", return_value=client):
            result = self.post(selection)
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual((result.json()["month"], result.json()["rate"], result.json()["source"]), (MONTH, "205.5", "manual"))
            self.assertEqual(self.post(selection).status_code, 200)
        client.values.assert_called_once()
        self.assertEqual(MonthlyExchangeRate.objects.get(pk=MONTH).rate, Decimal("205.5"))
        self.assertEqual(Audit.objects.filter(action="환율 적용·정산 재개").count(), 2)
        for batch in waiting:
            original = batch.source
            batch.refresh_from_db()
            self.assertEqual((batch.state, batch.revision, batch.error), ("approved", 4, ""))
            self.assertEqual(batch.source, original)
            saved_rows = build_rows(batch)
            self.assertEqual(saved_rows[BILL][0][17], Decimal("205.5"))
            self.assertEqual(saved_rows[APPROVAL][0][3], Decimal("205.5"))
        for batch, state, revision in ((failed, "error", 4), (settled, "saved", 7), (not_selected, "review", 3)):
            batch.refresh_from_db()
            self.assertEqual((batch.state, batch.revision), (state, revision))
        self.assertEqual(client.rules(MONTH)["version"], waiting[0].rules["version"])

    def test_invalid_inputs_and_other_month_bls_are_rejected_before_sheet_reads(self):
        batch = self.awaiting()
        with patch("ledger.views.Sheets") as sheets:
            for invalid in (0, "0", "-1", "NaN", "1e2", "1.1234567", "1000000.1", "1,234"):
                with self.subTest(rate=invalid):
                    self.assertEqual(self.post([batch.bl], rate=invalid).status_code, 400)
            self.assertEqual(self.post([batch.bl, "202611240025"]).status_code, 400)
            self.assertEqual(self.post([FAILED_BL]).status_code, 409)
            sheets.assert_not_called()
        self.assertFalse(MonthlyExchangeRate.objects.exists())
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.revision), ("review", 3))

    def test_sheet_rate_remains_authoritative_without_overwriting_monthly_fallback(self):
        batch = self.awaiting()
        MonthlyExchangeRate.objects.create(month=MONTH, rate=Decimal("204"))
        client = sheets_with_rates([[MONTH, "206.25"]])
        with patch("ledger.views.Sheets", return_value=client):
            response = self.post([batch.bl])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["source"], response.json()["rate"]), ("sheet", "206.25"))
        self.assertEqual(MonthlyExchangeRate.objects.get(pk=MONTH).rate, Decimal("204"))
        batch.refresh_from_db()
        self.assertEqual(batch.rules["exchange"], "206.25")

    def test_different_manual_rate_cannot_replace_existing_monthly_rate(self):
        batch = self.awaiting()
        MonthlyExchangeRate.objects.create(month=MONTH, rate=Decimal("204"))
        with patch("ledger.views.Sheets", return_value=sheets_with_rates()):
            conflict = self.post([batch.bl])
            self.assertEqual(conflict.status_code, 400)
            self.assertIn("이미 204원", conflict.json()["error"])
            batch.refresh_from_db()
            self.assertEqual((batch.state, batch.revision), ("review", 3))
            self.assertEqual(self.post([batch.bl], rate="204").status_code, 200)
        self.assertEqual(MonthlyExchangeRate.objects.count(), 1)

    def test_late_sheet_rate_holds_the_unwritten_snapshot_for_review(self):
        batch = self.awaiting()
        sheet = sheets_with_rates()
        with self.assertRaises(MissingExchangeRate):
            sheet.rules(MONTH)
        with patch("ledger.views.Sheets", return_value=sheet):
            self.assertEqual(self.post([batch.bl]).status_code, 200)
        batch.refresh_from_db()
        batch.state = "saving"
        batch.save()
        current_sheet = sheets_with_rates([[MONTH, "210"]])
        current_sheet.metadata = Mock(return_value={})
        current_sheet.marker = Mock(return_value=None)
        current_sheet.prepare = Mock()
        current_sheet.save = Mock()
        with patch("ledger.management.commands.runworker.Sheets", return_value=current_sheet):
            with self.assertRaises(ReviewRequired):
                process(batch)
        current_sheet.prepare.assert_not_called()
        current_sheet.save.assert_not_called()
