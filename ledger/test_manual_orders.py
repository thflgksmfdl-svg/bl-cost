import copy
import json
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from .domain import DataError, assemble, calculate
from .jungpan import Jungpan, LIST
from .manual_orders import order_number, process_manual
from .models import Batch
from .reports import build_report
from .sheets import BILL, build_rows
from .tests import RULES, source


def addition():
    raw = source()
    raw["children"][0].update(seq="19001", number="202611300001", recipient="수동 추가 고객")
    for i, p in enumerate(raw["products"]):
        p.update(unit=str(29001+i), child_seq="19001", order="3390000000000000001", tracking="MANUAL-TRACK")
    return {"children": raw["children"], "products": raw["products"]}


def child_html(number="202611300001"):
    cells = ['<input name="chkORD_SEQ" value="19001">', number, '', '회원', '쿠팡로켓그로스<br>수동 추가 고객', '', '', '16 / 16<br>￥ 2000<br>￥ 1958', '', '', '', '', '']
    return '<table id="orderTable"><tr>'+''.join(f'<td>{v}</td>' for v in cells)+'</tr></table><input id="WareErrMemo19001" value="OPP 300개 사용"><input id="AdmMemo19001" value=""><select id="BoxCnt19001"><option value="0" selected>0</option></select>'


def product_html(order="3390000000000000001", child="19001"):
    return f'<table><tr><td>29001</td><td></td><td>예시 상품</td><td><input name="frgValue" value="MANUAL-TRACK"><div><input name="sOrdValue" value="{order}"><input name="ORD_SEQ_P" value="{child}"></div></td><td></td><td>작업시간 : 7</td><td></td><td></td><td>16</td><td>￥ 1958</td><td>입고완료</td></tr></table>'


class ManualParserTests(SimpleTestCase):
    def test_numbers_are_text_and_must_be_exact_identifiers(self):
        for value in ("202611300001", "168812219111", "3390000000000000001"):
            self.assertEqual(order_number(" "+value+" "), value)
        for value in (None, 3390000000000000001, "202613300001", "331e10", "=1234", "", "20261130", "202611300001 OR 1=1"):
            with self.subTest(value=value), self.assertRaises(DataError):
                order_number(value)

    def test_shop_search_uses_the_real_shop_order_field_and_collects_whole_child(self):
        for number in ("202611300001", "168812219111", "3390000000000000001"):
            listing = child_html(number) if len(number) == 12 else child_html()
            with self.subTest(number=number), Jungpan() as jp, patch.object(jp, "login"), patch.object(jp, "request", side_effect=[listing, product_html()]) as request:
                raw = jp.collect_order(number)
                params = request.call_args_list[0].kwargs["data"]
                self.assertEqual(params["shOrdNo" if len(number)==12 else "shChOrdNo"], number)
                if len(number) == 12:
                    self.assertEqual(raw["children"][0]["number"], number)
                self.assertEqual(raw["children"][0]["amount"], "1958")
                self.assertEqual(raw["products"][0]["order"], "3390000000000000001")

    def test_wrong_shop_order_and_bundle_are_never_added(self):
        for number, html in [("3390000000000000001", product_html(order="3390000000000000002")), ("202611300001", product_html(child="19002"))]:
            with self.subTest(number=number), Jungpan() as jp, patch.object(jp, "login"), patch.object(jp, "request", side_effect=[child_html(), html]):
                with self.assertRaises(DataError):
                    jp.collect_order(number)


