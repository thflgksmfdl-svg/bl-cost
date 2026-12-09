import base64
import hmac
import json
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from ipaddress import ip_address, ip_network
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import sourcinglife
from .domain import DataError, fingerprint
from .jungpan import BASE, LIST, Jungpan, soup
from .models import ReceivingInspection
from .receiving_review import analyze_photos, assessed_review, count, initial_review, vision_available

FILTER = {"shStatusCd": "6", "shSendType": "N", "shWareTypeCd": "1", "shPageSize": "500",
          "shBeginDay": "2020-01-01", "shEndDay": "2099-12-31"}
ALIBABA_IMAGES = {"cbu01.alicdn.com", "cbu02.alicdn.com", "img.alicdn.com"}
PRODUCT_PATH = "/Admin/1688/Order_Pro_V_Data.asp"
SEND_PATH = "/Admin/1688/action/Order_Send_M.asp"
SEND_HANDLER = re.compile(
    r"""fncSend_M\(\s*(?P<quote>['"]?)(?P<seq>[0-9]+)(?P=quote)\s*,\s*(?P<way_quote>['"]?)1(?P=way_quote)\s*,"""
    r"""\s*(?P<mix_quote>['"])(?P<mix>[YN])(?P=mix_quote)\s*,\s*(?P<kind_quote>['"])[RY](?P=kind_quote)\s*\)\s*;?"""
)
CHROME_WAIT = timedelta(seconds=60)
CHROME_LEASE = timedelta(minutes=2)


def field(row, name):
    element = row.select_one(f'[name="{name}"]') if row else None
    if element and element.name == "select":
        element = element.select_one("option[selected]") or element.select_one("option")
    return element.get("value", element.get_text()).strip() if element else ""


