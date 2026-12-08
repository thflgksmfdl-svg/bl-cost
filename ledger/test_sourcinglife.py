import os
from unittest.mock import patch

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
