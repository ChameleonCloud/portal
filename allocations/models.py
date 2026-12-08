import logging

from django.conf import settings
from django.db import models
from django.core.validators import MinValueValidator
from projects.models import Project, ResourceGroup, Tier
from util.consts import allocation

logger = logging.getLogger("allocations")


def _format_date(dateobj):
    return dateobj.strftime(allocation.JSON_DATE_FORMAT) if dateobj else None


class Allocation(models.Model):
    STATUS = (
        ("inactive", "expired or overused"),
        ("active", "active"),
        ("pending", "waiting for review decision"),
        ("waiting", "collecting more information from the PI"),
        ("rejected", "rejected"),
        ("approved", "approved but not active"),
    )
    project = models.ForeignKey(
        Project, related_name="allocations", on_delete=models.CASCADE
    )
    status = models.CharField(max_length=50, blank=False, choices=STATUS)
    justification = models.TextField(null=True)
    requestor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="allocation_requestor",
        null=True,
        on_delete=models.CASCADE,
    )
    date_requested = models.DateTimeField()
    decision_summary = models.TextField(null=True)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="allocation_reviewer",
        null=True,
        on_delete=models.CASCADE,
    )
    date_reviewed = models.DateTimeField(null=True)
    expiration_date = models.DateTimeField(null=True)
    expiration_warning_issued = models.DateTimeField(null=True)
    su_requested = models.FloatField()
    start_date = models.DateTimeField(null=True)
    su_allocated = models.FloatField(null=True)
    su_used = models.FloatField(null=True)
    balance_service_version = models.IntegerField(default=2, null=False)
    low_allocation_warning_issued = models.DateTimeField(null=True)
    ticket_id = models.CharField(max_length=100, null=True, blank=True)
    tier = models.ForeignKey(Tier, null=True, blank=True, on_delete=models.SET_NULL)
    max_pending_sus = models.PositiveIntegerField(
        "Max SUs in leases not yet started", default=3000
    )
    max_active_sus = models.PositiveIntegerField(
        "Max SUs in leases running at once", default=6000
    )
    limit_resources = models.BooleanField(
        "Limit leases to resource groups",
        default=True,
        help_text="Off lets leases use any node, as for allocations from before "
        "resource groups.",
    )
    resource_groups = models.ManyToManyField(ResourceGroup, blank=True)

    # Not stored, used by ProjectAllocationMapper
    su_pending = 0

    def __str__(self):
        start = self.start_date.date() if self.start_date else "?"
        end = self.expiration_date.date() if self.expiration_date else "?"
        return f"{self.project} alloc {self.id} {self.status} ({start} - {end})"

    def as_dict(self):
        return Allocation.to_dict(self)

    @classmethod
    def to_dict(cls, alloc):
        return {
            "computeUsed": alloc.su_used or 0,
            "computePending": alloc.su_pending,
            "computeAllocated": alloc.su_allocated,
            "computeRequested": alloc.su_requested,
            "dateRequested": _format_date(alloc.date_requested),
            "dateReviewed": _format_date(alloc.date_reviewed),
            "decisionSummary": alloc.decision_summary,
            "end": _format_date(alloc.expiration_date),
            "id": alloc.id,
            "justification": alloc.justification,
            "memoryUsed": 0,
            "memoryAllocated": 0,
            "memoryRequested": 0,
            "project": alloc.project.charge_code,
            "projectId": -1,
            "requestor": alloc.requestor.username if alloc.requestor else None,
            "requestorId": alloc.requestor_id,
            "resource": "Chameleon",
            "resourceId": 0,
            "reviewer": alloc.reviewer.username if alloc.reviewer else None,
            "reviewerId": alloc.reviewer_id,
            "start": _format_date(alloc.start_date),
            "status": alloc.status.capitalize(),
            "storageUsed": 0,
            "storageAllocated": 0,
            "storageRequested": 0,
        }


class Charge(models.Model):
    allocation = models.ForeignKey(
        Allocation, related_name="charges", on_delete=models.CASCADE
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="charges",
        on_delete=models.CASCADE,
    )
    region_name = models.TextField(blank=False)
    resource_id = models.TextField(blank=False)
    resource_type = models.TextField(blank=False)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField(null=True)
    hourly_cost = models.FloatField()
    lease_id = models.TextField(null=True, blank=True)
    lease_name = models.TextField(null=True, blank=True)
    breakdown = models.JSONField(null=True, blank=True)

    def __str__(self):
        return f"{self.allocation.project}: {self.start_time}-{self.end_time}"


class ChargeBudget(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="projectbudgets",
        on_delete=models.CASCADE,
    )
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    su_budget = models.IntegerField(default=0, validators=[MinValueValidator(0)])

    class Meta:
        unique_together = (
            "user",
            "project",
        )