def parse_orders(html, order_id=None, *, send_type="N"):
    doc = soup(html)
    form = doc.select_one('form[name="frmSearch"]')
    if field(form, "shSendType") != send_type or any(field(form, key) != FILTER[key] for key in ("shStatusCd", "shWareTypeCd")):
        raise DataError("중판 입고완료 · 지정 배송지 조건을 확인하지 못했습니다.")
    # shortcut: one upstream page covers up to 500 orders, add paging if the warehouse exceeds it
    if doc.select_one(".pagination .next:not(.disabled)"):
        raise DataError("조회할 입고 주문이 한 페이지를 넘었습니다. 관리자에게 문의해 주세요.")
    table = doc.select_one("#orderTable")
    if not table:
        raise DataError("중판 입고 목록을 찾지 못했습니다.")
    headers = table.select("thead th")
    qty_index = next((i for i, th in enumerate(headers)
                      if "".join(th.get_text().split()).startswith("수량/실제수량")), None)
    orders = []
    seen = set()
    for row in table.select("tr.TopLine"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 8 or not cells[1].span:
            raise DataError("중판 입고 목록 형식이 변경되었습니다.")
        number = cells[1].span.get_text(strip=True)
        seq = field(row, "chkORD_SEQ")
        shipping = cells[4].find("p")
        if not shipping or not "".join(shipping.get_text().split()).startswith("지정배송지"):
            continue
        if not re.fullmatch(r"\d{12}", number) or not seq.isdecimal():
            raise DataError("중판 주문번호를 확인하지 못했습니다.")
        if order_id and number != order_id:
            continue
        if number in seen:
            raise DataError("중판 주문 목록에 중복이 있습니다. 다시 조회해 주세요.")
        seen.add(number)
        memo = row.find_next_sibling("tr")
        admin_memo = field(memo, "AdmMemo")
        if send_type == "N" and re.search(r"条\s*码", admin_memo):
            continue
        recipient = " ".join(" ".join(t.strip() for t in cells[4].find_all(string=True, recursive=False)).split())
        quantities = next(cells[qty_index].stripped_strings, "").split("/") if qty_index is not None and qty_index < len(cells) else []
        ordered, registered = [count(n) for n in quantities] if len(quantities) == 2 else (None, None)
        member = row.select_one("span.en10")
        shipping_fields = None
        if order_id and send_type == "N":
            controls = table.select(f'button.btnSend_{seq}[onclick]:not([disabled])')
            handler = SEND_HANDLER.fullmatch(controls[0]["onclick"].strip()) if len(controls) == 1 else None
            if handler and handler["seq"] == seq:
                shipping_fields = {"ORD_SEQ": seq, "WAY_CD": "1", "mixtype": handler["mix"]}
        orders.append({
            "id": number, "seq": seq, "recipient": recipient,
            "managerMemo": field(memo, "MgrMemo"), "adminMemo": admin_memo,
            "warehouseMemo": field(memo, "WareErrMemo"),
            "memosAvailable": bool(memo and memo.select_one('[name="MgrMemo"]') and memo.select_one('[name="AdmMemo"]')),
            "grouped": "묶인주문" in "".join(cells[2].get_text().split()),
            "orderQuantity": ordered, "registeredQuantity": registered,
            "sourcingLinked": bool(member and member.get_text(strip=True) == "6788"),
            "shippingFields": shipping_fields,
            "url": BASE + LIST + "&" + urlencode({**FILTER, "shOrdNo": number}),
        })
    return orders


def scoped_orders(upstream, number=None, *, send_type="N"):
    params = {**FILTER, "shSendType": send_type}
    if number:
        params["shOrdNo"] = number
    return parse_orders(upstream.request("GET", LIST + "&" + urlencode(params)), number, send_type=send_type)


def image_url(value, hosts, path_prefix="/"):
    if not value:
        return ""
    url = urljoin(BASE, value)
    try:
        parts = urlsplit(url)
        if (parts.scheme in ("https", "http") and parts.netloc in hosts
                and parts.path.startswith(path_prefix)):
            return parts._replace(scheme="https", fragment="").geturl()
    except ValueError:
        pass
    return ""


def purchase_credentials():
    key, secret, token = (os.getenv(name, "").strip() for name in
                          ("ALIBABA_1688_APP_KEY", "ALIBABA_1688_APP_SECRET", "ALIBABA_1688_MAIN_ACCESS_TOKEN"))
    return (key, secret, token) if re.fullmatch(r"[0-9]+", key) and secret and token else None


def purchase_options(number, credentials):
    key, secret, token = credentials
    path = "param2/1/com.alibaba.trade/alibaba.trade.get.buyerView/" + key
    payload = {"access_token": token, "webSite": "1688", "orderId": number}
    message = path + "".join(name + value for name, value in sorted(payload.items()))
    signature = hmac.digest(secret.encode(), message.encode(), "sha1").hex().upper()
    try:
        response = httpx.post("https://gw.open.1688.com/openapi/" + path, data=payload,
                              params={"_aop_signature": signature}, timeout=12)
        response.raise_for_status()
        result = response.json()
        order = result.get("result", result)
        if result.get("success") is False or str(order["baseInfo"]["idOfStr"]) != number:
            return []
        options = []
        for item in order["productItems"]:
            quantity = count(re.sub(r"\.0+$", "", str(item.get("quantity"))))
            option = " / ".join(sku["value"] for sku in item.get("skuInfos") or [] if sku.get("value"))
            unit = item.get("unit")
            if not quantity or not isinstance(unit, str) or not unit.strip():
                return []
            images = item.get("productImgUrl") or []
            image = next((url for src in reversed(images) if (url := image_url(src, ALIBABA_IMAGES))), "")
            options.append({"option": (option or item.get("name") or "")[:300], "quantity": quantity,
                            "unit": unit.strip(), "reference": image})
        return options
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return []


def parse_products(html):
    products = []
    for element in soup(html).select('input[name="chkPRO"]'):
        row = element.find_parent("tr")
        cells = row.find_all("td", recursive=False) if row else []
        if len(cells) < 9:
            raise DataError("중판 상품 목록 형식이 변경되었습니다.")
        order1688 = field(row, "sOrdValue")
        tracking = field(row, "frgValue")
        image = row.select_one('img[src]')
        original = image.find_parent("a", href=True) if image else None
        reference = image_url(original["href"], ALIBABA_IMAGES) if original else ""
        if not reference and image:
            reference = image_url(image["src"], ALIBABA_IMAGES)
        products.append({
            "order1688": order1688 if re.fullmatch(r"\d{10,24}", order1688) else "",
            "tracking": tracking if re.fullmatch(r"[A-Z0-9-]+", tracking, re.I) else "",
            "option": cells[6].get_text(" · ", strip=True),
            "quantity": cells[8].get_text(" ", strip=True),
            "reference": reference,
            "hasPhotos": any(b.get_text(strip=True) == "실사보기" for b in row.select("button")),
        })
    return products


def parse_registered_options(html):
    options = []
    # Jungpan shows the purchase rows separately from the aggregate warehouse product row.
    for table in soup(html).select(".items-temp .itembox table"):
        rows = table.find_all("tr")
        columns = rows[0].find_all(["th", "td"], recursive=False) if rows else []
        if len(columns) != 8 or "색상" not in columns[6].get_text() or "수량" not in columns[7].get_text():
            continue
        for row in rows[1:]:
            cells = row.find_all("td", recursive=False)
            if len(cells) != 8:
                continue
            line = next(cells[7].stripped_strings, "")
            match = re.search(r"[*×]\s*([0-9][0-9,]*)\s*$", line)
            quantity = count(match[1]) if match else None
            if not quantity:
                return []
            image = cells[2].select_one("img[src]")
            options.append({"option": cells[6].get_text(" · ", strip=True), "quantity": quantity,
                            "reference": image_url(image["src"], ALIBABA_IMAGES) if image else ""})
    return sorted(options, key=lambda p: (p["option"], p["quantity"], p["reference"]))


def parse_photos(html, tracking):
    current = None
    urls = []
    for row in soup(html).select("tr"):
        heading = re.search(r"트래킹번호\s*:\s*([A-Z0-9-]+)", row.get_text(" ", strip=True), re.I)
        if heading:
            current = heading[1]
        if current != tracking:
            continue
        image = row.select_one("img[src]")
        url = image_url(image["src"], {"www.jungpan.com"}, "/UpFile/OrdFrgImg/") if image else ""
        if url and url not in urls:
            urls.append(url)
    return urls[1:]


def order_version(row):
    return fingerprint({key: row.get(key) for key in (
        "id", "seq", "recipient", "orderQuantity", "registeredQuantity", "managerMemo", "adminMemo",
        "warehouseMemo", "memosAvailable", "grouped",
    )})


def chrome_token():
    token = os.getenv("RECEIVING_CHROME_TOKEN", "").strip()
    return token if len(token) >= 32 else ""


def shipping_status(inspection):
    now = timezone.now()
    state, message = inspection.shipping_state, inspection.shipping_note
    if inspection.shipping_state == "queued" and inspection.updated_at < now - CHROME_WAIT:
        state, message = "failed", "이전 승인 요청이 만료됐습니다. 주문을 다시 선택해 승인해 주세요."
    elif inspection.shipping_state == "sending" and inspection.updated_at < now - CHROME_LEASE:
        state, message = "uncertain", "중판에서 전환 결과를 다시 확인해 주세요."
    elif inspection.shipping_state == "syncing" and inspection.updated_at < now - CHROME_LEASE:
        state, message = "sync_pending", "소싱라이프 연동 결과를 다시 확인해 주세요."
    status = {"state": state, "message": message, "revision": inspection.evidence_version}
    if state in {"sent", "sync_pending"} and inspection.result.get("shippingResult"):
        status["shippingResult"] = inspection.result["shippingResult"]
    return status


def public_review(inspection, version, evidence_version=None):
    if not inspection:
        return None
    if inspection.order_version != version or (evidence_version and inspection.evidence_version != evidence_version):
        return None
    shipping = shipping_status(inspection)
    record = {**inspection.result, "reviewedAt": inspection.reviewed_at.isoformat(),
              "revision": inspection.evidence_version, "shippingState": shipping["state"],
              "shippingNote": shipping["message"]}
    if record.pop("shippingOverride", False) and record.get("evidence") is None:
        record["reviewedAt"] = None
    if inspection.shipping_state == "changed":
        record.update(status="hold", reason=inspection.shipping_note, canReview=True, canInspectPhotos=True)
    elif inspection.shipping_state in {"sync_pending", "syncing"}:
        record.update(status="hold", canReview=False, canInspectPhotos=False)
    elif inspection.shipping_state == "sent":
        record.update(status="hold", reason="중판 입고 목록에 다시 표시됐습니다. 현재 출고 상태를 확인해 주세요.",
                      canReview=False, canInspectPhotos=False)
    return record


def current_review(row_review, inspection, version, evidence_version=None):
    shared = public_review(inspection, version, evidence_version)
    if shared:
        checks = shared.get("optionChecks") or []
        memo_checks = row_review.get("memoChecks", [])
        # A saved direct count can clear an old memo-only hold after the memo policy changes.
        if (row_review.get("memoReference") and row_review["canReview"] and not inspection.shipping_state
                and shared.get("source") == "direct" and shared.get("status") == "hold" and shared.get("memoStatus") == "manual"
                and shared.get("quantityStatus") == "matched" and shared.get("optionStatus") == "confirmed"
                and shared.get("originStatus") == "confirmed" and "condition" not in memo_checks
                and checks and all(check.get("visible") and type(check.get("receivedQuantity")) is int for check in checks)
                and sum(check["receivedQuantity"] for check in checks) == row_review["orderQuantity"] == shared.get("receiptQuantity")):
            result = {**inspection.result, "status": "normal", "memoStatus": "confirmed" if memo_checks else "none",
                      "memoChecks": memo_checks, "sortingMemo": row_review["sortingMemo"], "memoReference": True,
                      "reason": "수량, 옵션별 실물, 원산지 표기가 확인됐습니다."}
            if ReceivingInspection.objects.filter(pk=inspection.pk, shipping_state="", updated_at=inspection.updated_at).update(
                    result=result, updated_at=timezone.now()):
                shared.update(result)
        shared["memoReference"] = row_review.get("memoReference", False)
        shared["shippingAvailable"] = row_review.get("shippingAvailable", True)
        return shared
    if inspection and shipping_status(inspection)["state"] in {"queued", "sending", "uncertain", "sent", "sync_pending", "syncing"}:
        old = public_review(inspection, inspection.order_version)
        return {**row_review, "status": "hold", "canReview": False, "canInspectPhotos": False, "revision": old["revision"],
                "shippingState": old["shippingState"], "shippingNote": old["shippingNote"]}
    return row_review


def load_orders():
    with Jungpan() as upstream:
        upstream.login()
        orders = scoped_orders(upstream)
    counts = Counter(row["recipient"] for row in orders if row["recipient"])
    saved = ReceivingInspection.objects.in_bulk(row["id"] for row in orders)
    result = []
    for row in orders:
        version = order_version(row)
        result.append({"id": row["id"], "recipient": row["recipient"], "url": row["url"], "sameName": counts[row["recipient"]],
                       "orderVersion": version, "review": current_review(initial_review(row), saved.get(row["id"]), version)})
    pending = ReceivingInspection.objects.filter(shipping_state__in=("sync_pending", "syncing")).exclude(pk__in=saved)
    for inspection in pending.order_by("-updated_at"):
        number = inspection.pk
        result.append({"id": number, "recipient": "", "sameName": 0,
                       "url": BASE + LIST + "&" + urlencode({**FILTER, "shSendType": "Y", "shOrdNo": number}),
                       "review": public_review(inspection, inspection.order_version)})
    return result


def photo_state(upstream, row):
    key = "receiving-photos:" + order_version(row)
    status = cache.get(key)
    if status:
        return status
    try:
        products = parse_products(upstream.request("POST", PRODUCT_PATH, data={"ORD_SEQ": row["seq"]}))
    except DataError:
        return "unknown"
    if not products:
        return "unknown"
    status = "available" if any(p["hasPhotos"] for p in products) else "missing"
    cache.set(key, status, 45)
    return status


def photo_inputs(upstream, shipment):
    images = []
    remaining = 12_000_000
    for url in shipment["photos"]:
        try:
            with upstream.client.stream("GET", url, timeout=12, headers={"Referer": shipment["url"]}) as response:
                response.raise_for_status()
                kind = response.headers.get("content-type", "").split(";")[0].lower()
                if kind not in {"image/jpeg", "image/png", "image/webp"}:
                    raise DataError("입고 실사의 이미지 형식을 확인하지 못했습니다.")
                content = bytearray()
                for chunk in response.iter_bytes():
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise DataError("입고 실사 용량이 커서 사람 검수가 필요합니다.")
                    content.extend(chunk)
                if not content:
                    raise DataError("입고 실사를 불러오지 못했습니다.")
        except httpx.HTTPError:
            raise DataError("입고 실사를 불러오지 못했습니다. 중판 실사를 확인해 주세요.") from None
        images.append("data:" + kind + ";base64," + base64.b64encode(content).decode("ascii"))
    return images


def order_details(upstream, row, *, analyze=False):
    product_html = upstream.request("POST", PRODUCT_PATH, data={"ORD_SEQ": row["seq"]})
    products = parse_products(product_html)
    registered_options = parse_registered_options(product_html)
    shipments = {}
    for product in products:
        tracking = product["tracking"]
        if tracking and product["hasPhotos"] and tracking not in shipments:
            params = {"sOrdSeq": row["seq"], "sOrdNo": "", "sFrgIvcNo": tracking}
            path = "/Admin/1688/Shoot_v.asp?" + urlencode(params)
            shipments[tracking] = {"photos": parse_photos(upstream.request("GET", path), tracking), "url": BASE + path}
    photo_count = sum(len(shipment["photos"]) for shipment in shipments.values())
    review = initial_review(row, products, photo_count)
    credentials = purchase_credentials()
    purchase_ids = {p["order1688"] for p in products}
    purchase = purchase_options(next(iter(purchase_ids)), credentials) if (
        credentials and len(purchase_ids) == 1 and "" not in purchase_ids) else []
    units = {p["unit"] for p in purchase}
    ordered = sum(p["quantity"] for p in purchase) if len(units) == 1 else None
    if ordered is not None:
        review.update(orderQuantity=ordered, orderSource="1688 원본 기준", unit=next(iter(units)))
    options = purchase or registered_options
    if review["canInspectPhotos"] and (analyze or purchase):
        reason = ""
        if not options:
            reason = "1688 원본과 중판에서 검수 기준으로 쓸 주문 옵션을 확인하지 못했습니다."
        elif len(options) > 8 or (purchase and ordered is None):
            reason = "구매 옵션의 구성이나 수량 단위를 사람이 확인해야 합니다."
        elif purchase and ordered != row["orderQuantity"]:
            reason = "1688 원본 주문과 중판 주문의 수량이 다릅니다."
        elif not purchase:
            names = {option["option"] for option in options}
            if "" in names or len(names) != len(options) or sum(option["quantity"] for option in options) != row["orderQuantity"]:
                reason = "중판의 옵션 이름과 옵션별 주문수량을 확인해 주세요."
        if reason:
            review.update(status="hold", reason=reason, canReview=False, canInspectPhotos=False)
    if analyze and review["canInspectPhotos"]:
        shipment = next(iter(shipments.values()))
        evidence = analyze_photos(options, photo_inputs(upstream, shipment), review["memoChecks"])
        base = review if purchase else {**review, "orderSource": "중판 옵션 등록 기준", "source": "jungpan"}
        review = assessed_review(base, options, evidence, len(shipment["photos"]))
    review["shippingAvailable"] = bool(purchase or registered_options)
    version = order_version(row)
    return {"products": products, "purchaseOptions": purchase, "jungpanOptions": registered_options,
            "shipments": shipments, "review": review,
            "managerMemo": row["managerMemo"], "adminMemo": row["adminMemo"],
            "photoStatus": "available" if any(p["hasPhotos"] for p in products) else "missing" if products else "unknown",
            "_order": version, "_evidence": fingerprint([version, products, purchase or registered_options, shipments])}


def load_order(number, *, analyze=False):
    with Jungpan() as upstream:
        upstream.login()
        rows = scoped_orders(upstream, number)
        return order_details(upstream, rows[0], analyze=analyze) if rows else None


def save_inspection(number, details):
    defaults = {"order_version": details["_order"], "evidence_version": details["_evidence"],
                "result": details["review"].copy(), "reviewed_at": timezone.now(), "shipping_state": "", "shipping_note": ""}
    with transaction.atomic():
        inspection, created = ReceivingInspection.objects.select_for_update().get_or_create(order_id=number, defaults=defaults)
        if not created:
            if shipping_status(inspection)["state"] in {"queued", "sending", "uncertain", "sent", "sync_pending", "syncing"}:
                raise DataError("기존 출고 요청의 중판 상태를 먼저 확인해 주세요.")
            if (defaults["result"].get("source") == "direct" and inspection.result.get("status") == "normal"
                    and inspection.result.get("source") != "direct"):
                raise DataError("이미 정상 판정이 저장된 주문입니다.")
            for key, value in defaults.items():
                setattr(inspection, key, value)
            inspection.save(update_fields=(*defaults, "updated_at"))
    details["review"].update(public_review(inspection, details["_order"]))


def client_details(details):
    public = {key: value for key, value in details.items() if not key.startswith("_")}
    if "_evidence" in details:
        public["evidenceVersion"] = details["_evidence"]
    return public


def record_direct_review(details, evidence):
    purchase = details["purchaseOptions"] or details["jungpanOptions"]
    incoming = evidence.get("options")
    unit = evidence.get("unit")
    state = details["review"]
    shipments = details["shipments"]
    tracking = {p["tracking"] for p in details["products"]}
    order_ids = {p["order1688"] for p in details["products"]}
    photos = next(iter(shipments.values()))["photos"] if len(shipments) == 1 else []
    names = {p["option"] for p in purchase}
    if (not purchase or not isinstance(incoming, list) or len(incoming) != len(purchase)
            or len(names) != len(purchase) or "" in names or not photos or tracking != set(shipments)
            or len(order_ids) != 1 or "" in order_ids or state.get("combined")
            or sum(p["quantity"] for p in purchase) != state["orderQuantity"]):
        raise DataError("한 화물에 연결된 주문 옵션과 실사 근거를 모두 확인해 주세요.")
    if (not isinstance(unit, str) or unit not in {"个", "件", "套", "双", "对", "盒", "包", "EA", "개", "세트", "팩"}
            or any(p.get("unit") not in (None, unit) for p in purchase)):
        raise DataError("주문 수량 단위를 확인해 주세요.")

    by_option = {}
    for row in incoming:
        if not isinstance(row, dict):
            raise DataError("옵션별 수량과 실사 번호를 확인해 주세요.")
        option, quantity, photo = row.get("option"), row.get("quantity"), row.get("photo")
        proof = photo if isinstance(photo, list) else [photo]
        if (not isinstance(option, str) or option not in names or option in by_option
                or type(quantity) is not int or not 0 <= quantity <= 10**12
                or not 1 <= len(proof) <= len(photos) or any(type(n) is not int or not 1 <= n <= len(photos) for n in proof)):
            raise DataError("옵션별 수량과 실사 번호를 확인해 주세요.")
        visible = row.get("visible", quantity > 0)
        if type(visible) is not bool or (visible and not quantity):
            raise DataError("옵션별 실물 확인 상태를 확인해 주세요.")
        by_option[option] = {"quantity": quantity, "unit": unit, "complete": True, "quantityPhotos": proof,
                             "visible": visible, "photos": proof}
    origin_photo = evidence.get("originPhoto")
    if origin_photo is not None and (type(origin_photo) is not int or not 1 <= origin_photo <= len(photos)):
        raise DataError("원산지 표기를 확인한 실사 번호를 확인해 주세요.")
    condition_photos = evidence.get("conditionPhotos")
    if condition_photos is not None and (
            "condition" not in state["memoChecks"] or not isinstance(condition_photos, list)
            or not 1 <= len(condition_photos) <= len(photos)
            or any(type(photo) is not int or not 1 <= photo <= len(photos) for photo in condition_photos)):
        raise DataError("상품 상태를 확인한 실사 번호를 확인해 주세요.")
    details["review"] = assessed_review(
        {**state, "unit": unit, "source": "direct"},
        [{**p, "unit": unit} for p in purchase],
        {"options": [{"index": i, **by_option[p["option"]]} for i, p in enumerate(purchase, 1)],
         "origin": {"text": "Made in China", "photos": [origin_photo]} if origin_photo else {},
         "condition": {"ok": True, "photos": condition_photos} if condition_photos else {},
         "specialReview": not (condition_photos or state.get("memoReference"))},
        len(photos),
    )


def confirmed_shipping(upstream, row, *, details=None, sync=False):
    confirmation = {"jungpanStatus": "출고대기", "order1688Numbers": []}
    try:
        if details is None and sync and row.get("sourcingLinked"):
            details = order_details(upstream, row)
        products = (details or {}).get("products", [])
        numbers = {product["order1688"] for product in products}
        confirmation["order1688Numbers"] = sorted(n for n in numbers if isinstance(n, str) and re.fullmatch(r"[0-9]{10,24}", n))
        if not row.get("sourcingLinked"):
            return {"state": "sent", "message": "중판에서 출고대기 상태를 확인했습니다.", "shippingResult": confirmation}
        if not sync:
            return {"state": "sync_pending", "message": "중판 출고대기 완료. 소싱라이프 연동을 확인해 주세요.",
                    "shippingResult": confirmation}
        trackings = {product["tracking"] for product in products}
        if len(numbers) != 1 or len(trackings) != 1:
            raise DataError("1688 주문과 트래킹이 여러 개입니다. 실사 링크를 직접 확인해 주세요.")
        tracking = next(iter(trackings))
        shipment = details["shipments"].get(tracking)
        if not shipment:
            raise DataError("이 주문의 중판 실사 링크를 확인해 주세요.")
        sourcing_status = sourcinglife.prepare_shipping(next(iter(numbers)), shipment["url"])
        confirmation["sourcingStatus"] = sourcing_status
    except DataError as error:
        return {"state": "sync_pending", "message": f"중판 출고대기 완료. {error}", "shippingResult": confirmation}
    return {"state": "sent", "message": f"중판 출고대기와 소싱라이프 실사 링크·{sourcing_status}를 확인했습니다.",
            "shippingResult": confirmation}


def send_jungpan_shipping(upstream, row, details):
    fields = row.get("shippingFields")
    if not fields or fields["ORD_SEQ"] != row["seq"]:
        return {"state": "failed", "message": "중판에서 이 주문의 출고대기 동작을 확인하지 못했습니다."}
    rejected = False
    try:
        # Y is Jungpan's administrator approval. R starts a customer request.
        response = upstream.client.post(SEND_PATH, data={**fields, "sKind": "Y"}, timeout=15,
                                        headers={"Referer": row["url"], "Origin": BASE,
                                                 "X-Requested-With": "XMLHttpRequest"})
        if response.is_success:
            data = response.json()
            rejected = isinstance(data, dict) and "status" in data and str(data["status"]) != "200"
        else:
            rejected = response.status_code in {400, 401, 403, 404, 405, 422}
    except (httpx.HTTPError, ValueError):
        pass
    try:
        if any(item["seq"] == row["seq"] for item in scoped_orders(upstream, row["id"], send_type="Y")):
            return confirmed_shipping(upstream, row, details=details, sync=True)
    except DataError:
        pass
    if rejected:
        return {"state": "failed", "message": "중판이 출고대기 요청을 승인하지 않았습니다. 중판 주문 상태를 확인해 주세요."}
    return {"state": "uncertain", "message": "중판에서 전환 결과를 확인하지 못했습니다. 전환 결과 확인을 눌러 주세요."}


def check_jungpan_shipping(number, inspection=None, *, retry_when_received=False, submit=False, sync_only=False):
    try:
        with Jungpan() as upstream:
            upstream.login()
            waiting = scoped_orders(upstream, number, send_type="Y")
            if waiting:
                return confirmed_shipping(upstream, waiting[0], sync=submit or sync_only)
            if sync_only:
                return {"state": "sync_pending", "message": "중판 출고대기 목록에서 주문을 확인하지 못했습니다."}
            if retry_when_received and scoped_orders(upstream, number):
                return {"state": "failed", "message": "중판에 입고완료로 남아 있습니다. 출고대기를 다시 승인할 수 있습니다."}
            if inspection:
                rows = scoped_orders(upstream, number)
                if not rows:
                    return {"state": "changed", "message": "중판 입고 목록이 바뀌었습니다. 주문 상태를 확인해 주세요."}
                row = rows[0]
                current = order_details(upstream, row)
                if current["_evidence"] == inspection.evidence_version:
                    if inspection.result.get("shippingOverride") is True or (
                            current["review"]["canReview"] and (current["purchaseOptions"]
                            or (inspection.result.get("source") in {"direct", "jungpan"} and current["jungpanOptions"]))):
                        if submit:
                            return send_jungpan_shipping(upstream, row, current)
                        return {"state": "ready", "seq": row["seq"]}
                return {"state": "changed", "message": "승인 이후 주문·실사·메모가 바뀌었습니다. 다시 확인해 주세요."}
    except DataError as error:
        if sync_only:
            return {"state": "sync_pending", "message": str(error)}
        if inspection:
            return {"state": "failed", "message": str(error)}
    return {"state": "uncertain", "message": "중판에서 출고대기 상태를 확인하지 못했습니다. 전환 결과를 다시 확인해 주세요."}


def permitted(request):
    try:
        if settings.PRODUCTION:
            if not request.META.get("HTTP_CF_RAY"):
                return False
            address = ip_address(request.META.get("HTTP_CF_CONNECTING_IP", ""))
        else:
            address = ip_address(request.META.get("REMOTE_ADDR", ""))
        networks = [ip_network(network.strip(), strict=True) for network in
                    os.getenv("RECEIVING_ALLOWED_NETWORKS", "").split(",") if network.strip()]
        return any(network.prefixlen > 0 and address in network for network in networks)
    except ValueError:
        return False


@require_GET
@never_cache
@ensure_csrf_cookie
def dashboard(request):
    if not permitted(request):
        return render(request, "receiving/denied.html", status=403)
    return render(request, "receiving/index.html")


@require_GET
@never_cache
def ready(request):
    response = JsonResponse({"receiving": "ready"})
    response["Access-Control-Allow-Origin"] = "https://jppack.netlify.app"
    return response


@require_GET
@never_cache
def photos_api(request):
    if not permitted(request):
        return JsonResponse({"error": "등록된 사무실 네트워크에서 검수 화면을 열어 주세요."}, status=403)
    numbers = request.GET.get("orders", "").split(",")
    if len(numbers) > 20 or any(not re.fullmatch(r"[0-9]{12}", number) for number in numbers):
        return JsonResponse({"error": "확인할 중판 주문번호를 확인해 주세요."}, status=400)
    try:
        with Jungpan() as upstream:
            upstream.login()
            rows = [row for row in scoped_orders(upstream) if row["id"] in numbers]
            with ThreadPoolExecutor(max_workers=5) as pool:
                checks = pool.map(lambda row: photo_state(upstream, row), rows)
                result = {row["id"]: state for row, state in zip(rows, checks)}
        return JsonResponse({"photos": result})
    except DataError as error:
        return JsonResponse({"error": str(error)}, status=502)


@require_GET
@never_cache
def orders_api(request, number=None):
    if not permitted(request):
        return JsonResponse({"error": "등록된 사무실 네트워크에서 검수 화면을 열어 주세요."}, status=403)
    if number is not None and not re.fullmatch(r"\d{12}", number):
        return JsonResponse({"error": "중판 주문번호 12자리를 확인해 주세요."}, status=400)
    try:
        result = load_order(number) if number else {
            "orders": load_orders(), "photoReviewAvailable": vision_available(),
            "forceShippingAvailable": True}
    except DataError as error:
        return JsonResponse({"error": str(error)}, status=502)
    if result is None:
        return JsonResponse({"error": "입고완료 목록에서 이 주문을 찾지 못했습니다."}, status=404)
    if number:
        saved = ReceivingInspection.objects.filter(order_id=number).first()
        result["review"] = current_review(result["review"], saved, result["_order"], result["_evidence"])
    return JsonResponse(client_details(result))


@require_POST
@never_cache
def review_api(request, number):
    if not permitted(request):
        return JsonResponse({"error": "등록된 사무실 네트워크에서 검수 화면을 열어 주세요."}, status=403)
    if not re.fullmatch(r"\d{12}", number):
        return JsonResponse({"error": "중판 주문번호 12자리를 확인해 주세요."}, status=400)
    try:
        body = json.loads(request.body) if request.content_type == "application/json" else {}
    except (ValueError, TypeError):
        body = None
    if not isinstance(body, dict) or ("direct" in body and not isinstance(body["direct"], dict)):
        return JsonResponse({"error": "검수 요청 형식을 확인해 주세요."}, status=400)
    direct = body.get("direct")
    if direct is None and not vision_available():
        return JsonResponse({"error": "입고 실사 자동 검수가 연결되지 않았습니다."}, status=503)
    try:
        result = load_order(number, analyze=direct is None)
        if result is None:
            return JsonResponse({"error": "입고완료 목록에서 이 주문을 찾지 못했습니다."}, status=404)
        if direct is not None:
            if direct.get("version") != result["_evidence"]:
                return JsonResponse({"error": "주문 또는 실사가 바뀌었습니다. 다시 조회해 주세요."}, status=409)
            try:
                record_direct_review(result, direct)
            except DataError as error:
                return JsonResponse({"error": str(error)}, status=400)
        save_inspection(number, result)
        return JsonResponse(client_details(result))
    except DataError as error:
        return JsonResponse({"error": str(error)}, status=502)


def finish_shipping(inspection, result):
    saved = inspection.result.copy()
    if "shippingResult" in result:
        saved["shippingResult"] = result["shippingResult"]
    else:
        saved.pop("shippingResult", None)
    return ReceivingInspection.objects.filter(pk=inspection.pk, shipping_state=inspection.shipping_state,
                                              updated_at=inspection.updated_at).update(
        result=saved, shipping_state=result["state"], shipping_note=result["message"], updated_at=timezone.now())


@csrf_exempt
@require_POST
@never_cache
def chrome_api(request):
    token = chrome_token()
    supplied = request.headers.get("Authorization", "")
    if not token or not permitted(request) or not hmac.compare_digest(supplied.encode(), ("Bearer " + token).encode()):
        return JsonResponse({"error": "중판 Chrome 연결을 확인해 주세요."}, status=403)
    try:
        body = json.loads(request.body)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JsonResponse({"error": "요청 형식을 확인해 주세요."}, status=400)
    if body.get("action") == "claim":
        number = body.get("id")
        if "id" in body and (not isinstance(number, str) or not re.fullmatch(r"[0-9]{12}", number)):
            return JsonResponse({"error": "중판 주문번호 12자리를 확인해 주세요."}, status=400)
        with transaction.atomic():
            pending = ReceivingInspection.objects.select_for_update().filter(
                shipping_state="queued", updated_at__gte=timezone.now() - CHROME_WAIT)
            if number:
                pending = pending.filter(pk=number)
            inspection = pending.order_by("updated_at").first()
            if not inspection:
                return JsonResponse({"job": None})
            inspection.shipping_state = "sending"
            inspection.shipping_note = "중판 Chrome에서 출고대기 버튼을 확인하고 있습니다."
            inspection.save(update_fields=("shipping_state", "shipping_note", "updated_at"))
        result = check_jungpan_shipping(inspection.pk, inspection)
        if result["state"] != "ready":
            finish_shipping(inspection, result)
            return JsonResponse({"job": None})
        # Enough time must remain for the browser to open the exact order and click once.
        if inspection.updated_at < timezone.now() - CHROME_WAIT:
            finish_shipping(inspection, {"state": "failed", "message": "중판 조회 시간이 초과됐습니다. 다시 승인해 주세요."})
            return JsonResponse({"job": None})
        return JsonResponse({"job": {"id": inspection.pk, "seq": result["seq"], "claim": inspection.updated_at.isoformat()}})

    number, claim, outcome = body.get("id"), body.get("claim"), body.get("outcome")
    if (body.get("action") != "complete" or not isinstance(number, str) or not re.fullmatch(r"[0-9]{12}", number)
            or not isinstance(outcome, str) or outcome not in {"done", "changed", "unknown", "unexpectedDialog"}):
        return JsonResponse({"error": "요청 형식을 확인해 주세요."}, status=400)
    inspection = ReceivingInspection.objects.filter(pk=number, shipping_state="sending",
                                                     updated_at__gte=timezone.now() - CHROME_LEASE).first()
    if not inspection or claim != inspection.updated_at.isoformat():
        return JsonResponse({"error": "유효한 승인 요청이 아닙니다."}, status=409)
    result = check_jungpan_shipping(number)
    if result["state"] != "sent" and outcome == "changed":
        result = {"state": "failed", "message": "중판에서 해당 주문의 출고확인요청(출고대기) 버튼을 찾지 못했습니다."}
    if not finish_shipping(inspection, result):
        return JsonResponse({"error": "승인 요청이 바뀌었습니다."}, status=409)
    return JsonResponse(result)


@require_http_methods(["GET", "POST"])
@never_cache
def approve_api(request, number):
    if not permitted(request):
        return JsonResponse({"error": "등록된 사무실 네트워크에서 검수 화면을 열어 주세요."}, status=403)
    if not re.fullmatch(r"[0-9]{12}", number):
        return JsonResponse({"error": "중판 주문번호 12자리를 확인해 주세요."}, status=400)
    if request.method == "GET":
        inspection = ReceivingInspection.objects.filter(pk=number).first()
        if not inspection:
            return JsonResponse({"error": "검수 결과를 찾지 못했습니다."}, status=404)
        return JsonResponse(shipping_status(inspection))
    try:
        body = json.loads(request.body)
        revision = body["revision"]
        verify_only = body.get("verifyOnly", False)
        force = body.get("force", False)
        sync_only = body.get("syncOnly", False)
    except (ValueError, KeyError, TypeError, AttributeError):
        revision, verify_only, force, sync_only = None, False, False, False
    if (not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)
            or any(type(flag) is not bool for flag in (verify_only, force, sync_only)) or sum((verify_only, force, sync_only)) > 1):
        return JsonResponse({"error": "다시 검수한 후 승인해 주세요."}, status=400)
    if force:
        try:
            current = load_order(number)
        except DataError as error:
            return JsonResponse({"error": str(error)}, status=502)
        if not current or current["_order"] != revision:
            return JsonResponse({"error": "입고 주문이 바뀌었습니다. 목록을 다시 조회해 주세요."}, status=409)
    with transaction.atomic():
        saved = ReceivingInspection.objects.select_for_update()
        if force:
            inspection, _ = saved.get_or_create(order_id=number, defaults={
                "order_version": current["_order"], "evidence_version": current["_evidence"], "result": current["review"],
            })
        else:
            inspection = saved.filter(order_id=number).first()
            if not inspection or inspection.evidence_version != revision:
                return JsonResponse({"error": "검수 결과가 바뀌었습니다. 목록을 다시 조회해 주세요."}, status=409)
        status = shipping_status(inspection)
        state = status["state"]
        if state in {"queued", "sending", "syncing"} or (force and state == "uncertain"):
            return JsonResponse(status)
        if sync_only:
            if state not in {"sent", "sync_pending"}:
                return JsonResponse({"error": "중판 출고대기가 확인된 주문의 연동을 재시도할 수 있습니다."}, status=409)
        elif state in {"sent", "sync_pending"}:
            return JsonResponse(status)
        check_only = verify_only or state == "uncertain"
        if not (check_only or force or sync_only) and (state == "changed" or inspection.result.get("status") != "normal"):
            return JsonResponse({"error": "최신 검수 판정이 정상인 주문만 승인할 수 있습니다."}, status=409)
        if force:
            if (inspection.order_version, inspection.evidence_version) != (current["_order"], current["_evidence"]):
                inspection.order_version, inspection.evidence_version = current["_order"], current["_evidence"]
                inspection.result = current["review"].copy()
            inspection.result["shippingOverride"] = True
        elif not (check_only or sync_only):
            inspection.result.pop("shippingOverride", None)
        inspection.shipping_state = "syncing" if sync_only else "sending"
        inspection.shipping_note = ("소싱라이프의 실사 링크와 상태를 확인하고 있습니다." if sync_only else
                                    "중판 상태를 확인하고 있습니다." if check_only else "중판에서 출고대기를 처리하고 있습니다.")
        inspection.save(update_fields=("shipping_state", "shipping_note", "updated_at", "order_version", "evidence_version", "result"))

    if sync_only:
        result = check_jungpan_shipping(number, sync_only=True)
    elif check_only:
        result = check_jungpan_shipping(number, retry_when_received=verify_only and state == "uncertain")
    else:
        result = check_jungpan_shipping(number, inspection, submit=True)
    if not finish_shipping(inspection, result):
        return JsonResponse({"error": "승인 요청이 바뀌었습니다. 목록을 다시 조회해 주세요."}, status=409)
    return JsonResponse({**result, "revision": inspection.evidence_version})
