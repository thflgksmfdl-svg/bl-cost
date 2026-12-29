import json
import os
import re
from datetime import datetime
from decimal import Decimal

from django.db import transaction
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.csrf import csrf_failure as csrf_failure_page

from . import sourcinglife
from .domain import (DataError, JUNGPAN_NUMBER, MONTH_FORMAT, RANDOM_BL_PREFIX, MissingExchangeRate,
                     calculate, decimal, fingerprint, summarize, review_issues, invoice_message, settlement_month, volume_issue)
from .models import Audit, Batch, MonthlyExchangeRate, ReportSnapshot
from .reports import queue_reports
from .sheets import Sheets
from .jungpan import Jungpan, order_url, tracking_url
from .receiving import PRODUCT_PATH, parse_products as parse_product_images
from .manual_orders import order_number


@never_cache
def csrf_failure(request, reason=""):
    if request.path_info.startswith(("/api/", "/bl-cost/api/")):
        return JsonResponse({"error": "보안 확인에 실패해 요청을 처리하지 못했습니다. 입력한 내용을 보관한 뒤 화면을 새로고침하고 다시 시도해 주세요."}, status=403)
    return csrf_failure_page(request, reason=reason)


def payload(request):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, UnicodeDecodeError):
        raise DataError("요청 형식이 올바르지 않습니다.") from None


def validate_bl(value):
    bl = str(value).strip()
    if not re.fullmatch(JUNGPAN_NUMBER, bl):
        raise DataError("기존 BL 또는 1688로 시작하는 12자리 BL 번호를 입력해 주세요.")
    if not bl.startswith(RANDOM_BL_PREFIX):
        try:
            datetime.strptime(bl[:8], "%Y%m%d")
        except ValueError:
            raise DataError("BL 앞 8자리의 날짜를 확인해 주세요.") from None
    return bl


def exchange_month(batch):
    if (not batch.manual_resolution and batch.state in ("review", "error") and batch.orders
            and batch.collected_at and batch.error):
        month = settlement_month(batch.bl, batch.source)
        if month and batch.error == str(MissingExchangeRate(month)):
            return month
    return None


def can_resolve_manually(batch):
    return (not batch.manual_resolution and batch.state in ("error", "review") and bool(batch.error)
            and not exchange_month(batch) and batch.manual_lookup.get("state") not in ("queued", "fetching"))


HOLD_REVIEW_ACTION = "보류 주문 수동 확인"


def hold_review_key(order):
    hold = order["billing_hold"]
    return fingerprint([order["id"], order["jungpan_order"], hold.get("order_number"), hold.get("bl"), hold.get("row")])


def hold_reviews(batch):
    reviews = {}
    for entry in batch.audit_set.filter(action=HOLD_REVIEW_ACTION).order_by("-pk").values("detail", "created_at"):
        detail = entry["detail"]
        reviews.setdefault(detail["key"], {**detail, "at": entry["created_at"].isoformat()})
    return reviews


def has_invoice(order, issues, calculation):
    return (not issues or order["reviewed"]) and calculation["ready"] and decimal(calculation["total"]) > 0


