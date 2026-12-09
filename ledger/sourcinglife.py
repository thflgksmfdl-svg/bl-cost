import json
import os
import re
from time import monotonic
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup
from django.core.cache import cache

from .domain import DataError

BASE = "https://sellochomes.co.kr"
ADMIN = "/sourcinglife-legacy/sourcinglife_adm"
SAVE_ORDER = f"{ADMIN}/ajax/ajax.order.php"
TARGET_STATUS = "출고준비"
LATER_STATUSES = {"출고완료", "국내입고", "최종완료"}


def configured():
    return bool(os.getenv("SOURCINGLIFE_ADMIN_ID") and os.getenv("SOURCINGLIFE_ADMIN_PASSWORD"))


def login(client):
    client.get(f"{ADMIN}/login/").raise_for_status()
    response = client.post(f"{ADMIN}/login/login_check.php", data={
        "mb_id": os.environ["SOURCINGLIFE_ADMIN_ID"],
        "mb_password": os.environ["SOURCINGLIFE_ADMIN_PASSWORD"],
    }, headers={"Origin": BASE, "Referer": f"{BASE}{ADMIN}/login/"})
    if response.is_error:
        response.raise_for_status()


def order_rows(client, number, *, timeout):
    response = client.get(f"{ADMIN}/ajax/ajax.alibaba.php", timeout=timeout, params={
        "call": "getAliOrders", "include_items": "0", "page": "1", "pageSize": "10",
        "search_type": "order_id", "search_keyword": number,
    })
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not payload.get("success") or not isinstance(payload.get("result"), list):
        raise ValueError
    return [row for row in payload["result"] if isinstance(row, dict) and row.get("order_id") == number]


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
            login(client)
            for number in pending:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                matches = {
                    row["fake_order_id"] for row in order_rows(client, number, timeout=min(4, remaining))
                    if isinstance(row.get("fake_order_id"), str)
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


def photo_identity(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return None
    if (parsed.scheme, parsed.netloc, parsed.path) != ("https", "www.jungpan.com", "/Admin/1688/Shoot_v.asp"):
        return None
    query = parse_qs(parsed.query)
    seq, tracking = query.get("sOrdSeq", []), query.get("sFrgIvcNo", [])
    if len(seq) == len(tracking) == 1 and re.fullmatch(r"[0-9]+", seq[0]) and re.fullmatch(r"[0-9A-Za-z_-]+", tracking[0]):
        return seq[0], tracking[0]
    return None


def dispatch_order(client, number):
    rows = order_rows(client, number, timeout=8)
    if len(rows) != 1 or rows[0].get("od_b_type") != "DIRECT":
        raise DataError("일치하는 소싱라이프 직접수령 주문 한 건을 찾지 못했습니다.")
    row = rows[0]
    if row.get("od_status") not in {"결제완료", "입고대기", "입고완료", "작업완료", TARGET_STATUS, *LATER_STATUSES}:
        raise DataError("소싱라이프의 현재 주문 상태를 확인해 주세요.")
    return row


def dispatch_form(html, number):
    form = BeautifulSoup(html, "html.parser").select_one("#frmorderform")
    error = "소싱라이프에서 이 주문의 출고준비 입력 항목을 확인하지 못했습니다."
    if not form or not form.select_one(f'button[name="ct_status"][value="{TARGET_STATUS}"]:not([disabled])'):
        raise DataError(error)
    data = {"call": "order_cart_update", "ct_status": TARGET_STATUS}
    for name in ("order_id", "mb_id", "od_email", "pg_cancel", "item_cnt"):
        control = form.find("input", attrs={"name": name})
        if control is None:
            raise DataError(error)
        data[name] = control.get("value", "")
    if data["order_id"] != number:
        raise DataError(error)
    for element in form.select("input[name]:not([disabled])"):
        match = re.fullmatch(r"(ct_chk|ct_id|ct_qty|io_price|alibaba_order_id)\[([0-9]+)\]", element["name"])
        if not match:
            continue
        group, index = match.groups()
        fields = data.setdefault(group, {})
        if index in fields:
            raise DataError(error)
        fields[index] = element.get("value", "")
    item_ids, sources = data.get("ct_id", {}), data.get("alibaba_order_id", {})
    if (not item_ids or item_ids.keys() != data.get("ct_chk", {}).keys()
            or set(sources.values()) != {number} or not sources.keys() <= item_ids.keys()):
        raise DataError(error)
    selected = [control.get("value", "on") for control in form.select('input[name="it_sel[]"]:not([disabled])')]
    if selected:
        data["it_sel"] = selected
    return data


def prepare_shipping(number, photo_url):
    if not configured():
        raise DataError("소싱라이프 관리자 연결 설정을 확인해 주세요.")
    planned_photo = photo_identity(photo_url)
    if not re.fullmatch(r"[0-9]{10,24}", number) or not planned_photo:
        raise DataError("1688 주문번호와 중판 실사 링크를 확인해 주세요.")
    detail_path = f"{ADMIN}/menu/?call=alibaba_order&order_id={number}&direct=1"
    headers = {"Origin": BASE, "Referer": BASE + detail_path}
    try:
        with httpx.Client(base_url=BASE, follow_redirects=False, timeout=8, trust_env=False) as client:
            login(client)
            row = dispatch_order(client, number)
            if photo_identity(row.get("product_photo_link")) != planned_photo:
                if row["od_status"] in LATER_STATUSES or row.get("product_photo_link"):
                    raise DataError("소싱라이프의 기존 실사 링크와 출고 상태를 직접 확인해 주세요.")
                raw = row.get("rocket_info_json") or {}
                rocket = json.loads(raw) if isinstance(raw, str) else raw
                if not isinstance(rocket, dict):
                    raise DataError("소싱라이프의 기존 실사 정보를 확인하지 못했습니다.")
                if rocket.get("product_photo_link") and photo_identity(rocket["product_photo_link"]) != planned_photo:
                    raise DataError("소싱라이프에 다른 실사 링크가 저장돼 있습니다.")
                if row["od_status"] == TARGET_STATUS and rocket.get("bl_num"):
                    raise DataError("BL이 등록된 소싱라이프 주문의 실사 링크를 직접 확인해 주세요.")
                rocket["product_photo_link"] = photo_url
                client.post(SAVE_ORDER, headers=headers, data={
                    "call": "rocket_save", "order_id": number,
                    f"rocket_info_json[{number}]": json.dumps(rocket, ensure_ascii=False),
                }).raise_for_status()
                row = dispatch_order(client, number)
                if photo_identity(row.get("product_photo_link")) != planned_photo:
                    raise DataError("소싱라이프에 실사 링크가 저장됐는지 확인하지 못했습니다.")
            if row["od_status"] not in {TARGET_STATUS, *LATER_STATUSES}:
                detail = client.get(detail_path)
                detail.raise_for_status()
                client.post(SAVE_ORDER, headers=headers, json=dispatch_form(detail.text, number)).raise_for_status()
                row = dispatch_order(client, number)
                if row["od_status"] != TARGET_STATUS or photo_identity(row.get("product_photo_link")) != planned_photo:
                    raise DataError("소싱라이프에서 실사 링크와 출고준비 상태를 확인하지 못했습니다.")
            return row["od_status"]
    except (KeyError, ValueError, httpx.HTTPError):
        raise DataError("소싱라이프 연동 응답을 확인하지 못했습니다.") from None
