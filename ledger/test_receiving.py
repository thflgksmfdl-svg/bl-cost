from copy import deepcopy
from unittest.mock import MagicMock, patch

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
        action = """<tr><td><button class="btnSend_73" onclick='fncSend_M(73,1,"N" , "R");'>출고확인요청</button></td></tr>"""
        action_page = page.replace("</table>", action + "</table>")
        self.assertEqual(parse_orders(action_page, "202612070001")[0]["shippingFields"],
                         {"ORD_SEQ": "73", "WAY_CD": "1", "mixtype": "N"})
        for invalid in (action_page.replace("fncSend_M(73", "fncSend_M(74"), action_page.replace(action, action * 2)):
            self.assertIsNone(parse_orders(invalid, "202612070001")[0]["shippingFields"])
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
        pending = assessed_review(routine, products, evidence, 2)
        self.assertEqual((pending["status"], pending["reason"]),
                         ("hold", "사진에서 파손·오염 여부를 확인하지 못했습니다."))
        evidence["condition"] = {"ok": False, "issue": "dirt", "photos": [1]}
        defect = assessed_review(routine, products, evidence, 2)
        self.assertEqual((defect["status"], defect["reason"]), ("hold", "실사에서 오염을 확인했습니다."))
        self.assertEqual(defect["evidence"]["condition"], [1])
        evidence["condition"] = {"ok": True, "photos": [1]}
        self.assertEqual(assessed_review(memo, products, evidence, 2)["status"], "hold")
        checked = assessed_review(routine, products, evidence, 2)
        self.assertEqual((checked["status"], checked["memoStatus"]), ("normal", "confirmed"))

    def test_sorting_memo_does_not_hold_matching_option_counts(self):
        from .receiving import record_direct_review

        row = {"orderQuantity": 220, "registeredQuantity": 220,
               "managerMemo": "요청사항: [창고 작업] 빠른배송 요청 / [기타] 빠른배송 요청",
               "adminMemo": "数量检查 按颜色、规格需要分类，详细检查"}
        options = [{"option": "A", "quantity": 100}, {"option": "B", "quantity": 120}]
        review = initial_review(row)
        self.assertTrue(review["canReview"])
        self.assertTrue(initial_review({**row, "adminMemo": "색상·규격별 분류와 상세 검사 요청"})["canReview"])
        self.assertEqual(initial_review({**row, "adminMemo": row["adminMemo"] + " 条码贴标"})["status"], "hold")
        self.assertEqual(initial_review({**row, "adminMemo": row["adminMemo"] + " 拿出5个"})["status"], "hold")
        evidence = {"total": {"quantity": 220, "complete": True, "photos": [1]},
                    "options": [{"index": 1, "visible": True, "photos": [1]}, {"index": 2, "visible": True, "photos": [2]}],
                    "origin": {"text": "Made in China", "photos": [3]}, "specialReview": False}
        self.assertEqual(assessed_review(review, options, evidence, 3)["status"], "normal")

        details = {"review": review, "products": [{"tracking": "TEST", "order1688": "9000000000000000003"}],
                   "purchaseOptions": [], "jungpanOptions": options, "shipments": {"TEST": {"photos": ["a", "b", "c"]}}}
        direct = {"unit": "EA", "options": [{"option": "A", "quantity": 100, "photo": 1},
                                           {"option": "B", "quantity": 120, "photo": 2}], "originPhoto": 3}
        record_direct_review(details, direct)
        self.assertEqual((details["review"]["status"], details["review"]["sortingMemo"]), ("normal", True))
        details["review"] = review
        direct["options"][0]["quantity"], direct["options"][1]["quantity"] = 120, 100
        record_direct_review(details, direct)
        self.assertEqual((details["review"]["status"], details["review"]["quantityStatus"]), ("hold", "different"))

    def test_sample_inspection_memo_does_not_require_proof_of_the_sample(self):
        from .receiving import record_direct_review

        row = {"orderQuantity": 20, "registeredQuantity": 20, "adminMemo": "数量检查 拿出5个 详细检查"}
        review = initial_review(row)
        self.assertEqual((review["canReview"], review["memoReference"]), (True, True))
        self.assertEqual(initial_review({**row, "adminMemo": row["adminMemo"] + " 贴条码"})["status"], "hold")
        details = {"review": review, "products": [{"tracking": "TEST", "order1688": "9000000000000000003"}],
                   "purchaseOptions": [], "jungpanOptions": [{"option": "A", "quantity": 20}],
                   "shipments": {"TEST": {"photos": ["quantity", "origin"]}}}
        direct = {"unit": "EA", "options": [{"option": "A", "quantity": 20, "photo": 1}]}
        record_direct_review(details, direct)
        self.assertEqual(details["review"]["status"], "hold")
        details["review"] = review
        record_direct_review(details, {**direct, "originPhoto": 2})
        self.assertEqual((details["review"]["status"], details["review"]["receiptQuantity"]), ("normal", 20))

    def test_sizes_and_sampling_memos_allow_review_of_larger_photo_sets(self):
        products = [{"quantity": "18"}]
        for note, count in (("数量检查 按颜色 尺码 需要分类 详细检查", 17),
                            ("数量检查 按颜色 需要分类 每个拿出5个 详细检查", 14),
                            ("数量检查 按颜色、纯度 需要分类 每个拿出20个 详细检查", 7),
                            ("数量检查 按照顏色和材質 分類 每種抽出5对 詳細檢查", 6)):
            with self.subTest(note=note):
                review = initial_review({"orderQuantity": 18, "adminMemo": note}, products, photo_count=count)
                self.assertEqual((review["status"], review["canInspectPhotos"], review["memoReference"]),
                                 ("pending", True, True))
                manual = initial_review({"orderQuantity": 18, "adminMemo": note + " 另行贴标"},
                                        products, photo_count=count)
                self.assertEqual((manual["status"], manual["memoStatus"]), ("hold", "manual"))

    def test_confirmed_quantity_difference_is_shown_even_with_a_manual_memo(self):
        options = [{"option": name, "quantity": 100} for name in ("3mm", "4mm", "5mm")]
        order = {"orderQuantity": 300, "managerMemo": "별도 포장 요청"}
        evidence = {"total": {"quantity": 301, "complete": True, "photos": [1, 2, 3]}}
        result = assessed_review(initial_review(order), options, evidence, 3)
        self.assertEqual((result["quantityStatus"], result["memoStatus"], result["receiptQuantity"]),
                         ("different", "manual", 301))
        self.assertEqual(result["reason"], "실사에서 확인한 수량이 주문수량과 다릅니다.")
        self.assertEqual(result["optionQuantities"], [None, None, None])

    def test_direct_review_keeps_separate_count_photos_and_visibility(self):
        from .receiving import record_direct_review

        details = {
            "review": initial_review({"orderQuantity": 5, "adminMemo": "数量检查 按颜色 尺码 需要分类 详细检查"}),
            "products": [{"tracking": "TEST", "order1688": "9000000000000000003"}],
            "purchaseOptions": [], "jungpanOptions": [{"option": "L", "quantity": 2}, {"option": "2XL", "quantity": 3}],
            "shipments": {"TEST": {"photos": ["a", "b", "c", "d", "e"]}},
        }
        evidence = {"unit": "EA", "originPhoto": 5, "options": [
            {"option": "L", "quantity": 1, "photo": 1, "visible": False},
            {"option": "2XL", "quantity": 4, "photo": [2, 3, 4]},
        ]}
        record_direct_review(details, evidence)
        result = details["review"]
        self.assertEqual((result["status"], result["quantityStatus"], result["receiptQuantity"]), ("hold", "different", 5))
        self.assertNotEqual(result["memoStatus"], "manual")
        self.assertEqual(result["optionChecks"], [
            {"receivedQuantity": 1, "visible": False, "photos": [1]},
            {"receivedQuantity": 4, "visible": True, "photos": [2, 3, 4]},
        ])
        evidence["options"][1]["photo"] = [2, 6]
        with self.assertRaises(DataError):
            record_direct_review(details, evidence)

    def test_existing_direct_memo_hold_uses_its_verified_option_counts(self):
        from .models import ReceivingInspection
        from .receiving import current_review

        saved = {"status": "hold", "source": "direct", "memoStatus": "manual", "quantityStatus": "matched", "receiptQuantity": 3,
                 "optionStatus": "confirmed", "originStatus": "confirmed",
                 "optionChecks": [{"receivedQuantity": 1, "visible": True, "photos": [1]},
                                  {"receivedQuantity": 2, "visible": True, "photos": [2]}]}
        for i, note in enumerate(("数量检查 按颜色 规格 需要分类 详细检查", "数量检查 拿出5个 详细检查"), 3):
            with self.subTest(note=note):
                base = initial_review({"orderQuantity": 3, "adminMemo": note})
                inspection = ReceivingInspection.objects.create(order_id=f"20990101{i:04}", order_version="b" * 64,
                                                                 evidence_version="a" * 64, result=saved)
                self.assertEqual(current_review(base, inspection, "b" * 64, "c" * 64)["status"], base["status"])
                self.assertEqual(current_review(base, inspection, "b" * 64, "a" * 64)["status"], "normal")
                inspection.refresh_from_db()
                self.assertEqual((inspection.result["status"], inspection.shipping_state), ("normal", ""))

    @patch.dict("os.environ", {"RECEIVING_ALLOWED_NETWORKS": "127.0.0.1/32", "RECEIVING_CHROME_TOKEN": ""})
    def test_server_approval_submits_the_exact_order_once_and_checks_waiting(self):
        from .models import ReceivingInspection
        from .receiving import order_version, public_review

        number = "209901010001"
        fields = {"ORD_SEQ": "73", "WAY_CD": "1", "mixtype": "N"}
        row = {"id": number, "seq": "73", "orderQuantity": 2, "registeredQuantity": 2,
               "shippingFields": fields, "url": "https://www.jungpan.com/Admin/1688/Order_L.asp"}
        version = order_version(row)
        revision = "a" * 64
        unrelated = ReceivingInspection.objects.create(order_id="209901010099", order_version=version, evidence_version=revision,
                                                        shipping_state="queued", result={"status": "normal"})
        check = ReceivingInspection.objects.create(order_id=number, order_version=version, evidence_version=revision,
                                                   result={"status": "normal", "receiptQuantity": 2, "source": "direct"})
        shared = public_review(check, version)
        self.assertEqual(shared["receiptQuantity"], 2)
        self.assertIsNone(public_review(check, order_version({**row, "managerMemo": "바코드 부착"})))
        path = f"/receiving/api/orders/{number}/approve/"
        with patch("ledger.receiving.Jungpan") as connection, patch("ledger.receiving.scoped_orders") as read, patch(
            "ledger.receiving.order_details", return_value={"_evidence": revision, "purchaseOptions": [],
                                                             "jungpanOptions": [{"option": "A"}], "review": {"canReview": True}}
        ):
            upstream = connection.return_value.__enter__.return_value
            upstream.client.post.return_value.json.return_value = {"status": "200"}
            def approve(revision):
                return self.client.post(path, {"revision": revision}, content_type="application/json")

            self.assertEqual(approve("b" * 64).status_code, 409)
            read.assert_not_called()
            read.side_effect = [[], [row], []]
            self.assertEqual(approve(revision).json()["state"], "uncertain")
            upstream.client.post.assert_called_once()
            self.assertEqual(upstream.client.post.call_args.kwargs["data"], {**fields, "sKind": "Y"})
            unrelated.refresh_from_db()
            self.assertEqual(unrelated.shipping_state, "queued")
            self.assertEqual(self.client.get(path).json()["state"], "uncertain")
            read.side_effect = [[], [row]]
            self.assertEqual(self.client.post(path, {"revision": revision, "verifyOnly": True},
                                              content_type="application/json").json()["state"], "failed")
            read.side_effect = [[row]]
            self.assertEqual(self.client.post(path, {"revision": revision, "verifyOnly": True},
                                              content_type="application/json").json()["state"], "sent")
            self.assertEqual(approve(revision).json()["state"], "sent")
            upstream.client.post.assert_called_once()

    @patch.dict("os.environ", {"RECEIVING_ALLOWED_NETWORKS": "127.0.0.1/32", "RECEIVING_CHROME_TOKEN": "a" * 48})
    def test_browser_job_is_not_issued_after_order_evidence_changes(self):
        from .models import ReceivingInspection
        number = "209901010002"
        row = {"id": number, "seq": "73"}
        check = ReceivingInspection.objects.create(order_id=number, order_version="b" * 64, evidence_version="a" * 64,
                                                   shipping_state="queued", result={"status": "normal"})
        with patch("ledger.receiving.Jungpan"), patch("ledger.receiving.scoped_orders", side_effect=[[], [row]]), patch(
            "ledger.receiving.order_details", return_value={"_evidence": "changed", "purchaseOptions": [{}],
                                                             "review": {"canReview": True}}
        ):
            result = self.client.post("/receiving/api/chrome/", {"action": "claim"}, content_type="application/json",
                                      HTTP_AUTHORIZATION="Bearer " + "a" * 48).json()
        self.assertIsNone(result["job"])
        check.refresh_from_db()
        self.assertEqual(check.shipping_state, "changed")

    @patch.dict("os.environ", {"RECEIVING_ALLOWED_NETWORKS": "127.0.0.1/32"})
    def test_shipping_retries_only_sourcinglife_after_jungpan_has_confirmed(self):
        from .models import ReceivingInspection

        number, purchase, revision = "209901010005", "3300000000000000001", "a" * 64
        photo = "https://www.jungpan.com/Admin/1688/Shoot_v.asp?sOrdSeq=73&sOrdNo=&sFrgIvcNo=TRACK73"
        row = {"id": number, "seq": "73", "sourcingLinked": True,
               "shippingFields": {"ORD_SEQ": "73", "WAY_CD": "1", "mixtype": "N"},
               "url": "https://www.jungpan.com/Admin/1688/Order_L.asp"}
        details = {"_evidence": revision, "review": {"canReview": True}, "purchaseOptions": [{}],
                   "products": [{"order1688": purchase, "tracking": "TRACK73", "hasPhotos": True}],
                   "shipments": {"TRACK73": {"url": photo}}}
        ReceivingInspection.objects.create(order_id=number, order_version="b" * 64, evidence_version=revision,
                                           result={"status": "normal"})
        path = f"/receiving/api/orders/{number}/approve/"
        with patch("ledger.receiving.Jungpan") as connection, patch(
                "ledger.receiving.scoped_orders", side_effect=[[], [row], [row], [], [row]]), patch(
                "ledger.receiving.order_details", return_value=details), patch(
                "ledger.receiving.sourcinglife.prepare_shipping", side_effect=[DataError("링크 확인 실패"), "출고준비"]) as sync:
            post = connection.return_value.__enter__.return_value.client.post
            first = self.client.post(path, {"revision": revision}, content_type="application/json").json()
            self.assertEqual(first["state"], "sync_pending")
            self.assertEqual(first["shippingResult"], {"jungpanStatus": "출고대기", "order1688Numbers": [purchase]})
            self.assertEqual(self.client.get(path).json()["state"], "sync_pending")
            rows = self.client.get("/receiving/api/orders/").json()["orders"]
            self.assertEqual([(entry["id"], entry["review"]["shippingState"]) for entry in rows], [(number, "sync_pending")])
            retry = self.client.post(path, {"revision": revision, "syncOnly": True}, content_type="application/json")
            self.assertEqual(retry.json()["state"], "sent")
            confirmation = {**first["shippingResult"], "sourcingStatus": "출고준비"}
            self.assertEqual(retry.json()["shippingResult"], confirmation)
            self.assertEqual(self.client.get(path).json()["shippingResult"], confirmation)
            post.assert_called_once()
            self.assertEqual(sync.call_args_list[0].args, (purchase, photo))
            self.assertEqual(sync.call_args_list[1].args, (purchase, photo))

    @patch.dict("os.environ", {"RECEIVING_ALLOWED_NETWORKS": "127.0.0.1/32", "RECEIVING_CHROME_TOKEN": ""})
    def test_force_approval_requires_the_current_order_without_a_normal_review(self):
        from .models import ReceivingInspection

        revision, version = "a" * 64, "b" * 64
        number = "209901010003"
        row = {"id": number, "seq": "73", "shippingFields": {"ORD_SEQ": "73", "WAY_CD": "1", "mixtype": "N"},
               "url": "https://www.jungpan.com/Admin/1688/Order_L.asp"}
        current = {"_order": version, "_evidence": revision, "review": initial_review({"orderQuantity": 5})}
        current["review"].update(status="hold", canReview=False)
        path = f"/receiving/api/orders/{number}/approve/"
        with patch("ledger.receiving.load_order", return_value=current), patch("ledger.receiving.Jungpan") as connection, patch(
                "ledger.receiving.scoped_orders", side_effect=[[], [row], [], [row], [row]]), patch(
                "ledger.receiving.order_details", side_effect=[{**current, "_evidence": "c" * 64}, current]):
            post = connection.return_value.__enter__.return_value.client.post
            self.assertEqual(self.client.post(path, {"revision": version}, content_type="application/json").status_code, 409)
            self.assertEqual(self.client.post(path, {"revision": revision, "force": True},
                                              content_type="application/json").status_code, 409)
            force = {"revision": version, "force": True}
            response = self.client.post(path, force, content_type="application/json")
            self.assertEqual((response.status_code, response.json()["state"], response.json()["revision"]),
                             (200, "changed", revision))
            post.assert_not_called()
            response = self.client.post(path, force, content_type="application/json")
            self.assertEqual(response.json()["state"], "sent")
            self.assertEqual(post.call_args.kwargs["data"], {**row["shippingFields"], "sKind": "Y"})
            self.assertEqual(self.client.post(path, force, content_type="application/json").json()["state"], "sent")
            post.assert_called_once()
            inspection = ReceivingInspection.objects.get(pk=number)
            self.assertEqual(inspection.result["status"], "hold")
            ReceivingInspection.objects.filter(pk=number).update(shipping_state="uncertain")
            response = self.client.post(path, force, content_type="application/json")
            self.assertEqual(response.json()["state"], "uncertain")
            self.assertEqual(ReceivingInspection.objects.get(pk=number).shipping_state, "uncertain")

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

    def test_photo_analysis_uses_verified_registered_options_without_1688_credentials(self):
        from .receiving import order_details

        row = {"id": "209901010001", "seq": "73", "orderQuantity": 3, "registeredQuantity": 3,
               "managerMemo": "", "adminMemo": "数量检查 确认有无破损 脏污"}
        products = [{"order1688": "9000000000000000003", "tracking": "TRACK", "quantity": "3", "hasPhotos": True}]
        options = [{"option": "회색 · M", "quantity": 3, "reference": ""}]
        photos = ["photo1", "photo2"]
        evidence = {"options": [{"index": 1, "quantity": 3, "complete": True, "quantityPhotos": [1],
                                 "visible": True, "photos": [1]}], "origin": {"text": "Made in China", "photos": [2]},
                    "condition": {"ok": True, "photos": [1]}, "specialReview": False}
        with (
            patch("ledger.receiving.purchase_credentials", return_value=None),
            patch("ledger.receiving.parse_products", return_value=products),
            patch("ledger.receiving.parse_registered_options", return_value=options) as registered,
            patch("ledger.receiving.parse_photos", return_value=photos),
            patch("ledger.receiving.photo_inputs", return_value=photos),
            patch("ledger.receiving.analyze_photos", return_value=evidence) as analyze,
        ):
            detail = order_details(MagicMock(), row, analyze=True)
            self.assertEqual(detail["purchaseOptions"], [])
            self.assertEqual((detail["review"]["status"], detail["review"]["source"], detail["review"]["receiptQuantity"]),
                             ("normal", "jungpan", 3))
            analyze.assert_called_once_with(options, photos, ["quantity", "condition"])
            registered.return_value = [{**options[0], "quantity": 4}]
            detail = order_details(MagicMock(), row, analyze=True)
            self.assertEqual((detail["review"]["status"], detail["review"]["canInspectPhotos"]), ("hold", False))
            analyze.assert_called_once()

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
        ), patch(
            "ledger.receiving.load_order", return_value={"review": {"status": "normal", "receiptQuantity": 4},
                                                         "_order": "r" * 64, "_evidence": "e" * 64}
        ) as load:
            result = client.post(path, HTTP_X_CSRFTOKEN=token, **office)
        self.assertEqual(result.json()["review"]["receiptQuantity"], 4)
        self.assertIsNotNone(result.json()["review"]["reviewedAt"])
        self.assertNotIn("_order", result.json())
        load.assert_called_once_with("202612070001", analyze=True)