def serialized(batch, detail=False):
    receipt = batch.sheet_result
    settled = batch.state == "saved" and receipt.get("verified") and receipt.get("synced_revision", batch.revision) == batch.revision
    data = {"id": str(batch.id), "bl": batch.bl, "state": batch.state, "progress": batch.progress,
            "total": batch.total, "summary": batch.summary, "revision": batch.revision, "error": batch.error,
            "settled": bool(settled), "bulk_lookup": batch.bulk_lookup, "exchange_month": exchange_month(batch),
            "manual_resolution": batch.manual_resolution, "can_resolve_manually": can_resolve_manually(batch),
        "created_at": batch.created_at.isoformat(), "updated_at": batch.updated_at.isoformat(), "manual_lookup": batch.manual_lookup}
    data["collected_at"] = batch.collected_at.isoformat() if batch.collected_at else None
    if batch.orders:
        data["summary"] = summarize(batch.orders, batch.rules)
    held = [order for order in batch.orders if order.get("billing_hold")]
    reviews = hold_reviews(batch) if held else {}
    completed_holds = sum(bool(reviews.get(hold_review_key(order), {}).get("memo")) for order in held)
    if held:
        data["summary"].update(held_completed=completed_holds, held_pending=len(held)-completed_holds)
    data["review_complete"] = bool(settled and not batch.error and not batch.manual_resolution
                                   and not data["summary"].get("pending") and completed_holds == len(held))
    if detail:
        decisions, completed, invoices, manual_orders, held_orders = [], [], [], [], []
        for order in batch.orders:
            if order.get("billing_hold"):
                key = hold_review_key(order)
                review = reviews.get(key)
                held_orders.append({**{field: order[field] for field in ("id", "customer", "jungpan_order", "shop_orders", "billing_hold")},
                                    "review_key": key, "confirmation": review if review and review.get("memo") else None})
                continue
            o = {k:v for k,v in order.items() if k in {"id","customer","jungpan_order","shop_orders","trackings","mode","amount","memo","opp","boxes","cbm","box_volume","cbm_override","extra_hours","extra_amount","reason","free_hours_override","reviewed","manual_added","shared_cost_order","shared_cost_primary","shared_order_count"}}
            issues = review_issues(order, batch.rules)
            c=calculate(order,batch.rules)
            o["manual_total"] = order.get("manual_total")
            o["memo_work_minutes"] = order.get("memo_work_minutes")
            o.update(actual_hours=order["work"].get("작업시간", "0"), review_issues=issues,calculation=c,
                jungpan_url=order_url(order["jungpan_order"]),
                source_links=[{"tracking":t,"url":tracking_url(t)} for t in order["trackings"] if str(t).strip()])
            if order.get("manual_added"):
                manual_orders.append(o)
            if issues and not order["reviewed"]:
                decisions.append(o)
            if order["reviewed"]:
                completed.append(o)
            if has_invoice(order, issues, c):
                o["message"] = invoice_message(order, batch.rules, order_reference=f"1688 오더넘버 {', '.join(order['shop_orders'])}")
                invoices.append(o)
        data.update(decisions=decisions,completed_decisions=completed,invoices=invoices,manual_orders=manual_orders,held_orders=held_orders,sheet_result=batch.sheet_result,
                    sourcinglife_configured=sourcinglife.configured(),
                    rules={k:v for k,v in batch.rules.items() if k in ("month","version","free_boxes","exchange","exchange_source")},
                    audit=list(batch.audit_set.order_by("-created_at").values("action", "created_at", "actor__username")[:25]))
    return data


@never_cache
@require_http_methods(["GET", "POST"])
def sign_in(request):
    return redirect("/")


@require_POST
def sign_out(request):
    return redirect("/")


@require_GET
def health(request):
    return JsonResponse({"status": "ok"})


@never_cache
def index(request):
    return render(request, "index.html", {"app_root": "/bl-cost" if request.path_info.startswith("/bl-cost/") else "", "page": "billing"})


@never_cache
@require_GET
def report_page(request, mode):
    return render(request, "reports.html", {"app_root": "/bl-cost" if request.path_info.startswith("/bl-cost/") else "", "page": mode})


@never_cache
@require_GET
def status(request):
    return JsonResponse({"can_approve": True,
       "jungpan_configured": all(os.getenv(k) for k in ("JUNGPAN_ADMIN_ID", "JUNGPAN_ADMIN_PW", "JUNGPAN_ADMIN_PWD2")),
       "sheets_configured": bool(os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON") or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")),
       "database_persistent": bool(os.getenv("DATABASE_URL"))})


@never_cache
@require_http_methods(["GET", "POST"])
def reports(request):
    snapshot, _ = ReportSnapshot.objects.get_or_create(pk=1)
    if request.method == "POST":
        queue_reports()
        snapshot.refresh_from_db()
    return JsonResponse({"state": snapshot.state, "data": snapshot.data, "error": snapshot.error,
        "synced_at": snapshot.synced_at.isoformat() if snapshot.synced_at else None, "receipt": snapshot.receipt})


