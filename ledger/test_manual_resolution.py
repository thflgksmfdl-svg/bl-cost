import json
from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from .domain import MissingExchangeRate, assemble
from .models import Audit, Batch
from .tests import RULES, source


BL = "202612030048"
OWNER = "202611190043"


def ready_order():
    raw = source()
    raw["children"][0]["ware_err"] = ""
    for product in raw["products"]:
        product["work"] = "작업시간 : 5"
    return assemble(raw)[0]


class ManualResolutionTests(TestCase):
    def test_order_memo_closes_review_without_changing_hold_or_sheet_receipt(self):
        from .domain import hold_duplicate

        order = ready_order()
        hold_duplicate(order, OWNER, order["shop_orders"][0], 2370)
        receipt = {"verified": True, "synced_revision": 3}
        batch = Batch.objects.create(bl=BL, orders=[order], rules=RULES, state="saved", revision=3, sheet_result=receipt)
        held = self.detail(batch)["held_orders"][0]
        data = {"order_id": order["id"], "review_key": held["review_key"], "memo": "기존 BL의 동일 청구 확인"}
        result = self.post(batch, "confirm_hold", **data).json()
        self.assertTrue(result["review_complete"])
        self.assertEqual(result["summary"]["invoice_count"], 0)
        self.assertEqual(self.post(batch, "confirm_hold", **data).status_code, 400)
        batch.refresh_from_db()
        self.assertEqual((batch.revision, batch.sheet_result, batch.orders), (3, receipt, [order]))
        order["billing_hold"]["row"] = 2371
        batch.orders = [order]
        batch.save(update_fields=["orders"])
        self.assertFalse(self.detail(batch)["review_complete"])
        self.assertEqual(self.post(batch, "confirm_hold", **data).status_code, 400)

    def post(self, batch, action, **values):
        data = {"revision": batch.revision, **values}
        return self.client.post(f"/bl-cost/api/batches/{batch.id}/{action}/", json.dumps(data), content_type="application/json")

    def detail(self, batch):
        return self.client.get(f"/bl-cost/api/batches/{batch.id}/").json()

    def test_held_order_is_visible_only_in_held_list_and_does_not_create_group_collision(self):
        duplicate = ready_order()
        legitimate = {**duplicate, "id": "ordinary", "shop_orders": ["3316572771225002111"]}
        hold = {"bl": OWNER, "order_number": duplicate["shop_orders"][0], "reason": "다른 BL의 중복 주문"}
        Batch.objects.create(bl=OWNER, state="saved", orders=[duplicate], rules=RULES)
        batch = Batch.objects.create(bl=BL, state="review", orders=[{**duplicate, "billing_hold": hold, "reviewed": True}, legitimate], rules=RULES)
        detail = self.detail(batch)
        self.assertEqual([order["id"] for order in detail["invoices"]], [legitimate["id"]])
        self.assertEqual(detail["summary"]["invoice_total"], "16500")
        self.assertEqual(detail["summary"]["held_count"], 1)
        self.assertEqual(detail["decisions"], [])
        self.assertEqual(detail["completed_decisions"], [])
        held, = detail["held_orders"]
        self.assertEqual(held["id"], duplicate["id"])
        self.assertEqual(held["billing_hold"], hold)
        self.assertIsNone(held["confirmation"])
        self.assertTrue(held["review_key"])
        group = self.client.get(f"/bl-cost/api/bulk-lookups/?bl={BL}&bl={OWNER}").json()
        self.assertEqual(group["collision"], "")
        self.assertEqual(group["batches"][0]["summary"]["held_count"], 1)
        for action in ("edit", "preview"):
            response = self.post(batch, action, order_id=duplicate["id"], changes={"reviewed": True})
            self.assertEqual(response.status_code, 400)
            self.assertIn("보류된 주문", response.json()["error"])
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.revision), ("review", 0))

    def test_manual_completion_and_reopening_keep_original_error_source_and_sheet_receipt(self):
        batch = Batch.objects.create(bl=BL, state="error", error="원래 실패 원인", source=source(),
                                     sheet_result={"verified": True, "synced_revision": 1}, revision=2)
        self.assertTrue(self.detail(batch)["can_resolve_manually"])
        before = batch.source, batch.sheet_result, batch.state, batch.error
        with patch("ledger.views.Sheets") as sheets, patch("ledger.views.queue_reports") as reports:
            for kind in ("sheet_confirmed", "excluded"):
                with self.subTest(kind=kind):
                    result = self.post(batch, "resolve_manually", resolution=kind, reason="  확인한 내용  ")
                    self.assertEqual(result.status_code, 200, result.content)
                    current = result.json()
                    self.assertEqual(current["manual_resolution"]["kind"], kind)
                    self.assertEqual(current["manual_resolution"]["reason"], "확인한 내용")
                    self.assertFalse(current["can_resolve_manually"])
                    self.assertFalse(current["settled"])
                    self.assertEqual(self.post(batch, "retry").status_code, 409)
                    batch.refresh_from_db()
                    self.assertEqual(self.post(batch, "retry").status_code, 400)
                    self.assertEqual((batch.source, batch.sheet_result, batch.state, batch.error), before)
                    self.assertEqual(self.post(batch, "reopen_manually").status_code, 200)
                    batch.refresh_from_db()
                    self.assertEqual(batch.manual_resolution, {})
                    self.assertEqual((batch.source, batch.sheet_result, batch.state, batch.error), before)
            sheets.assert_not_called()
            reports.assert_not_called()
        self.assertEqual(list(Audit.objects.order_by("id").values_list("action", flat=True)), ["수동 완료 표시", "수동 완료 표시 취소"] * 2)

    def test_only_failed_bls_without_missing_rate_or_active_lookup_can_be_completed(self):
        batch = Batch.objects.create(bl=BL, state="error", error="오류")
        for invalid_reason in (None, "   ", "x" * 501):
            self.assertEqual(self.post(batch, "resolve_manually", resolution="excluded", reason=invalid_reason).status_code, 400)
        self.assertEqual(self.post(batch, "resolve_manually", resolution="unknown", reason="확인").status_code, 400)

        batch.state = "saving"
        batch.save()
        self.assertFalse(self.detail(batch)["can_resolve_manually"])
        self.assertEqual(self.post(batch, "resolve_manually", resolution="excluded", reason="확인").status_code, 400)

        batch.state, batch.manual_lookup = "error", {"state": "fetching"}
        batch.save()
        self.assertFalse(self.detail(batch)["can_resolve_manually"])
        self.assertEqual(self.post(batch, "resolve_manually", resolution="excluded", reason="확인").status_code, 400)

        batch.state, batch.manual_lookup = "review", {}
        batch.orders, batch.collected_at = [ready_order()], timezone.now()
        batch.error = str(MissingExchangeRate("2026-12"))
        batch.save()
        detail = self.detail(batch)
        self.assertEqual(detail["exchange_month"], "2026-12")
        self.assertFalse(detail["can_resolve_manually"])
        self.assertEqual(self.post(batch, "resolve_manually", resolution="excluded", reason="확인").status_code, 400)
        self.assertFalse(Audit.objects.exists())

    def test_legacy_duplicate_retry_starts_with_original_cached_collection(self):
        raw = source()
        batch = Batch.objects.create(bl=BL, state="error", error=f"1688 오더넘버가 BL {OWNER}에 이미 있습니다.", source=raw, bulk_lookup=True)
        self.assertEqual(self.detail(batch)["state"], "error")
        self.assertEqual(self.post(batch, "retry").status_code, 200)
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.source, batch.error), ("queued", raw, ""))

    def test_migration_only_hides_the_mistaken_failed_lookup_in_history(self):
        migration = import_module("ledger.migrations.0009_hide_mistaken_lookup")
        error = "정확히 일치하는 주문을 찾지 못했습니다. BL·검색 범위·로그인 상태를 확인해 주세요."
        mistaken = Batch.objects.create(pk="a92a47d9-2ccb-462f-8035-6370c7c22330", bl="202611301415",
                                         state="error", error=error, source=source())
        another = Batch.objects.create(bl=BL, state="error", error=error)
        Audit.objects.create(batch=mistaken, action="조회 요청")
        schema_editor = connection.schema_editor()
        original_values = {"orders": [], "sheet_result": {}, "sheet_plan": {}, "collected_at": None}
        for field, value in {
            "orders": [ready_order()], "sheet_result": {"verified": True},
            "sheet_plan": {"pending": []}, "collected_at": timezone.now(),
        }.items():
            with self.subTest(field=field):
                Batch.objects.filter(pk=mistaken.pk).update(**{field: value})
                migration.hide_mistaken_lookup(apps, schema_editor)
                mistaken.refresh_from_db()
                self.assertFalse(mistaken.hidden_from_history)
                Batch.objects.filter(pk=mistaken.pk).update(**original_values)

        migration.hide_mistaken_lookup(apps, schema_editor)
        history_url = "/bl-cost/api/batches/"
        history = self.client.get(history_url).json()["batches"]
        self.assertEqual([item["bl"] for item in history], [another.bl])
        self.assertEqual(self.detail(mistaken)["error"], error)
        mistaken.refresh_from_db()
        self.assertTrue(mistaken.hidden_from_history)
        self.assertEqual(mistaken.source, source())
        self.assertEqual(mistaken.audit_set.count(), 1)

        mistaken.state = "saved"
        mistaken.save(update_fields=["state"])
        history = self.client.get(history_url).json()["batches"]
        self.assertCountEqual([item["bl"] for item in history], [mistaken.bl, another.bl])

        migration.restore_mistaken_lookup(apps, schema_editor)
        mistaken.refresh_from_db()
        self.assertFalse(mistaken.hidden_from_history)
