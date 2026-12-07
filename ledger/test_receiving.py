from unittest.mock import patch

from django.test import TestCase, override_settings

from .domain import DataError
from .receiving import parse_orders, parse_products, parse_photos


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
        page = form + '<table id="orderTable">' + row + '</table>'
        found = parse_orders(page)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["recipient"], "박검수")
        self.assertEqual(found[0]["managerMemo"], "검정")
        self.assertEqual(found[0]["adminMemo"], "입고 요청")
        self.assertEqual(parse_orders(page, "202612070002"), [])
        with self.assertRaises(DataError):
            parse_orders(page.replace('value="N"', 'value="Y"'))

    def test_original_reference_and_tracking_scoped_photos(self):
        url = "https://cbu01.alicdn.com/example.jpg"
        row = f"""<table><tr><td><input name="chkPRO"></td><td><a href="{url}"><img src="{url}"></a></td>
        <td>방석<br>검정</td><td></td><td><input name="sOrdValue" value="9000000000000000003">
        <input name="frgValue" value="TRACK123"><button>실사보기</button></td>
        <td></td><td></td><td></td><td>2</td></tr></table>"""
        product = parse_products(row)[0]
        self.assertEqual(product["reference"], url)
        self.assertEqual(product["option"], "검정")
        self.assertEqual(product["order1688"], "9000000000000000003")
        photo = """<table><tr><td>트래킹번호: TRACK123</td></tr>
        <tr><td><img src="/UpFile/OrdFrgImg/photo0.jpg"></td></tr>
        <tr><td><img src="/UpFile/OrdFrgImg/photo1.jpg"></td></tr>
        <tr><td><img src="https://unrelated.invalid/UpFile/OrdFrgImg/photo2.jpg"></td></tr>
        <tr><td>트래킹번호: TRACK234</td></tr><tr><td><img src="/UpFile/OrdFrgImg/photo3.jpg"></td></tr></table>"""
        self.assertEqual(parse_photos(photo, "TRACK123"),
                         ["https://www.jungpan.com/UpFile/OrdFrgImg/photo1.jpg"])