@never_cache
@require_http_methods(["GET", "POST"])
def batches(request):
    if request.method == "GET":
        history = Batch.objects.exclude(hidden_from_history=True, state="error").defer("source")
        return JsonResponse({"batches": [serialized(b) for b in history[:100]]})
    try:
        data = payload(request)
        bl = validate_bl(data.get("bl", ""))
        with transaction.atomic():
            actor = request.user if request.user.is_authenticated else None
            batch, created = Batch.objects.get_or_create(bl=bl, defaults={"created_by": actor})
            batch = Batch.objects.select_for_update().get(pk=batch.pk)
            if created:
                Audit.objects.create(batch=batch, actor=actor, action="조회 요청")
            elif (batch.state == "review" and batch.orders and batch.rules and not batch.error and not batch.manual_resolution
                  and batch.sheet_result.get("synced_revision") != batch.revision):
                batch.queue_sync(actor)
                batch.revision += 1
                batch.save()
                Audit.objects.create(batch=batch, actor=actor, action="기존 조회 내역 자동 반영 요청")
        return JsonResponse(serialized(batch, True), status=201 if created else 200)
    except DataError as e:
        return JsonResponse({"error": str(e)}, status=400)


@never_cache
@require_http_methods(["GET", "POST"])
def bulk_lookups(request):
    try:
        values = payload(request).get("bls") if request.method == "POST" else request.GET.getlist("bl")
        if not isinstance(values, list) or not 1 <= len(values) <= 30:
            raise DataError("BL 번호를 한 번에 1~30개 입력해 주세요.")
        bls = []
        for line, value in enumerate(values, 1):
            try:
                if not isinstance(value, str):
                    raise DataError("BL 번호는 문자로 입력해 주세요.")
                bls.append(validate_bl(value))
            except DataError as exc:
                raise DataError(f"{line}번째 BL: {exc}") from None
    except DataError as e:
        return JsonResponse({"error": str(e)}, status=400)

    unique = list(dict.fromkeys(bls))
    if request.method == "POST":
        actor = request.user if request.user.is_authenticated else None
        by_bl = {}
        with transaction.atomic():
            # Overlapping submissions acquire BL records in the same order.
            for bl in sorted(unique):
                batch, created = Batch.objects.get_or_create(bl=bl, defaults={"created_by": actor, "bulk_lookup": True})
                by_bl[bl] = batch
                if created:
                    Audit.objects.create(batch=batch, actor=actor, action="여러 BL 조회 요청")
    else:
        by_bl = Batch.objects.defer("source").in_bulk(unique, field_name="bl")
    batches = [by_bl[bl] for bl in unique if bl in by_bl]
    results = [serialized(batch) for batch in batches]
    order_bl = {}
    collision = ""
    for batch, result in zip(batches, results):
        if batch.manual_resolution or not result["summary"].get("invoice_count"):
            continue
        for order in batch.orders:
            if order.get("billing_hold"):
                continue
            calculation = calculate(order, batch.rules)
            if not calculation["ready"] or not decimal(calculation["total"]):
                continue
            if not order["reviewed"] and review_issues(order, batch.rules):
                continue
            for number in order["shop_orders"]:
                first_bl = order_bl.setdefault(number, batch.bl)
                if first_bl != batch.bl:
                    collision = f"1688 오더넘버 {number}이 BL {first_bl}과 BL {batch.bl}에 모두 청구되어 있습니다. 중복 금액을 확인한 뒤 전체 합계를 계산할 수 있습니다."
                    break
            if collision:
                break
        if collision:
            break
    return JsonResponse({
        "batches": results,
        "missing": [bl for bl in unique if bl not in by_bl],
        "duplicate_count": len(bls) - len(unique),
        "collision": collision,
    })


def exchange_result(month, rules, batches):
    return JsonResponse({"month": month, "rate": rules["exchange"],
                         "source": rules.get("exchange_source", "sheet"),
                         "batches": [serialized(batch) for batch in batches]})


