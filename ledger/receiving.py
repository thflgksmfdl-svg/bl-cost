import os
import re
from collections import Counter
from ipaddress import ip_address, ip_network
from urllib.parse import urlencode, urljoin, urlsplit

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .domain import DataError
from .jungpan import BASE, LIST, Jungpan, soup

FILTER = {"shStatusCd": "6", "shSendType": "N", "shWareTypeCd": "1", "shPageSize": "500",
          "shBeginDay": "2020-01-01", "shEndDay": "2099-12-31"}
ALIBABA_IMAGES = {"cbu01.alicdn.com", "cbu02.alicdn.com"}


def field(row, name):
    element = row.select_one(f'[name="{name}"]') if row else None
    if element and element.name == "select":
        element = element.select_one("option[selected]") or element.select_one("option")
    return element.get("value", element.get_text()).strip() if element else ""


def parse_orders(html, order_id=None):
    doc = soup(html)
    form = doc.select_one('form[name="frmSearch"]')
    if any(field(form, key) != FILTER[key] for key in ("shStatusCd", "shSendType", "shWareTypeCd")):
        raise DataError("중판 입고완료 · 지정 배송지 조건을 확인하지 못했습니다.")
    # shortcut: one upstream page covers up to 500 orders, add paging if the warehouse exceeds it
    if doc.select_one(".pagination .next:not(.disabled)"):
        raise DataError("조회할 입고 주문이 한 페이지를 넘었습니다. 관리자에게 문의해 주세요.")
    orders = []
    seen = set()
    for row in doc.select("#orderTable tr.TopLine"):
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
        recipient = " ".join(" ".join(t.strip() for t in cells[4].find_all(string=True, recursive=False)).split())
        memo = row.find_next_sibling("tr")
        orders.append({
            "id": number, "seq": seq, "recipient": recipient,
            "managerMemo": field(memo, "MgrMemo"), "adminMemo": field(memo, "AdmMemo"),
            "url": BASE + LIST + "&" + urlencode({**FILTER, "shOrdNo": number}),
        })
    return orders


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


def parse_products(html):
    products = []
    for element in soup(html).select('input[name="chkPRO"]'):
        row = element.find_parent("tr")
        cells = row.find_all("td", recursive=False) if row else []
        if len(cells) < 9:
            raise DataError("중판 상품 목록 형식이 변경되었습니다.")
        order1688 = field(row, "sOrdValue")
        tracking = field(row, "frgValue")
        descriptions = [text.strip() for text in cells[2].find_all(string=True, recursive=False) if text.strip()]
        image = row.select_one('img[src]')
        original = image.find_parent("a", href=True) if image else None
        reference = image_url(original["href"], ALIBABA_IMAGES) if original else ""
        if not reference and image:
            reference = image_url(image["src"], ALIBABA_IMAGES)
        products.append({
            "order1688": order1688 if re.fullmatch(r"\d{10,24}", order1688) else "",
            "tracking": tracking if re.fullmatch(r"[A-Z0-9-]+", tracking, re.I) else "",
            "option": " · ".join(descriptions[1:]),
            "quantity": cells[8].get_text(" ", strip=True),
            "reference": reference,
            "hasPhotos": any(b.get_text(strip=True) == "실사보기" for b in row.select("button")),
        })
    return products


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


def load_orders():
    with Jungpan() as upstream:
        upstream.login()
        orders = parse_orders(upstream.request("GET", LIST + "&" + urlencode(FILTER)))
    counts = Counter(row["recipient"] for row in orders if row["recipient"])
    return [{"id": row["id"], "recipient": row["recipient"], "url": row["url"],
             "sameName": counts[row["recipient"]]} for row in orders]


def load_order(number):
    with Jungpan() as upstream:
        upstream.login()
        rows = parse_orders(upstream.request("GET", LIST + "&" + urlencode({**FILTER, "shOrdNo": number})), number)
        if not rows:
            return None
        row = rows[0]
        products = parse_products(upstream.request("POST", "/Admin/1688/Order_Pro_V_Data.asp", data={"ORD_SEQ": row["seq"]}))
        shipments = {}
        for product in products:
            tracking = product["tracking"]
            if tracking and product["hasPhotos"] and tracking not in shipments:
                params = {"sOrdSeq": row["seq"], "sOrdNo": "", "sFrgIvcNo": tracking}
                path = "/Admin/1688/Shoot_v.asp?" + urlencode(params)
                shipments[tracking] = {"photos": parse_photos(upstream.request("GET", path), tracking),
                                       "url": BASE + path}
        return {"products": products, "shipments": shipments,
                "managerMemo": row["managerMemo"], "adminMemo": row["adminMemo"]}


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
def orders_api(request, number=None):
    if not permitted(request):
        return JsonResponse({"error": "등록된 사무실 네트워크에서 검수 화면을 열어 주세요."}, status=403)
    if number is not None and not re.fullmatch(r"\d{12}", number):
        return JsonResponse({"error": "중판 주문번호 12자리를 확인해 주세요."}, status=400)
    try:
        result = load_order(number) if number else {"orders": load_orders()}
    except DataError as error:
        return JsonResponse({"error": str(error)}, status=502)
    if result is None:
        return JsonResponse({"error": "입고완료 목록에서 이 주문을 찾지 못했습니다."}, status=404)
    return JsonResponse(result)