class ManualWorkflowTests(TestCase):
    def setUp(self):
        raw = source()
        self.batch = Batch.objects.create(bl=raw["bl"], state="review", source=raw, orders=assemble(raw), rules=copy.deepcopy(RULES), collected_at=timezone.now())

    def post(self, action, **values):
        return self.client.post(f"/api/batches/{self.batch.id}/{action}/", json.dumps({"revision":self.batch.revision, **values}), content_type="application/json")

    def fetching(self):
        self.batch.manual_lookup = {"state":"fetching", "number":"3390000000000000001"}
        self.batch.save()

    def test_request_is_queued_without_network_or_sheet_writes(self):
        with patch("ledger.manual_orders.Jungpan") as jp, patch("ledger.views.Sheets") as sheets:
            r = self.post("manual_add", number="3390000000000000001")
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.json()["manual_lookup"]["state"], "queued")
        self.assertEqual(r.json()["revision"], 0)
        jp.assert_not_called(); sheets.assert_not_called()
        self.assertEqual(self.post("manual_add", number="3390000000000000002").status_code, 400)
        self.assertEqual(self.post("edit", order_id="17974", changes={"extra_hours":"1"}).status_code, 400)

    def test_duplicate_invalid_and_stale_requests_leave_source_unchanged(self):
        original = copy.deepcopy(self.batch.source)
        for number in (self.batch.bl, "3316572771225002998", "202613300001", "hello"):
            self.assertEqual(self.post("manual_add", number=number).status_code, 400)
        r = self.client.post(f"/api/batches/{self.batch.id}/manual_add/", json.dumps({"revision":99, "number":"3390000000000000001"}), content_type="application/json")
        self.assertEqual(r.status_code, 409)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.source, original)

    def test_addition_preserves_existing_decisions_and_matches_reports_and_sheet_rows(self):
        self.batch.orders[0].update(reviewed=True, extra_amount="3300", reason="기존 결정")
        before = copy.deepcopy(self.batch.orders[0]); self.fetching()
        with patch("ledger.manual_orders.Jungpan") as jp:
            jp.return_value.__enter__.return_value.collect_order.return_value = addition()
            process_manual(self.batch)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.orders[0], before)
        self.assertEqual(len(self.batch.orders), 2)
        self.assertTrue(self.batch.orders[1]["manual_added"])
        self.assertEqual(self.batch.state, "approved")
        self.assertEqual(self.batch.manual_lookup["state"], "done")
        self.assertTrue(self.batch.source["children"][1]["manual_added"])
        report = build_report({"legacy":{}, "billing":{}}, [self.batch])
        self.assertEqual(report["rows"][0]["verification"], "원본·DB 일치")
        self.batch.orders[1].update(reviewed=True, extra_amount="1000", reason="추가 OPP")
        row = build_rows(self.batch)[BILL][1]
        self.assertEqual(row[1], self.batch.bl)
        self.assertIn("수동 추가건", row[29])

    def test_existing_other_batch_and_repeat_order_are_rejected_without_modification(self):
        foreign_raw = addition()
        other = Batch.objects.create(bl="202611270041", state="saved", orders=assemble(foreign_raw), rules=RULES)
        self.fetching()
        for foreign in (True, False):
            if not foreign:
                other.delete()
                self.batch.orders += assemble(foreign_raw)
                self.batch.save()
            before = copy.deepcopy(self.batch.orders)
            with patch("ledger.manual_orders.Jungpan") as jp:
                jp.return_value.__enter__.return_value.collect_order.return_value = foreign_raw
                with self.assertRaises(DataError):
                    process_manual(self.batch)
            self.batch.refresh_from_db()
            self.assertEqual(self.batch.orders, before)

    def test_lookup_failure_does_not_change_existing_orders(self):
        self.fetching(); before = copy.deepcopy(self.batch.orders)
        with patch("ledger.manual_orders.Jungpan") as jp:
            jp.return_value.__enter__.return_value.collect_order.side_effect = DataError("중판 조회 실패")
            with self.assertRaises(DataError):
                process_manual(self.batch)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.orders, before)

    def test_refresh_preserves_manual_sources_and_deduplicates_new_native_members(self):
        from .management.commands.runworker import process
        self.fetching()
        with patch("ledger.manual_orders.Jungpan") as jp:
            jp.return_value.__enter__.return_value.collect_order.return_value = addition()
            process_manual(self.batch)
        self.batch.refresh_from_db(); self.batch.state="saved"; self.batch.save()
        self.assertEqual(self.post("refresh", confirm_discard=True).status_code, 200)
        self.batch.refresh_from_db(); self.batch.state="fetching"; self.batch.save()
        with patch("ledger.management.commands.runworker.Jungpan") as jp, patch("ledger.management.commands.runworker.Sheets") as sheets:
            jp.return_value.__enter__.return_value.collect.return_value = source()
            sheets.return_value.rules.return_value = RULES
            process(self.batch)
        self.batch.refresh_from_db()
        self.assertEqual(len(self.batch.orders), 2)
        self.assertTrue(self.batch.orders[1]["manual_added"])
        self.assertEqual(self.batch.source["children"][1]["number"], "202611300001")
        self.batch.state = "saved"; self.batch.save()
        self.assertEqual(self.post("refresh", confirm_discard=True).status_code, 200)
        self.batch.refresh_from_db(); self.batch.state="fetching"; self.batch.save()
        native = source(); added = addition()
        native["children"] += added["children"]; native["products"] += added["products"]
        with patch("ledger.management.commands.runworker.Jungpan") as jp, patch("ledger.management.commands.runworker.Sheets") as sheets:
            jp.return_value.__enter__.return_value.collect.return_value = native
            sheets.return_value.rules.return_value = RULES
            process(self.batch)
        self.batch.refresh_from_db()
        self.assertEqual(len(self.batch.orders), 2)
        self.assertFalse(self.batch.orders[1]["manual_added"])

    def test_manual_order_cannot_be_charged_again_when_its_actual_bl_is_collected(self):
        from .management.commands.runworker import process
        foreign = assemble(addition())
        foreign[0]["manual_added"] = True
        Batch.objects.create(bl="202611270041", state="saved", orders=foreign, rules=RULES)
        self.batch.state = "fetching"; self.batch.save()
        raw = source(); added = addition()
        raw["children"] += added["children"]; raw["products"] += added["products"]
        with patch("ledger.management.commands.runworker.Jungpan") as jp, patch("ledger.management.commands.runworker.Sheets") as sheets:
            jp.return_value.__enter__.return_value.collect.return_value = raw
            with self.assertRaisesMessage(DataError, "수동 추가"):
                process(self.batch)
            sheets.assert_not_called()