@never_cache
@require_POST
def exchange_rates(request):
    try:
        data = payload(request)
        values = data.get("bls")
        if not isinstance(values, list) or not 1 <= len(values) <= 30 or any(not isinstance(bl, str) for bl in values):
            raise DataError("환율을 적용할 BL을 선택해 주세요.")
        bls = {validate_bl(bl) for bl in values}
        month = data.get("month")
        if not isinstance(month, str) or not re.fullmatch(MONTH_FORMAT, month):
            raise DataError("환율을 적용할 월을 확인해 주세요.")
        raw_rate = data.get("rate")
        if not isinstance(raw_rate, str) or not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,6})?", raw_rate.strip()):
            raise DataError("1위안당 원화 환율을 숫자로 입력해 주세요. 소수점 여섯 자리까지 입력할 수 있습니다.")
        rate = decimal(raw_rate, minimum=Decimal("0.000001"), maximum=Decimal("1000000"))
        selected = Batch.objects.filter(bl__in=bls).order_by("bl")

        def check_months(batches):
            months = {settlement_month(bl) for bl in bls}
            months.update(settlement_month(batch.bl, batch.source) for batch in batches)
            if months - {None, month}:
                raise DataError("입력한 월과 BL의 정산 월이 일치해야 합니다.")

        def already_applied(batches):
            for batch in batches:
                rules = batch.rules
                if rules.get("month") == month and (value := rules.get("exchange")):
                    if decimal(value) == rate or rules.get("exchange_source") != "manual":
                        return exchange_result(month, rules, batches)
            return JsonResponse({"error": "환율 입력을 기다리는 BL이 없습니다. 정산 상태를 다시 확인해 주세요."}, status=409)

        initial = list(selected)
        check_months(initial)
        if not any(exchange_month(batch) for batch in initial):
            return already_applied(initial)
        # Sheet reads do not need to hold locks on the selected BLs.
        rules = Sheets().rules(month, fallback_rate=rate)
        manual = rules.get("exchange_source") == "manual"
        actor = request.user if request.user.is_authenticated else None
        with transaction.atomic():
            locked = list(selected.select_for_update())
            check_months(locked)
            waiting = [batch for batch in locked if exchange_month(batch) == month]
            if not waiting:
                return already_applied(locked)
            if manual:
                stored, _ = MonthlyExchangeRate.objects.get_or_create(month=month, defaults={"rate": rate})
                if stored.rate != rate:
                    existing = format(stored.rate.normalize(), "f")
                    raise DataError(f"{month}에는 이미 {existing}원 환율이 입력되어 있습니다. 해당 환율로 다시 입력해 주세요.")
            for batch in waiting:
                batch.rules = rules
                batch.summary = summarize(batch.orders, rules)
                batch.queue_sync(actor)
                batch.revision += 1
                batch.save(update_fields=["rules", "summary", "state", "error", "sheet_plan", "approved_by",
                                          "approved_at", "revision", "updated_at"])
                Audit.objects.create(batch=batch, actor=actor, action="환율 적용·정산 재개",
                                     detail={"month": month, "rate": rules["exchange"], "source": rules.get("exchange_source", "sheet")})
        return exchange_result(month, rules, locked)
    except DataError as e:
        return JsonResponse({"error": str(e)}, status=400)


@never_cache
@require_GET
def batch_detail(request, pk):
    try:
        return JsonResponse(serialized(Batch.objects.get(pk=pk), True))
    except Batch.DoesNotExist:
        return JsonResponse({"error": "조회 이력이 없습니다."}, status=404)


@never_cache
@require_GET
def batch_invoice_references(request, pk):
    batch = Batch.objects.filter(pk=pk).only("orders", "rules", "revision").first()
    if not batch:
        return JsonResponse({"error": "조회 이력이 없습니다."}, status=404)
    invoices = {}
    if sourcinglife.configured():
        orders = [order for order in batch.orders if not order.get("billing_hold")
                  and has_invoice(order, review_issues(order, batch.rules), calculate(order, batch.rules))]
        shop_orders = list(dict.fromkeys(number for order in orders for number in order["shop_orders"]))
        try:
            matches = sourcinglife.lookup(shop_orders)
        except DataError as exc:
            return JsonResponse({"error": str(exc)}, status=503)
        for order in orders:
            ids = order["shop_orders"]
            confirmed = list(dict.fromkeys(matches[number] for number in ids if matches.get(number)))
            if not confirmed:
                continue
            groups = [{"label": "소싱라이프 주문번호", "numbers": confirmed}]
            unmatched = [number for number in ids if not matches.get(number)]
            if unmatched:
                groups.append({"label": "1688 오더넘버", "numbers": unmatched})
            reference = " / ".join(f"{group['label']} {', '.join(group['numbers'])}" for group in groups)
            invoices[order["id"]] = {"order_numbers": groups, "message": invoice_message(order, batch.rules, order_reference=reference)}
    return JsonResponse({"revision": batch.revision, "invoices": invoices})


