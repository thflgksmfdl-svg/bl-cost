import json
import os
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from .sourcinglife import lookup


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                                      "LOCATION": "sourcinglife-test"}})
class SourcingLifeTests(SimpleTestCase):
    def test_authenticated_lookup_uses_exact_matches_and_reuses_confirmed_results(self):
        unique, duplicate, missing = ("330000000000000000" + ending for ending in "123")
        sourcing_number = "20261119000000001"
        real_client = httpx.Client
        cache.clear()

        def respond(request):
            if request.url.path.endswith("/login/"):
                return httpx.Response(200, headers={"set-cookie": "start=test; Path=/"})
            if request.method == "POST":
                self.assertTrue(request.url.path.endswith("/login/login_check.php"))
                self.assertEqual(request.headers["cookie"], "start=test")
                return httpx.Response(302, headers={"set-cookie": "session=test; Path=/"})
            self.assertIn("session=test", request.headers["cookie"])
            self.assertEqual(request.url.params["search_type"], "order_id")
            number = request.url.params["search_keyword"]
            rows = [{"order_id": "3300000000000000009", "fake_order_id": "20261119000000009"}]
            if number != missing:
                rows.append({"order_id": number, "fake_order_id": sourcing_number})
            else:
                rows.append({"order_id": number, "fake_order_id": "0"})
            if number == duplicate:
                rows.append({"order_id": number, "fake_order_id": "20261119000000002"})
            return httpx.Response(200, json={"success": True, "result": rows})

        def mock_client(**options):
            return real_client(transport=httpx.MockTransport(respond), **options)

        with patch.dict(os.environ, SOURCINGLIFE_ADMIN_ID="test", SOURCINGLIFE_ADMIN_PASSWORD="test"), \
             patch("ledger.sourcinglife.httpx.Client", side_effect=mock_client) as client:
            expected = {unique: sourcing_number, duplicate: "", missing: ""}
            self.assertEqual(lookup([unique, duplicate, missing]), expected)
            self.assertEqual(lookup([unique, duplicate, missing]), expected)
            client.assert_called_once()

    def test_dispatch_saves_and_verifies_the_photo_before_preparing_shipping(self):
        from .sourcinglife import prepare_shipping

        number = "3300000000000000001"
        photo = "https://www.jungpan.com/Admin/1688/Shoot_v.asp?sOrdSeq=73&sOrdNo=&sFrgIvcNo=TRACK73"
        rocket = {"bl_num": "TEST", "product_photo_link": ""}
        status = "입고대기"
        actions = []
        form = f"""
        <form id="frmorderform">
          <input name="order_id" value="{number}"><input name="mb_id" value="test">
          <input name="od_email" value="test@example.invalid"><input name="pg_cancel" value="0">
          <input name="item_cnt" value="2"><input name="it_sel[]" type="checkbox">
          <input name="ct_chk[0]" type="checkbox" value="0"><input name="ct_id[0]" value="10">
          <input name="ct_chk[1]" type="checkbox" value="1"><input name="ct_id[1]" value="11">
          <input name="alibaba_order_id[0]" value="{number}">
          <button name="ct_status" value="출고준비">출고준비</button>
        </form>
        """

        def respond(request):
            nonlocal status
            if request.url.path.endswith("/login/"):
                return httpx.Response(200)
            if request.url.path.endswith("/login/login_check.php"):
                return httpx.Response(302)
            if request.url.path.endswith("/ajax.alibaba.php"):
                self.assertEqual(request.url.params["search_keyword"], number)
                return httpx.Response(200, json={"success": True, "result": [{
                    "order_id": number, "od_b_type": "DIRECT", "od_status": status,
                    "pay_status": "결제완료", "product_photo_link": rocket["product_photo_link"],
                    "rocket_info_json": json.dumps(rocket),
                }]})
            if request.url.path.endswith("/menu/"):
                self.assertEqual(rocket["product_photo_link"], photo)
                self.assertEqual(request.url.params["order_id"], number)
                return httpx.Response(200, text=form)
            self.assertTrue(request.url.path.endswith("/ajax.order.php"))
            if request.headers["content-type"].startswith("application/json"):
                data = json.loads(request.content)
                self.assertEqual(rocket["product_photo_link"], photo)
                self.assertEqual((data["call"], data["order_id"], data["ct_status"]),
                                 ("order_cart_update", number, "출고준비"))
                self.assertEqual(data["ct_chk"], {"0": "0", "1": "1"})
                status = "출고준비"
                actions.append("status")
            else:
                fields = parse_qs(request.content.decode())
                self.assertEqual(fields["call"], ["rocket_save"])
                self.assertEqual(fields["order_id"], [number])
                update = json.loads(fields[f"rocket_info_json[{number}]"][0])
                self.assertEqual(update, {**rocket, "product_photo_link": photo})
                rocket.update(update)
                status = "입고완료"
                actions.append("photo")
            return httpx.Response(200, json={"success": True})

        real_client = httpx.Client
        def mock_client(**options):
            return real_client(transport=httpx.MockTransport(respond), **options)

        with (
            patch.dict(os.environ, SOURCINGLIFE_ADMIN_ID="test", SOURCINGLIFE_ADMIN_PASSWORD="test"),
            patch("ledger.sourcinglife.httpx.Client", side_effect=mock_client),
        ):
            self.assertEqual(prepare_shipping(number, photo), "출고준비")
            self.assertEqual(prepare_shipping(number, photo), "출고준비")
            status = "출고완료"
            self.assertEqual(prepare_shipping(number, photo), "출고완료")
            self.assertEqual(actions, ["photo", "status"])
