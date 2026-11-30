import re
from datetime import datetime

from django.utils import timezone

from .domain import DataError, assemble, source_fingerprint, summarize
from .jungpan import Jungpan
from .models import Audit, Batch


def order_number(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:20\d{10}|\d{15,25})", value.strip()):
        raise DataError("중판 주문번호 12자리 또는 1688 오더넘버를 입력해 주세요.")
    value = value.strip()
    if len(value) == 12:
        try:
            datetime.strptime(value[:8], "%Y%m%d")
        except ValueError:
            raise DataError("중판 주문번호의 날짜를 확인해 주세요.") from None
    return value


def duplicate_order(orders, candidate):
    return any(o["id"] == candidate["id"] or
        any(set(o.get(key, ())) & set(candidate.get(key, ())) for key in ("shop_orders", "products", "trackings"))
        for o in orders)


def check_owner(candidate, batch):
    for other in Batch.objects.exclude(pk=batch.pk).only("bl", "orders"):
        if duplicate_order(other.orders, candidate):
            raise DataError(f"이 주문은 BL {other.bl}에서 이미 정산 중입니다. 중복 청구를 막기 위해 추가하지 않았습니다.")


def merge_source(source, addition):
    return {**source, "children": source["children"] + addition["children"],
            "products": source["products"] + addition["products"]}


def process_manual(batch):
    from django.db import transaction
    number = batch.manual_lookup["number"]
    with Jungpan() as jp:
        addition = jp.collect_order(number)
    candidates = assemble(addition)
    if len(candidates) != 1:
        raise DataError("한 개의 중판 주문서로 확정하지 못했습니다. 중판 주문번호로 다시 조회해 주세요.")
    candidate = candidates[0]
    with transaction.atomic():
        current = Batch.objects.select_for_update().get(pk=batch.pk)
        if current.revision != batch.revision or current.manual_lookup.get("state") != "fetching":
            raise DataError("조회 도중 정산 내역이 바뀌었습니다. 최신 화면에서 다시 추가해 주세요.")
        if duplicate_order(current.orders, candidate):
            raise DataError("현재 BL에 이미 포함된 주문입니다. 중복으로 추가하지 않았습니다.")
        check_owner(candidate, current)
        added_at = timezone.now().isoformat()
        for child in addition["children"]:
            child.update(manual_added=True, manual_query=number, manual_added_at=added_at)
        candidate["manual_added"] = True
        current.source = merge_source(current.source, addition)
        current.orders = current.orders + [candidate]
        current.source_hash = source_fingerprint(current.source)
        current.summary = summarize(current.orders, current.rules)
        current.manual_lookup = {"state": "done", "number": number, "customer": candidate["customer"], "added_at": added_at}
        current.queue_sync()
        current.revision += 1
        current.save()
        Audit.objects.create(batch=current, action="수동 주문 추가 완료", detail={"number": number, "order_id": candidate["id"], "added_at": added_at})
