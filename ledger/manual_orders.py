import re
from datetime import datetime

from django.utils import timezone

from .domain import DataError, JUNGPAN_NUMBER, RANDOM_BL_PREFIX, assemble, source_fingerprint, summarize
from .jungpan import Jungpan
from .models import Audit, Batch


def order_number(value):
    if not isinstance(value, str) or not re.fullmatch(rf"{JUNGPAN_NUMBER}|[0-9]{{15,25}}", value.strip()):
        raise DataError("중판 주문번호 12자리 또는 1688 오더넘버를 입력해 주세요.")
    value = value.strip()
    if len(value) == 12 and not value.startswith(RANDOM_BL_PREFIX):
        try:
            datetime.strptime(value[:8], "%Y%m%d")
        except ValueError:
            raise DataError("중판 주문번호의 날짜를 확인해 주세요.") from None
    return value


def duplicate_order(orders, candidate, *, exact_shop_order=False):
    keys = ("shop_orders",) if exact_shop_order else ("shop_orders", "products", "trackings")
    return any(o["id"] == candidate["id"] or
        any(set(o.get(key, ())) & set(candidate.get(key, ())) for key in keys)
        for o in orders)


def previously_settled_orders(batch):
    orders = batch.orders
    if not orders and batch.sheet_result.get("verified"):
        # Refresh temporarily clears orders but the verified charges can still exist in Sheets.
        snapshots = batch.audit_set.filter(action="원본 다시 조회").order_by("-created_at", "-pk").values_list("detail", flat=True)
        orders = next((record["previous_orders"] for record in snapshots.iterator() if record.get("previous_orders")), [])
    return [order for order in orders if not order.get("billing_hold")]


def check_owner(candidate, batch):
    for other in Batch.objects.exclude(pk=batch.pk).only("bl", "orders", "bulk_lookup", "sheet_result").iterator():
        exact = batch.bulk_lookup or other.bulk_lookup
        known_orders = previously_settled_orders(other) if exact else [order for order in other.orders if not order.get("billing_hold")]
        if duplicate_order(known_orders, candidate, exact_shop_order=exact):
            raise DataError(f"이 주문은 BL {other.bl}에서 이미 정산 중입니다. 중복 청구를 막기 위해 추가하지 않았습니다.")


def merge_source(source, addition):
    return {**source, "children": source["children"] + addition["children"],
            "products": source["products"] + addition["products"]}


def process_manual(batch):
    from django.db import transaction
    number = batch.manual_lookup["number"]
    with Jungpan() as jp:
        addition = jp.collect_order(number)
    if batch.bulk_lookup:
        addition["split_shop_orders"] = True
    candidates = assemble(addition)
    if len(addition["children"]) != 1 or not candidates:
        raise DataError("한 개의 중판 주문서로 확정하지 못했습니다. 중판 주문번호로 다시 조회해 주세요.")
    with transaction.atomic():
        current = Batch.objects.select_for_update().get(pk=batch.pk)
        if current.revision != batch.revision or current.manual_lookup.get("state") != "fetching":
            raise DataError("조회 도중 정산 내역이 바뀌었습니다. 최신 화면에서 다시 추가해 주세요.")
        for candidate in candidates:
            if duplicate_order(current.orders, candidate, exact_shop_order=current.bulk_lookup):
                raise DataError("현재 BL에 이미 포함된 주문입니다. 중복으로 추가하지 않았습니다.")
            check_owner(candidate, current)
            candidate["manual_added"] = True
        added_at = timezone.now().isoformat()
        for child in addition["children"]:
            child.update(manual_added=True, manual_query=number, manual_added_at=added_at)
        current.source = merge_source(current.source, addition)
        current.orders = current.orders + candidates
        current.source_hash = source_fingerprint(current.source)
        current.summary = summarize(current.orders, current.rules)
        current.manual_lookup = {"state": "done", "number": number, "customer": candidates[0]["customer"], "added_at": added_at}
        current.queue_sync()
        current.revision += 1
        current.save()
        Audit.objects.create(batch=current, action="수동 주문 추가 완료", detail={"number": number, "order_id": candidates[0]["id"], "added_at": added_at})
