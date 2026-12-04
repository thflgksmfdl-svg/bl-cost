import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from django.test import SimpleTestCase, TestCase

from .domain import DataError, assemble, calculate, fingerprint, review_issues, summarize
from .management.commands.runworker import process
from .models import Audit, Batch
from .sheets import BILL, Sheets, build_rows
from .tests import RULES, source
from .views import edited_order


FIRST = "202612030050"
SECOND = "202612030048"
THIRD = "202612039999"
URL = "/bl-cost/api/bulk-lookups/"


def example(bl, shop_order="3316572771225002998"):
    raw = source()
    raw["bl"] = bl
    raw["children"][0].update(ware_err="", recipient=f"예시 화주 {bl[-2:]}")
    for product in raw["products"]:
        product.update(order=shop_order, work="작업시간 : 5")
    return raw


def split_example(bl):
    raw = example(bl)
    raw["split_shop_orders"] = True
    raw["children"][0]["ware_err"] = "7호박스 28개 사용"
    raw["products"][0].update(item_amount="￥ 1,600.00", work="작업시간 : 5\n바코드 : 12")
    raw["products"][1].update(order="3316572771225002999", item_amount="¥ 358", work="바코드 : 12")
    return raw


class BulkSplitTests(SimpleTestCase):
    def test_amounts_split_and_common_boxes_cbm_and_tracked_work_are_counted_once(self):
        raw = split_example(FIRST)
        primary, sibling = assemble(raw)
        self.assertEqual([primary["amount"], sibling["amount"]], ["1600.00", "358"])
        self.assertTrue(primary["shared_cost_primary"])
        self.assertFalse(sibling["shared_cost_primary"])
        self.assertEqual(primary["shop_orders"], [sibling["shared_cost_order"]])
        self.assertEqual((primary["boxes"], Decimal(primary["cbm"])), (28, Decimal("3.36")))
        self.assertEqual(primary["work"], {"작업시간": "5", "바코드": "12"})
        self.assertEqual(sibling["work"], {})
        self.assertEqual(sibling["memo"], primary["memo"])
        self.assertFalse(review_issues(sibling, RULES))
        self.assertEqual(calculate(sibling, RULES)["cbm_charge"], "0")
        self.assertEqual(calculate(sibling, RULES)["box_charge"], "0")
        self.assertTrue(any(issue["kind"] == "cbm" for issue in review_issues(primary, RULES)))
        for field, value in (("cbm", "5"), ("boxes", 28), ("opp", 30)):
            with self.assertRaisesMessage(DataError, "에만 적용"):
                edited_order(sibling, {field: value}, require_reason=False)
        self.assertEqual(edited_order(sibling, {"extra_amount": "5000", "reason": "개별 요금"})["extra_amount"], "5000")
        self.assertEqual(summarize([primary, sibling], RULES)["work"]["작업시간"], "5")
        del raw["split_shop_orders"]
        self.assertEqual(len(assemble(raw)), 1)

    def test_a_work_record_present_only_on_the_second_order_stays_with_that_order(self):
        raw = split_example(FIRST)
        raw["products"][0]["work"] = ""
        raw["products"][1]["work"] = "작업시간 : 5"
        first, second = assemble(raw)
        self.assertEqual(first["work"], {})
        self.assertEqual(second["work"], {"작업시간": "5"})

    def test_shared_nonzero_work_time_without_order_attribution_is_held(self):
        raw = split_example(FIRST)
        raw["products"][1]["work"] = raw["products"][0]["work"]
        with self.assertRaisesMessage(DataError, "어느 주문에 청구할지 확인"):
            assemble(raw)

    def test_shared_non_time_work_keeps_one_stable_owner(self):
        raw = split_example(FIRST)
        raw["products"].reverse()
        rows = {o["shop_orders"][0]: o for o in assemble(raw)}
        self.assertTrue(rows["3316572771225002999"]["shared_cost_primary"])
        self.assertEqual(rows["3316572771225002998"]["work"]["바코드"], "12")
        self.assertNotIn("바코드", rows["3316572771225002999"]["work"])

    def test_same_exact_order_across_two_child_records_is_held(self):
        raw = split_example(FIRST)
        raw["children"].append({**raw["children"][0], "seq": "other-child"})
        raw["products"].append({**raw["products"][0], "unit": "extra-unit", "child_seq": "other-child"})
        with self.assertRaisesMessage(DataError, "한 BL의 여러 중판 주문"):
            assemble(raw)


