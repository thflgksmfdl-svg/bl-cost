import os
import re
from time import monotonic

import httpx
from django.core.cache import cache

from .domain import DataError

BASE = "https://sellochomes.co.kr"
ADMIN = "/sourcinglife-legacy/sourcinglife_adm"


def configured():
    return bool(os.getenv("SOURCINGLIFE_ADMIN_ID") and os.getenv("SOURCINGLIFE_ADMIN_PASSWORD"))


def lookup(shop_orders):
    keys = {number: f"sourcinglife-order:{number}" for number in shop_orders if re.fullmatch(r"[0-9]{10,24}", number)}
    cached = cache.get_many(keys.values())
    numbers = {number: cached[key] for number, key in keys.items() if key in cached}
    pending = [number for number in keys if number not in numbers]
    if not pending or cache.get("sourcinglife-unavailable"):
        return numbers

    found = {}
    deadline = monotonic() + 12
    try:
        with httpx.Client(base_url=BASE, follow_redirects=False, timeout=4, trust_env=False) as client:
            client.get(f"{ADMIN}/login/").raise_for_status()
            login = client.post(f"{ADMIN}/login/login_check.php", data={
                "mb_id": os.environ["SOURCINGLIFE_ADMIN_ID"],
                "mb_password": os.environ["SOURCINGLIFE_ADMIN_PASSWORD"],
            }, headers={"Origin": BASE, "Referer": f"{BASE}{ADMIN}/login/"})
            if login.is_error:
                login.raise_for_status()
            for number in pending:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                response = client.get(f"{ADMIN}/ajax/ajax.alibaba.php", timeout=min(4, remaining), params={
                    "call": "getAliOrders", "include_items": "0", "page": "1", "pageSize": "10",
                    "search_type": "order_id", "search_keyword": number,
                })
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not payload.get("success") or not isinstance(payload.get("result"), list):
                    raise ValueError
                matches = {
                    row["fake_order_id"] for row in payload["result"]
                    if isinstance(row, dict) and row.get("order_id") == number
                    and isinstance(row.get("fake_order_id"), str)
                    and re.fullmatch(r"[1-9][0-9]{9,23}", row["fake_order_id"])
                }
                found[number] = matches.pop() if len(matches) == 1 else ""
    except (KeyError, ValueError, httpx.HTTPError):
        if not found:
            cache.set("sourcinglife-unavailable", True, 45)
            if not numbers:
                raise DataError("소싱라이프 주문번호를 조회하지 못했습니다.") from None
    cache.set_many({keys[number]: value for number, value in found.items()}, 300)
    return {**numbers, **found}
