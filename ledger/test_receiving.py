from copy import deepcopy
from unittest.mock import MagicMock, patch

import httpx
from django.test import Client, TestCase, override_settings

from .domain import DataError
from .receiving import parse_orders, parse_products, parse_photos, purchase_options
from .receiving_review import initial_review, assessed_review


class ReceivingTests(TestCase):
    @override_settings(PRODUCTION=True)
    @patch.dict("os.environ", {"RECEIVING_ALLOWED_NETWORKS": "192.0.2.33/32"})
    def test_office_access_needs_no_login_and_keeps_billing_public(self):
        self.assertEqual(self.client.get("/bl-cost/").status_code, 200)
        ready = self.client.get("/receiving/ready/")
        self.assertEqual(ready.json(), {"receiving": "ready"})
        self.assertEqual(ready["Access-Control-Allow-Origin"], "https://jppack.netlify.app")
        self.assertEqual(self.client.get("/receiving/").status_code, 403)
        self.assertEqual(self.client.get("/receiving/api/orders/").status_code, 403)
        self.assertEqual(self.client.post("/receiving/api/orders/").status_code, 405)
        office = {"HTTP_CF_CONNECTING_IP": "192.0.2.33", "HTTP_CF_RAY": "example"}
        outside = {**office, "HTTP_CF_CONNECTING_IP": "192.0.2.31", "HTTP_X_FORWARDED_FOR": "192.0.2.33"}
        self.assertEqual(self.client.get("/receiving/", **office).status_code, 200)
        self.assertEqual(self.client.get("/receiving/api/orders/202612070001/", **outside).status_code, 403)
        with patch("ledger.receiving.load_orders", return_value=[{"id": "202612070001"}]):
            result = self.client.get("/receiving/api/orders/", **office)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["orders"], [{"id": "202612070001"}])
        self.assertIn("no-store", result["Cache-Control"])

    def test_parser_checks_the_receiving_filter_and_limits_search_scope(self):
        row = """
        <tr class="TopLine"><td><input name="chkORD_SEQ" value="73"></td><td><span>202612070001</span></td>
        <td></td><td></td><td><p>지정 배송지</p>박검수</td><td></td><td></td><td>2 / 2</td></tr>
        <tr><td><input name="AdmMemo" value="입고 요청"><textarea name="MgrMemo">검정</textarea></td></tr>
        """
        form = """<form name="frmSearch"><select name="shWareTypeCd"><option value="">모두</option>
        <option value="1" selected>지정 배송지</option><option value="2">쿠팡</option></select>
        <input name="shStatusCd" value="6"><input name="shSendType" value="N"></form>"""
        columns = '<thead><tr>' + '<th></th>' * 7 + '<th>수량/실제수량<br>총액</th></tr></thead>'
        page = form + '<table id="orderTable">' + columns + row.replace("2 / 2", "3 / 4") + '</table>'
        found = parse_orders(page)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["recipient"], "박검수")
        self.assertEqual(found[0]["managerMemo"], "검정")
        self.assertEqual(found[0]["adminMemo"], "입고 요청")
        self.assertTrue(found[0]["memosAvailable"])
        self.assertEqual(found[0]["orderQuantity"], 3)
        self.assertEqual(found[0]["registeredQuantity"], 4)
        self.assertIsNone(initial_review(found[0])["receiptQuantity"])
        self.assertEqual(parse_orders(page, "202612070002"), [])
        for memo in ("需要贴条码", "条 码"):
            excluded = page.replace("입고 요청", memo)
            self.assertEqual(parse_orders(excluded), [])
            self.assertEqual(parse_orders(excluded, "202612070001"), [])
        manager_only = parse_orders(page.replace(">검정</textarea>", ">条码</textarea>"))
        self.assertEqual(len(manager_only), 1)
        self.assertEqual(initial_review(manager_only[0])["status"], "hold")
        with self.assertRaises(DataError):
            parse_orders(page.replace('value="N"', 'value="Y"'))

    def test_original_reference_and_tracking_scoped_photos(self):
        url = "https://cbu01.alicdn.com/example.jpg"
        row = f"""<table><tr><td><input name="chkPRO"></td><td><a href="{url}"><img src="{url}"></a></td>
        <td>방석<br>검정</td><td></td><td><input name="sOrdValue" value="9000000000000000003">
        <input name="frgValue" value="TRACK123"><button>실사보기</button></td>
        <td></td><td>검정 · 대형</td><td></td><td>2</td></tr></table>"""
        product = parse_products(row)[0]
        self.assertEqual(product["reference"], url)
        self.assertEqual(product["option"], "검정 · 대형")
        self.assertEqual(product["order1688"], "9000000000000000003")
        photo = """<table><tr><td>트래킹번호: TRACK123</td></tr>
        <tr><td><img src="/UpFile/OrdFrgImg/photo0.jpg"></td></tr>
        <tr><td><img src="/UpFile/OrdFrgImg/photo1.jpg"></td></tr>
        <tr><td><img src="https://unrelated.invalid/UpFile/OrdFrgImg/photo2.jpg"></td></tr>
        <tr><td>트래킹번호: TRACK234</td></tr><tr><td><img src="/UpFile/OrdFrgImg/photo3.jpg"></td></tr></table>"""
        self.assertEqual(parse_photos(photo, "TRACK123"),
                         ["https://www.jungpan.com/UpFile/OrdFrgImg/photo1.jpg"])

    def test_jungpan_child_options_read_quantities_from_their_detail_table(self):
        from .receiving import parse_registered_options

        table = """<table><thead><tr><th>번호</th><th>상품번호</th><th>상품이미지</th>
        <th>상품명</th><th>국내상품명</th><th>쿠팡바코드번호</th><th>색상<br>사이즈</th><th>단가(￥),수량<br>합계</th></tr>
        <tbody><tr><td>1</td><td></td><td></td><td>상품</td><td></td><td></td>
        <td>B20<br>큰 옵션</td><td>¥ 10.45 * 4<br><span>¥ 41.8</span></td></tr>
        <tr><td>1</td><td></td><td><img src="https://cbu01.alicdn.com/option.jpg"></td><td>상품</td><td></td><td></td>
        <td>A15<br>작은 옵션</td><td>¥ 6.65 * 7<br><span>¥ 46.55</span></td></tr></tbody></thead></table>"""
        self.assertEqual(parse_registered_options(table), [])
        self.assertEqual(parse_registered_options('<div class="items-temp"><div class="itembox">' + table + '</div></div>'), [
            {"option": "A15 · 작은 옵션", "quantity": 7, "reference": "https://cbu01.alicdn.com/option.jpg"},
            {"option": "B20 · 큰 옵션", "quantity": 4, "reference": ""},
        ])

    @patch.dict("os.environ", {"RECEIVING_ALLOWED_NETWORKS": "127.0.0.1/32", "OPENAI_API_KEY": ""})
    def test_direct_review_saves_tallies_without_automating_approval(self):
        number = "209901010001"
        path = f"/receiving/api/orders/{number}/"
        revision = "a" * 64
        photos = ["https://www.jungpan.com/UpFile/OrdFrgImg/photo1.jpg",
                  "https://www.jungpan.com/UpFile/OrdFrgImg/photo2.jpg"]
        details = {"products": [{"tracking": "TEST", "order1688": "9000000000000000003"}],
                   "jungpanOptions": [{"option": "A", "quantity": 1}, {"option": "B", "quantity": 2}],
                   "purchaseOptions": [], "shipments": {"TEST": {"photos": photos}},
                   "review": initial_review({"orderQuantity": 3, "registeredQuantity": 3, "managerMemo": "포장 별도 요청"}),
                   "_order": "b" * 64, "_evidence": revision}
        observations = {"version": revision, "unit": "套", "options": [
            {"option": "B", "quantity": 2, "photo": 1}, {"option": "A", "quantity": 1, "photo": 2},
        ], "originPhoto": 2}
        with patch("ledger.receiving.load_order", side_effect=lambda *a, **kw: deepcopy(details)):
            self.assertEqual(self.client.get(path).json()["evidenceVersion"], revision)
            self.assertEqual(self.client.post(path + "review/", {"direct": {**observations, "version": "c" * 64}},
                                              content_type="application/json").status_code, 409)
            unacceptable = {**observations, "options": [{"option": "A", "quantity": 1, "photo": 3}]}
            self.assertEqual(self.client.post(path + "review/", {"direct": unacceptable},
                                              content_type="application/json").status_code, 400)
            result = self.client.post(path + "review/", {"direct": observations}, content_type="application/json")
            self.assertEqual(result.status_code, 200)
            saved = self.client.get(path).json()["review"]
            self.assertEqual((saved["receiptQuantity"], saved["source"], saved["status"]), (3, "direct", "hold"))
            self.assertEqual([p["receivedQuantity"] for p in saved["optionChecks"]], [1, 2])
            self.assertEqual(self.client.post(path + "approve/", {"revision": revision}, content_type="application/json").status_code, 409)

    @patch.dict("os.environ", {"RECEIVING_ALLOWED_NETWORKS": "127.0.0.1/32", "OPENAI_API_KEY": ""})
    def test_direct_photos_can_clear_a_routine_condition_request(self):
        path = "/receiving/api/orders/209901010002/"
        revision = "a" * 64
        row = {"orderQuantity": 1, "registeredQuantity": 1, "managerMemo": "J",
               "adminMemo": "详细检查 有无赃物、破损、划伤"}
        base = initial_review(row)
        self.assertEqual((base["memoStatus"], base["memoChecks"]), ("pending", ["condition"]))
        self.assertEqual(initial_review({**row, "adminMemo": "数量检查 拿出5个 详细检查"})["memoStatus"], "manual")
        details = {"products": [{"tracking": "TEST", "order1688": "9000000000000000003"}],
                   "jungpanOptions": [{"option": "A", "quantity": 1}], "purchaseOptions": [],
                   "shipments": {"TEST": {"photos": ["one", "two", "three"]}},
                   "review": {**base, "shippingAvailable": False}, "_order": "b" * 64, "_evidence": revision}
        direct = {"version": revision, "unit": "EA", "options": [{"option": "A", "quantity": 1, "photo": 1}],
                  "originPhoto": 3}
        with patch("ledger.receiving.load_order", side_effect=lambda *a, **kw: deepcopy(details)):
            waiting = self.client.post(path + "review/", {"direct": direct}, content_type="application/json").json()["review"]
            self.assertEqual((waiting["status"], waiting["originStatus"], waiting["memoStatus"]),
                             ("hold", "confirmed", "manual"))
            rejected = self.client.post(path + "review/", {"direct": {**direct, "conditionPhotos": [4]}},
                                        content_type="application/json")
            self.assertEqual(rejected.status_code, 400)
            recorded = self.client.post(path + "review/", {"direct": {**direct, "conditionPhotos": [1, 2]}},
                                        content_type="application/json")
            self.assertEqual(recorded.status_code, 200)
            saved = self.client.get(path).json()["review"]
            self.assertEqual((saved["status"], saved["memoStatus"], saved["evidence"]["condition"]),
                             ("normal", "confirmed", [1, 2]))
            self.assertFalse(saved["shippingAvailable"])

    def test_complex_order_shows_shipment_evidence_without_allocating_it(self):
        row = {"orderQuantity": 3, "registeredQuantity": 4, "managerMemo": "다른 주문과 수량 합쳐"}
        review = initial_review(row)
        self.assertEqual(review["status"], "hold")
        self.assertIn("합산", review["reason"])
        evidence = {"total": {"quantity": 4, "complete": True, "photos": [1]},
                    "origin": {"text": "MADE IN CHINA", "photos": [3]}, "specialReview": False}
        result = assessed_review(review, [{"quantity": "4"}], evidence, 3)
        self.assertEqual(result["shipmentQuantity"], 4)
        self.assertIsNone(result["receiptQuantity"])
        self.assertEqual(result["originStatus"], "confirmed")
        self.assertEqual(result["status"], "hold")

    def test_quantity_and_all_options_must_agree_for_normal_receiving(self):
        row = {"orderQuantity": 4, "registeredQuantity": 4}
        products = [{"quantity": "2"}, {"quantity": "2"}]
        review = initial_review(row, products, photo_count=3)
        def observations(count1, count2):
            return {"options": [
                {"index": 1, "quantity": count1, "complete": True, "quantityPhotos": [1], "visible": True, "photos": [1]},
                {"index": 2, "quantity": count2, "complete": True, "quantityPhotos": [2], "visible": True, "photos": [2]},
            ], "origin": {"text": None, "kind": "gold_origin_sticker_blurred", "photos": [3]}, "specialReview": False}
        normal = assessed_review(review, products, observations(2, 2), 3)
        self.assertEqual((normal["status"], normal["receiptQuantity"], normal["quantityStatus"]), ("normal", 4, "matched"))
        mismatch = assessed_review(review, products, observations(1, 3), 3)
        self.assertEqual((mismatch["status"], mismatch["receiptQuantity"], mismatch["quantityStatus"]), ("hold", 4, "different"))
        self.assertEqual(mismatch["optionQuantities"], [1, 3])
        self.assertEqual(mismatch["optionChecks"], [
            {"receivedQuantity": 1, "visible": True, "photos": [1]},
            {"receivedQuantity": 3, "visible": True, "photos": [2]},
        ])
        partial = observations(2, 2)
        partial["options"][1]["quantityPhotos"] = [0]
        pending = assessed_review(review, products, partial, 3)
        self.assertEqual((pending["status"], pending["receiptQuantity"]), ("hold", None))
        self.assertEqual(pending["optionChecks"][1], {"receivedQuantity": None, "visible": True, "photos": [2]})
        for option in products:
            option["unit"] = "个"
        wrong_unit = observations(2, 2)
        for option in wrong_unit["options"]:
            option["unit"] = "盒"
        self.assertEqual(assessed_review(review, products, wrong_unit, 3)["status"], "hold")

    def test_bulk_total_may_match_but_does_not_replace_option_evidence(self):
        products = [{"quantity": "100"}, {"quantity": "100"}]
        review = initial_review({"orderQuantity": 200}, products, photo_count=3)
        evidence = {"total": {"quantity": 200, "complete": True, "photos": [1]},
                    "origin": {"text": "Made in China", "photos": [3]}, "specialReview": False}
        result = assessed_review(review, products, evidence, 3)
        self.assertEqual(result["quantityStatus"], "matched")
        self.assertEqual(result["optionStatus"], "unknown")
        self.assertEqual(result["status"], "hold")
        evidence["options"] = [{"index": 1, "quantity": 101, "complete": True, "quantityPhotos": [1]}]
        different = assessed_review(review, products, evidence, 3)
        self.assertEqual((different["quantityStatus"], different["status"]), ("different", "hold"))

    def test_customer_memo_cannot_be_skipped_when_other_checks_pass(self):
        row = {"orderQuantity": 2, "registeredQuantity": 2, "managerMemo": "접지 말고 보내 주세요."}
        products = [{"quantity": "2"}]
        memo = initial_review(row, products, photo_count=2)
        self.assertEqual((memo["status"], memo["memoStatus"]), ("hold", "manual"))
        self.assertTrue(memo["canInspectPhotos"])
        self.assertFalse(initial_review({**row, "managerMemo": "바코드 부착"}, products, photo_count=2)["canInspectPhotos"])
        row.update(managerMemo="수량 확인", adminMemo="数量检查 确认有无破损 脏污")
        routine = initial_review(row, products, photo_count=2)
        evidence = {"options": [{"index": 1, "quantity": 2, "complete": True, "quantityPhotos": [1],
                                 "visible": True, "photos": [1]}], "origin": {"text": "Made in China", "photos": [2]},
                    "specialReview": False}
        self.assertEqual(assessed_review(routine, products, evidence, 2)["status"], "hold")
        evidence["condition"] = {"ok": True, "photos": [1]}
        self.assertEqual(assessed_review(memo, products, evidence, 2)["status"], "hold")
        checked = assessed_review(routine, products, evidence, 2)
        self.assertEqual((checked["status"], checked["memoStatus"]), ("normal", "confirmed"))

    @patch.dict("os.environ", {"RECEIVING_ALLOWED_NETWORKS": "127.0.0.1/32"})
    def test_shared_review_and_one_approval_ignore_changed_and_duplicate_submissions(self):
        from .models import ReceivingInspection
        from .receiving import order_version, public_review

        number = "202612070001"
        row = {"id": number, "seq": "73", "orderQuantity": 2, "registeredQuantity": 2}
        version = order_version(row)
        check = ReceivingInspection.objects.create(order_id=number, order_version=version, evidence_version="a" * 64,
                                                   result={"status": "normal", "receiptQuantity": 2})
        shared = public_review(check, version)
        self.assertEqual(shared["receiptQuantity"], 2)
        self.assertIsNone(public_review(check, order_version({**row, "managerMemo": "바코드 부착"})))
        path = f"/receiving/api/orders/{number}/approve/"
        with patch("ledger.receiving.dispatch_receiving", return_value=("sent", "출고대기 전환을 확인했습니다.")) as dispatch:
            self.assertEqual(self.client.post(path, {"revision": "b" * 64}, content_type="application/json").status_code, 409)
            self.assertEqual(self.client.post(path, {"revision": "a" * 64}, content_type="application/json").json()["state"], "sent")
            self.assertEqual(self.client.post(path, {"revision": "a" * 64}, content_type="application/json").json()["state"], "sent")
            dispatch.assert_called_once()

        check.shipping_state = ""
        check.save()
        with patch("ledger.receiving.dispatch_receiving", return_value=("uncertain", "상태를 확인해 주세요.")) as dispatch:
            self.client.post(path, {"revision": "a" * 64, "verifyOnly": True}, content_type="application/json")
            dispatch.assert_called_once_with(number, "a" * 64, check_only=True)

    def test_exact_release_button_checks_current_evidence_before_one_write(self):
        from .jungpan import soup
        from .receiving import dispatch_receiving, shipping_fields

        html = '<button class="btnSend_73" onclick=\'fncSend_M(73,1,"N","Y");\'>출고확인요청(출고대기)</button>'
        fields = shipping_fields(soup(html), "73")
        self.assertEqual(fields, {"ORD_SEQ": "73", "WAY_CD": "1", "mixtype": "N", "sKind": "Y"})
        self.assertIsNone(shipping_fields(soup(html.replace("출고대기", "작업완료")), "73"))
        self.assertIsNone(shipping_fields(soup(html.replace('"Y"', '"R"')), "73"))
        number = "202612070001"
        with patch("ledger.receiving.Jungpan") as connection, patch("ledger.receiving.scoped_orders") as read, patch(
            "ledger.receiving.order_details", return_value={"_evidence": "fresh", "purchaseOptions": [{}],
                                                             "review": {"canReview": True}, "_action": fields}
        ):
            upstream = connection.return_value.__enter__.return_value
            read.side_effect = [[], [{"action": fields, "url": "https://www.jungpan.com/"}]]
            self.assertEqual(dispatch_receiving(number, "old", check_only=False)[0], "changed")
            upstream.client.post.assert_not_called()
            read.side_effect = [[], [{"action": fields, "url": "https://www.jungpan.com/"}], [{"id": number}]]
            upstream.client.post.side_effect = httpx.ReadTimeout("test lost response")
            self.assertEqual(dispatch_receiving(number, "fresh", check_only=False)[0], "sent")
            upstream.client.post.assert_called_once()

    def test_photo_state_reports_missing_only_after_product_details_are_read(self):
        from .receiving import photo_state

        upstream = MagicMock()
        upstream.request.return_value = '<table><tr><td><input name="chkPRO"></td>' + '<td></td>' * 8 + '</tr></table>'
        self.assertEqual(photo_state(upstream, {"seq": "73"}), "missing")
        upstream.request.return_value = '<p>오류</p>'
        self.assertEqual(photo_state(upstream, {"seq": "74"}), "unknown")

    def test_1688_purchase_options_require_the_original_order_number(self):
        number = "9000000000000000003"
        response = {"result": {"baseInfo": {"idOfStr": number}, "productItems": [
            {"skuInfos": [{"value": "검정"}], "quantity": "2.00", "unit": "个",
             "productImgUrl": ["http://cbu01.alicdn.com/black.jpg"]},
            {"skuInfos": [{"value": "흰색"}], "quantity": 1, "unit": "个"},
        ]}}
        with patch("ledger.receiving.httpx.post") as request:
            request.return_value.json.return_value = response
            options = purchase_options(number, ("123", "test-secret", "test-token"))
            self.assertEqual([(p["option"], p["quantity"]) for p in options], [("검정", 2), ("흰색", 1)])
            self.assertEqual(options[0]["reference"], "https://cbu01.alicdn.com/black.jpg")
            self.assertEqual(request.call_args.kwargs["data"]["orderId"], number)
            response["result"]["baseInfo"]["idOfStr"] = "9000000000000000005"
            self.assertEqual(purchase_options(number, ("123", "test-secret", "test-token")), [])

    @override_settings(PRODUCTION=True)
    @patch.dict("os.environ", {"RECEIVING_ALLOWED_NETWORKS": "192.0.2.33/32", "OPENAI_API_KEY": ""})
    def test_photo_review_requires_office_csrf_and_configured_model(self):
        client = Client(enforce_csrf_checks=True)
        office = {"HTTP_CF_CONNECTING_IP": "192.0.2.33", "HTTP_CF_RAY": "example"}
        dashboard = client.get("/receiving/", **office)
        self.assertEqual(dashboard.status_code, 200)
        token = client.cookies["csrftoken"].value
        path = "/receiving/api/orders/202612070001/review/"
        self.assertEqual(client.post(path, **office).status_code, 403)
        self.assertEqual(client.post(path, HTTP_X_CSRFTOKEN=token, **office).status_code, 503)
        with patch("ledger.receiving.vision_available", return_value=True), patch(
            "ledger.receiving.purchase_credentials", return_value=None
        ):
            self.assertIn("1688 원본", client.post(path, HTTP_X_CSRFTOKEN=token, **office).json()["error"])
        with patch("ledger.receiving.vision_available", return_value=True), patch(
            "ledger.receiving.purchase_credentials", return_value=("123", "test-secret", "test-token")
        ), patch(
            "ledger.receiving.load_order", return_value={"review": {"status": "normal", "receiptQuantity": 4},
                                                         "_order": "r" * 64, "_evidence": "e" * 64}
        ) as load:
            result = client.post(path, HTTP_X_CSRFTOKEN=token, **office)
        self.assertEqual(result.json()["review"]["receiptQuantity"], 4)
        self.assertIsNotNone(result.json()["review"]["reviewedAt"])
        self.assertNotIn("_order", result.json())
        load.assert_called_once_with("202612070001", analyze=True)