class BulkLookupsTests(TestCase):
    def post(self, bls):
        return self.client.post(URL, json.dumps({"bls": bls}), content_type="application/json")

    def get(self, bls):
        return self.client.get(URL + "?" + urlencode({"bl": bls}, doseq=True))

    def test_single_bl_keeps_the_original_route_and_is_reused_by_the_bulk_route(self):
        regular = self.client.post("/bl-cost/api/batches/", json.dumps({"bl": FIRST}), content_type="application/json")
        self.assertEqual(regular.status_code, 201)
        self.assertFalse(regular.json()["bulk_lookup"])
        combined = self.post([FIRST]).json()
        self.assertEqual(combined["batches"][0]["id"], regular.json()["id"])
        self.assertEqual(Audit.objects.count(), 1)

    def test_three_plus_and_duplicate_submissions_create_only_one_batch_per_bl(self):
        with patch("ledger.views.Sheets") as sheets:
            values = [FIRST, SECOND, FIRST, THIRD, "202612030051", f" {SECOND} "]
            first = self.post(values)
            second = self.post(values[::-1])
            sheets.assert_not_called()
        self.assertEqual(first.status_code, 200)
        first_result, second_result = first.json(), second.json()
        self.assertEqual(first_result["duplicate_count"], 2)
        self.assertEqual([batch["bl"] for batch in first_result["batches"]], [FIRST, SECOND, THIRD, "202612030051"])
        self.assertEqual({batch["id"] for batch in first_result["batches"]}, {batch["id"] for batch in second_result["batches"]})
        self.assertTrue(all(batch["bulk_lookup"] and batch["state"] == "queued" for batch in first_result["batches"]))
        self.assertEqual(Batch.objects.count(), 4)
        self.assertEqual(Audit.objects.count(), 4)

    def test_invalid_input_does_not_partially_queue_any_bl(self):
        for invalid in ([FIRST, "202602300001"], [FIRST, int(SECOND)], [FIRST, ""], [FIRST]*31, [], FIRST):
            with self.subTest(value=invalid):
                self.assertEqual(self.post(invalid).status_code, 400)
        self.assertFalse(Batch.objects.exists())

    def test_polling_reuses_existing_states_and_never_queues_missing_bl(self):
        old = Batch.objects.create(bl=FIRST, state="saved", sheet_result={"verified": True}, revision=7)
        failed = Batch.objects.create(bl=SECOND, state="error", error="테스트 조회 오류", revision=2)
        result = self.get([FIRST, SECOND, THIRD]).json()
        self.assertEqual(result["missing"], [THIRD])
        self.assertEqual(result["batches"][0]["id"], str(old.id))
        self.assertTrue(result["batches"][0]["settled"])
        self.assertEqual(result["batches"][1]["error"], failed.error)
        self.assertEqual(Batch.objects.count(), 2)
        self.assertEqual(self.post([FIRST, SECOND, THIRD]).status_code, 200)
        failed.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual((failed.state, failed.revision, old.state, old.revision), ("error", 2, "saved", 7))
        self.assertEqual(Audit.objects.count(), 1)

    def test_unverified_or_stale_receipts_do_not_count_as_settled(self):
        Batch.objects.create(bl=FIRST, state="saved", sheet_result={"verified": False})
        Batch.objects.create(bl=SECOND, state="saved", revision=5, sheet_result={"verified": True, "synced_revision": 4})
        self.assertFalse(any(row["settled"] for row in self.get([FIRST, SECOND]).json()["batches"]))

    def test_existing_overlapping_charge_returns_collision_without_editing_either_bl(self):
        for bl in (FIRST, SECOND):
            raw = example(bl)
            Batch.objects.create(bl=bl, state="saved", source=raw, orders=assemble(raw), rules=RULES, revision=3)
        response = self.post([FIRST, SECOND]).json()
        self.assertIn(FIRST, response["collision"])
        self.assertIn(SECOND, response["collision"])
        self.assertEqual([b["summary"]["invoice_total"] for b in response["batches"]], ["16500", "16500"])
        self.assertEqual(list(Batch.objects.values_list("revision", flat=True)), [3, 3])
        self.assertFalse(Audit.objects.exists())