@never_cache
@require_GET
def batch_product_image(request, pk, order_id):
    batch = Batch.objects.filter(pk=pk).only("source", "orders").first()
    order = next((o for o in batch.orders if o["id"] == order_id and not o.get("billing_hold")), None) if batch else None
    if not order:
        return JsonResponse({"image_url": ""}, status=404)
    child = next((c for c in batch.source.get("children", []) if c["number"] == order["jungpan_order"]), None)
    if not child:
        return JsonResponse({"image_url": ""}, status=404)

    cache_key = f"billing-image:{pk}:{order_id}"
    url = cache.get(cache_key)
    if url is None:
        try:
            with Jungpan() as upstream:
                upstream.login()
                products = parse_product_images(upstream.request("POST", PRODUCT_PATH, data={"ORD_SEQ": child["seq"]}))
        except DataError:
            return JsonResponse({"image_url": ""}, status=503)
        url = next((p["reference"] for p in products if p["order1688"] in order["shop_orders"] and p["reference"]), "")
        cache.set(cache_key, url, 300)
    return JsonResponse({"image_url": url})


def edited_order(order, changes, require_reason=True):
    if order.get("billing_hold"):
        raise DataError("보류된 주문은 청구하거나 수정할 수 없습니다.")
    allowed = {"customer", "mode", "opp", "boxes", "cbm", "extra_hours", "extra_amount", "reason",
               "reviewed", "waive_work", "waive_total", "manual_total", "free_hours_override"}
    if set(changes) - allowed:
        raise DataError("자동 수집한 원본은 수정할 수 없습니다.")
    o = dict(order)
    for key, value in changes.items():
        if key in ("reviewed", "waive_work", "waive_total"):
            if not isinstance(value, bool):
                raise DataError("선택값을 확인해 주세요.")
            o[key] = value
        elif key in ("customer", "reason"):
            if not isinstance(value, str) or len(value) > (200 if key == "customer" else 1000):
                raise DataError("고객명·사유의 길이를 확인해 주세요.")
            o[key] = value.strip()
        elif key == "mode":
            if value not in ("직접수령", "로켓그로스"):
                raise DataError("입고방식을 선택해 주세요.")
            o[key] = value
        elif value is None or value == "":
            if key == "cbm":
                raise DataError("확인한 CBM을 입력해 주세요. 빈 값으로 확정할 수 없습니다.")
            o[key] = None if key in ("opp", "boxes", "manual_total", "free_hours_override") else "0"
        else:
            n = decimal(value, maximum=Decimal("1000000") if key in ("opp", "boxes") else Decimal("1000000000"))
            if key in ("opp", "boxes") and n != n.to_integral_value():
                raise DataError("포장재 수량은 정수로 입력해 주세요.")
            o[key] = int(n) if key in ("opp", "boxes") else str(n)
    if o.get("box_volume") and o.get("boxes") != order.get("boxes"):
        o["cbm_override"] = False
    if "cbm" in changes:
        o["cbm_override"] = True
    if o.get("shared_cost_primary") is False and any(decimal(o.get(field) or 0) for field in ("opp", "boxes", "cbm")):
        raise DataError(f"포장재와 CBM 비용은 1688 오더넘버 {o['shared_cost_order']}에만 적용합니다.")
    adjusted = (decimal(o["extra_hours"]) or decimal(o["extra_amount"]) or o["waive_work"] or o["waive_total"] or (o.get("cbm_override") and decimal(o.get("cbm") or 0))
                or o["manual_total"] is not None or o["free_hours_override"] is not None)
    if require_reason and adjusted and not o["reason"]:
        raise DataError("추가 청구·면제·직접 입력의 사유를 적어 주세요.")
    if require_reason and decimal(o["extra_hours"]) and decimal(o["extra_amount"]) and not o["reason"]:
        raise DataError("시간·금액을 함께 추가하는 경우 각각의 사유를 적어 주세요.")
    return o


