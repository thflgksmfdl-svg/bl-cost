import uuid
from django.conf import settings
from django.db import models
from django.utils import timezone


class MonthlyExchangeRate(models.Model):
    month = models.CharField(max_length=7, primary_key=True)
    rate = models.DecimalField(max_digits=13, decimal_places=6)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "blcost_monthly_exchange_rate"


class ReceivingInspection(models.Model):
    order_id = models.CharField(max_length=12, primary_key=True)
    order_version = models.CharField(max_length=64)
    evidence_version = models.CharField(max_length=64)
    result = models.JSONField()
    reviewed_at = models.DateTimeField(default=timezone.now)
    shipping_state = models.CharField(max_length=12, blank=True)
    shipping_note = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "blcost_receiving_inspection"


class Batch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bl = models.CharField(max_length=12, unique=True)
    bulk_lookup = models.BooleanField(default=False)
    hidden_from_history = models.BooleanField(default=False)
    state = models.CharField(max_length=20, default="queued", db_index=True)
    progress = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    source = models.JSONField(default=dict)
    manual_lookup = models.JSONField(default=dict)
    manual_resolution = models.JSONField(default=dict)
    orders = models.JSONField(default=list)
    rules = models.JSONField(default=dict)
    summary = models.JSONField(default=dict)
    sheet_plan = models.JSONField(default=dict)
    sheet_result = models.JSONField(default=dict)
    source_hash = models.CharField(max_length=64, blank=True)
    revision = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="batches")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="approvals")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    approved_at = models.DateTimeField(null=True)
    collected_at = models.DateTimeField(null=True)

    def queue_sync(self, actor=None):
        self.state, self.error, self.sheet_plan = "approved", "", {}
        self.approved_by, self.approved_at = actor, timezone.now()

    class Meta:
        db_table = "blcost_batch"
        ordering = ["-created_at"]


class Audit(models.Model):
    batch = models.ForeignKey(Batch, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=40)
    detail = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "blcost_audit"


class LoginAttempt(models.Model):
    key = models.CharField(max_length=64, unique=True)
    count = models.PositiveIntegerField(default=0)
    since = models.DateTimeField()

    class Meta:
        db_table = "blcost_login_attempt"


class ReportSnapshot(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    state = models.CharField(max_length=20, default="queued")
    source = models.JSONField(default=dict)
    data = models.JSONField(default=dict)
    backup = models.JSONField(default=dict)
    receipt = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    requested_at = models.DateTimeField(default=timezone.now)
    synced_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "blcost_report_snapshot"