class BulkWorkerTests(TestCase):
    def collect(self, batch, raw):
        with patch("ledger.management.commands.runworker.Jungpan") as jp, patch("ledger.management.commands.runworker.Sheets") as sheets:
            jp.return_value.__enter__.return_value.collect.return_value = raw
            sheets.return_value.rules.return_value = RULES
            process(batch)
            sheets.return_value.save.assert_not_called()
        batch.refresh_from_db()

    def test_exact_cross_bl_match_is_blocked_while_common_tracking_is_not(self):
        raw = example(FIRST)
        existing = Batch.objects.create(bl=FIRST, state="saved", source=raw, orders=assemble(raw), rules=RULES)
        new = Batch.objects.create(bl=SECOND, state="fetching", bulk_lookup=True)
        with self.assertRaisesMessage(DataError, FIRST):
            self.collect(new, example(SECOND))
        self.collect(new, example(SECOND, "3316572771225002999"))
        self.assertEqual(new.state, "approved")
        existing.refresh_from_db()
        self.assertEqual(existing.state, "saved")
        self.assertEqual(existing.orders, assemble(raw))

    def test_verified_order_ownership_survives_a_bulk_bl_refresh(self):
        raw = example(FIRST)
        old = Batch.objects.create(bl=FIRST, state="fetching", bulk_lookup=True, sheet_result={"verified": True})
        Audit.objects.create(batch=old, action="원본 다시 조회", detail={"previous_orders": assemble(raw)})
        Audit.objects.create(batch=old, action="원본 다시 조회", detail={"previous_orders": []})
        new = Batch.objects.create(bl=SECOND, state="fetching")
        with self.assertRaisesMessage(DataError, FIRST):
            self.collect(new, example(SECOND))

    def test_cost_cannot_be_guessed_when_product_amounts_do_not_match_the_child_order(self):
        batch = Batch.objects.create(bl=FIRST, state="fetching", bulk_lookup=True)
        raw = example(FIRST)
        raw["products"][1]["order"] = "3316572771225002999"
        with self.assertRaisesMessage(DataError, "상품별 구매금액 합계가 주문서 금액과 달라"):
            self.collect(batch, raw)
        batch.refresh_from_db()
        self.assertFalse(batch.orders)

    def test_worker_preserves_raw_source_and_the_split_can_be_rebuilt_for_reports(self):
        from .reports import build_report

        batch = Batch.objects.create(bl=FIRST, state="fetching", bulk_lookup=True)
        raw = split_example(FIRST)
        del raw["split_shop_orders"]
        self.collect(batch, raw)
        self.assertTrue(batch.source["split_shop_orders"])
        self.assertEqual(batch.orders, assemble(batch.source))
        self.assertEqual(len(batch.orders), 2)
        api = self.client.get(f"/api/batches/{batch.id}/").json()
        self.assertEqual(api["decisions"][0]["shared_cost_order"], "3316572771225002998")
        report = build_report({"legacy": {}, "billing": {}}, [batch])
        self.assertEqual(report["rows"][0]["verification"], "원본·DB 일치")
        self.assertEqual(report["rows"][0]["orders"], 1)


class BulkSheetGuardTests(SimpleTestCase):
    def prepare(self, orders, rows, verified=False):
        client = object.__new__(Sheets)
        batch = SimpleNamespace(id="test", bl=FIRST, orders=orders, rules=RULES, bulk_lookup=True, sheet_result={"verified": verified})
        meta = {"sheets": [{"properties": {"title": BILL, "sheetId": 1, "gridProperties": {"rowCount": 100}}}]}

        def values(ranges, **kwargs):
            if ranges[-1].endswith("A3:AD3"):
                return [[row[1:5] for row in rows], [["header"]]]
            return [[rows[int(r.split("!A")[1].split(":")[0])-4]] for r in ranges]

        with patch.object(client, "metadata", return_value=meta), patch.object(client, "values", side_effect=values), patch("ledger.sheets.BILL_HEADER_HASH", fingerprint(["header"])):
            return client.prepare(batch)

    def test_sheet_only_charge_is_not_overwritten_in_the_same_bl_or_duplicated_across_bls(self):
        orders = assemble(example(FIRST))
        row = build_rows(SimpleNamespace(id="old", bl=FIRST, orders=orders, rules=RULES))[BILL][0]
        with self.assertRaisesMessage(DataError, "이미 정산된 내역"):
            self.prepare(orders, [row])
        row[1] = SECOND
        with self.assertRaisesMessage(DataError, SECOND):
            self.prepare(orders, [row])

    def test_verified_rows_with_common_tracking_update_by_exact_order_number(self):
        first = assemble(example(FIRST))[0]
        second = assemble(example(FIRST, "3316572771225002999"))[0]
        second["id"] = "second-child"
        orders = [first, second]
        rows = build_rows(SimpleNamespace(id="old", bl=FIRST, orders=orders, rules=RULES))[BILL]
        plan = self.prepare(orders, rows, verified=True)
        self.assertEqual(plan["targets"][BILL]["rows"], [4, 5])
        self.assertFalse(plan["targets"][BILL]["added_rows"])

    def test_bulk_manual_order_can_share_tracking_with_a_different_order_in_another_bl(self):
        orders = assemble(example(FIRST))
        orders[0]["manual_added"] = True
        other_orders = assemble(example(SECOND, "3316572771225002999"))
        row = build_rows(SimpleNamespace(id="old", bl=SECOND, orders=other_orders, rules=RULES))[BILL][0]
        plan = self.prepare(orders, [row])
        self.assertEqual(plan["targets"][BILL]["added_rows"], [5])