@never_cache
@require_POST
def batch_action(request, pk, action):
    try:
        data = payload(request)
        actor = request.user if request.user.is_authenticated else None
        with transaction.atomic():
            batch = Batch.objects.select_for_update().get(pk=pk)
            if data.get("revision") != batch.revision:
                return JsonResponse({"error": "다른 직원이 내용을 바꿨습니다. 최신 내용을 불러와 다시 확인해 주세요."}, status=409)
            if action == "resolve_manually":
                if not can_resolve_manually(batch):
                    raise DataError("처리 확인이 필요한 BL만 수동으로 완료할 수 있습니다.")
                kind = data.get("resolution")
                if kind not in ("sheet_confirmed", "excluded"):
                    raise DataError("수동 완료 방법을 선택해 주세요.")
                reason = data.get("reason")
                if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
                    raise DataError("수동으로 확인한 내용을 500자 이내로 적어 주세요.")
                batch.manual_resolution = {"kind": kind, "reason": reason.strip(), "resolved_at": timezone.now().isoformat()}
                batch.revision += 1
                batch.save(update_fields=["manual_resolution", "revision", "updated_at"])
                Audit.objects.create(batch=batch, actor=actor, action="수동 완료 표시", detail=batch.manual_resolution)
                return JsonResponse(serialized(batch, True))
            if action == "reopen_manually":
                if not batch.manual_resolution:
                    raise DataError("수동으로 완료한 BL만 다시 열 수 있습니다.")
                previous = batch.manual_resolution
                batch.manual_resolution = {}
                batch.revision += 1
                batch.save(update_fields=["manual_resolution", "revision", "updated_at"])
                Audit.objects.create(batch=batch, actor=actor, action="수동 완료 표시 취소", detail=previous)
                return JsonResponse(serialized(batch, True))
            if batch.manual_resolution:
                raise DataError("수동 완료 표시를 되돌린 뒤 다시 시도해 주세요.")
            if batch.manual_lookup.get("state") in ("queued", "fetching"):
                raise DataError("수동 주문 조회가 진행 중입니다. 완료 후 다시 시도해 주세요.")
            if action == "confirm_hold":
                if batch.state not in ("saved", "review") or batch.error:
                    raise DataError("정산 처리가 끝난 뒤 보류 주문을 확인해 주세요.")
                order = next((o for o in batch.orders if o["id"] == data.get("order_id") and o.get("billing_hold")), None)
                if not order or data.get("review_key") != hold_review_key(order):
                    raise DataError("보류 사유가 바뀌었습니다. 최신 주문을 다시 확인해 주세요.")
                key = hold_review_key(order)
                memo = data.get("memo")
                if not isinstance(memo, str) or len(memo.strip()) > 500:
                    raise DataError("처리 메모를 500자 안으로 입력해 주세요.")
                previous = hold_reviews(batch).get(key, {}).get("memo")
                if bool(previous) == bool(memo.strip()):
                    raise DataError("확인 상태가 바뀌었거나 처리 메모가 비어 있습니다.")
                Audit.objects.create(batch=batch, actor=actor, action=HOLD_REVIEW_ACTION,
                                     detail={"key": key, "memo": memo.strip(), "hold": order["billing_hold"],
                                             "order_id": order["id"]})
                return JsonResponse(serialized(batch, True))
            if exchange_month(batch) and action in ("edit", "sync", "approve", "retry"):
                raise DataError("이 BL의 월별 환율을 입력한 뒤 정산을 진행해 주세요.")
            if action == "manual_add":
                if batch.state not in ("review", "saved") or not batch.orders or not batch.rules or batch.error:
                    raise DataError("BL 조회와 시트 처리가 끝난 뒤 수동 주문을 추가해 주세요.")
                number = order_number(data.get("number"))
                if number == batch.bl or any(number == o["jungpan_order"] or number in o["shop_orders"] for o in batch.orders):
                    raise DataError("현재 BL에 이미 포함된 주문입니다. 중복으로 추가하지 않았습니다.")
                batch.manual_lookup = {"state": "queued", "number": number}
                batch.save(update_fields=["manual_lookup", "updated_at"])
                Audit.objects.create(batch=batch, actor=actor, action="수동 주문 조회 요청", detail={"number": number})
                return JsonResponse(serialized(batch, True), status=202)
            if action == "preview":
                if batch.state not in ("review", "saved"):
                    raise DataError("검토 중인 초안만 미리 계산할 수 있습니다.")
                order = next((o for o in batch.orders if o["id"] == str(data.get("order_id"))), None)
                if not order:
                    raise DataError("주문을 찾지 못했습니다.")
                edited = edited_order(order, data.get("changes", {}), require_reason=False)
                return JsonResponse({"calculation": calculate(edited, batch.rules)})
            if action == "edit":
                if batch.state not in ("review", "saved"):
                    raise DataError("검토 중인 초안만 수정할 수 있습니다.")
                order_id = str(data.get("order_id", ""))
                found = False
                new = []
                for o in batch.orders:
                    if o["id"] == order_id:
                        edited = edited_order(o, data.get("changes", {}))
                        calculation = calculate(edited, batch.rules)
                        if edited["reviewed"] and not calculation["ready"]:
                            raise DataError(calculation.get("error") or "고객명·입고방식·계산 기준을 확인해 주세요.")
                        new.append(edited)
                        found = True
                    else:
                        new.append(o)
                if not found:
                    raise DataError("주문을 찾지 못했습니다.")
                batch.orders = new
                batch.summary = summarize(new, batch.rules)
                batch.queue_sync(actor)
                Audit.objects.create(batch=batch, actor=actor, action="추가 비용 결정·자동 반영 요청", detail={"order_id": order_id, "changes": data["changes"]})
            elif action == "rules":
                if batch.state not in ("review", "saved"):
                    raise DataError("검토 중인 초안에서만 규칙을 불러올 수 있습니다.")
                month = settlement_month(batch.bl, batch.source)
                if not month:
                    raise DataError("중판 묶음 BL의 등록일을 확인해 주세요.")
                batch.rules = Sheets().rules(month)
                batch.summary = summarize(batch.orders, batch.rules)
                batch.queue_sync(actor)
                Audit.objects.create(batch=batch, actor=actor, action="청구규칙 갱신", detail={"version": batch.rules["version"]})
            elif action in ("sync", "approve"):
                if batch.state not in ("review", "saved") or not batch.orders or not batch.rules:
                    raise DataError("중판 조회와 청구규칙 연결이 완료된 내역만 동기화할 수 있습니다.")
                batch.summary = summarize(batch.orders, batch.rules)
                batch.queue_sync(actor)
                Audit.objects.create(batch=batch, actor=actor, action="시트 동기화 요청", detail={"summary": batch.summary})
            elif action == "retry":
                if batch.state != "error":
                    raise DataError("오류가 발생한 작업만 재시도할 수 있습니다.")
                if batch.approved_at and batch.sheet_plan:
                    batch.state = "approved"
                elif batch.orders and batch.rules:
                    batch.queue_sync(actor)
                else:
                    batch.state = "queued"
                batch.error = ""
                Audit.objects.create(batch=batch, actor=actor, action="재시도")
            elif action == "refresh":
                if batch.state not in ("review", "saved", "error") or not data.get("confirm_discard"):
                    raise DataError("기존 검토 내용을 초기화할지 확인해 주세요.")
                Audit.objects.create(batch=batch, actor=actor, action="원본 다시 조회", detail={"previous_orders": batch.orders})
                manual_ids = {c["seq"] for c in batch.source.get("children", []) if c.get("manual_added")}
                manual_source = {"children": [c for c in batch.source.get("children", []) if c["seq"] in manual_ids],
                    "products": [p for p in batch.source.get("products", []) if p["child_seq"] in manual_ids]}
                batch.state, batch.source, batch.orders, batch.rules = "queued", {"manual_source": manual_source}, [], {}
                batch.manual_lookup = {}
                batch.progress, batch.total, batch.approved_by, batch.approved_at = 0, 0, None, None
                batch.sheet_plan, batch.error = {}, ""
                batch.collected_at = None
            else:
                raise DataError("지원하지 않는 작업입니다.")
            batch.revision += 1
            batch.save()
            if action in ("edit", "rules", "refresh"):
                queue_reports()
        return JsonResponse(serialized(batch, True))
    except Batch.DoesNotExist:
        return JsonResponse({"error": "조회 이력이 없습니다."}, status=404)
    except (DataError, TypeError, ValueError) as e:
        return JsonResponse({"error": str(e) if isinstance(e, DataError) else "입력값을 확인해 주세요."}, status=400)
