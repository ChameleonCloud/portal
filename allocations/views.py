from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import validators
from django.core.exceptions import ValidationError
from django.http import HttpResponse, JsonResponse, HttpResponseForbidden
from django.contrib.auth.decorators import login_required, user_passes_test
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.timesince import timesince, timeuntil
from django.views.decorators.http import require_GET
from allocations.models import Charge
from balance_service.enforcement.usage_enforcement import (
    LeaseEval,
    UsageEnforcer,
    breakdown_sus,
)
from balance_service.utils import su_calculators
from chameleon.decorators import allow_cross_origin
from projects.models import Project
from util.keycloak_client import KeycloakClient
from util.project_allocation_mapper import ProjectAllocationMapper

import logging
import json

logger = logging.getLogger(__name__)


def allocation_admin_or_superuser(user):
    if user:
        logger.debug(
            "If user has allocation admin role: %s",
            user.groups.filter(name="Allocation Admin").count(),
        )
        return (
            user.groups.filter(name="Allocation Admin").count() == 1
        ) or user.is_superuser
    return False



def view_project(request, charge_code):
    provided_token = request.GET.get("token") if request.GET.get("token") else None
    stored_token = getattr(settings, "PROJECT_ALLOCATION_DETAILS_TOKEN", None)
    if not provided_token or not stored_token or provided_token != stored_token:
        logger.error("Project allocation api Access Token validation failed")
        return HttpResponseForbidden()

    try:
        project = Project.objects.get(charge_code=charge_code)
    except Project.DoesNotExist:
        return JsonResponse({"error": "Project not found"}, status=404)

    is_waiting = project.allocations.filter(
        status__in=["pending", "approved", "waiting"]
    ).exists()
    is_active = project.allocations.filter(status="active").exists()
    furthest_allocation = project.allocations.order_by("-expiration_date").first()
    data = {
        "charge_code": project.charge_code,
        "nickname": project.nickname,
        "pi": project.pi.email,
        "status": furthest_allocation.status,
        "expiration_date": furthest_allocation.expiration_date,
        "is_active": is_active,
        "has_pending_allocation": is_waiting,
    }
    return JsonResponse(data)


def _not_logged_in():
    return JsonResponse({"error": "Not logged in"}, status=401)


def _project_summaries(request):
    """The user's projects, with their current allocations or else the last one"""
    projects = ProjectAllocationMapper(request).get_user_projects(
        request.user, alloc_status=["active", "approved", "pending", "inactive"]
    )

    def summary(p):
        # Allocations are newest first, so without a current one the first is
        # the last to expire
        current = [a for a in p["allocations"] if a["status"] != "Inactive"]
        return {
            "id": p["id"],
            "charge_code": p["chargeCode"],
            "title": p["title"],
            "nickname": p["nickname"],
            "allocations": [
                {
                    "status": a["status"].lower(),
                    "start": a["start"],
                    "end": a["end"],
                    "allocated": a["computeAllocated"],
                    "used": a["computeUsed"],
                    "encumbered": a["computePending"],
                }
                for a in current or p["allocations"][:1]
            ],
        }

    return [summary(p) for p in projects]


@allow_cross_origin
@require_GET
def allocations_summary(request):
    if not request.user.is_authenticated:
        return _not_logged_in()
    return JsonResponse({"projects": _project_summaries(request)})


def _lease_summaries(user):
    """Leases in the user's projects that haven't ended or ended this week"""
    charge_codes = KeycloakClient().get_user_projects_by_user(user)
    charges = (
        Charge.objects.filter(
            allocation__project__charge_code__in=charge_codes,
            end_time__gte=timezone.now() - timedelta(days=7),
        )
        .select_related("allocation__project", "user")
        .order_by("start_time")
    )
    leases = {}
    for charge in charges:
        lease = leases.setdefault(
            charge.lease_id or charge.resource_id,
            {
                "id": charge.lease_id,
                "name": charge.lease_name,
                "project": charge.allocation.project.charge_code,
                "owner": charge.user.username,
                "region": charge.region_name,
                "start": charge.start_time,
                "end": charge.end_time,
                "total_sus": 0,
                "used_sus": 0,
                "reservations": {},
            },
        )
        lease["end"] = max(lease["end"], charge.end_time)
        lease["total_sus"] += su_calculators.get_total_sus(charge)
        lease["used_sus"] += su_calculators.get_used_sus(charge)
        # Charges are in start order, so the last one has the current rate
        lease["reservations"][charge.resource_id] = {
            "id": charge.resource_id,
            "resource_type": charge.resource_type,
            "hourly_cost": charge.hourly_cost,
            "breakdown": charge.breakdown,
        }
    for lease in leases.values():
        lease["reservations"] = list(lease["reservations"].values())
    return list(leases.values())


@allow_cross_origin
@require_GET
def allocations_estimate(request):
    """SUs a lease would cost, priced the way enforcement charges it"""
    try:
        region = request.GET["region"]
        hours = float(request.GET["hours"])
        reservations = [
            {
                "resource_type": "physical:host",
                "allocations": [{"node_type": node_type}] * int(count),
            }
            for node_type, _, count in (
                host.rpartition(":") for host in request.GET.getlist("host")
            )
        ]
        networks = int(request.GET.get("networks", 0))
    except (KeyError, ValueError):
        return JsonResponse(
            {"error": "Expected region, hours and host=<node_type>:<count>"},
            status=400,
        )
    if networks:
        reservations.append(
            {"resource_type": "network", "allocations": [{}] * networks}
        )

    project = Project()
    charge_code = request.GET.get("project")
    if charge_code:
        if not request.user.is_authenticated:
            return _not_logged_in()
        if charge_code not in KeycloakClient().get_user_projects_by_user(request.user):
            return JsonResponse({"error": f"Not a member of {charge_code}"}, status=403)
        project = Project.objects.get(charge_code=charge_code)

    enforcer = UsageEnforcer(None)
    lease_eval = LeaseEval(project, request.user, region, hours, None, None)
    breakdown = [
        item
        for reservation in reservations
        for item in enforcer.get_reservation_breakdown(reservation, lease_eval)
    ]
    hourly_sus = breakdown_sus(breakdown)
    data = {
        "breakdown": breakdown,
        "hourly_sus": hourly_sus,
        "total_sus": hourly_sus * hours,
    }
    alloc = project.pk and su_calculators.get_active_allocation(project)
    if alloc:
        approved = su_calculators.get_consecutive_approved_allocation(project, alloc)
        data["remaining_sus"] = enforcer.get_remaining_balance(project.id)
        data["allocation_end"] = (approved or alloc).expiration_date
    return JsonResponse(data)


ALLOCATION_STATUSES = ["active", "approved", "pending", "inactive"]
LEASE_STATUSES = ["active", "pending", "completed"]
RESOURCE_LABELS = {
    "physical:host": "host",
    "flavor:instance": "VM",
    "network": "network segment",
    "virtual:floatingip": "floating IP",
    "device": "device",
}


def _lease_items(lease):
    """A lease's hourly cost, one row per resource class and rate"""
    items = []
    for r in lease["reservations"]:
        label = RESOURCE_LABELS.get(r["resource_type"], r["resource_type"])
        if not r["breakdown"]:
            items.append(
                {
                    "resource": f"{label} reservation",
                    "hosts": "",
                    "rate": None,
                    "subtotal": r["hourly_cost"],
                }
            )
        for item in r["breakdown"] or []:
            # A VM's resource class is the node type of the host it runs on
            name = (
                item["resource_class"]
                if item["resource_class"] and r["resource_type"] != "flavor:instance"
                else label
            )
            items.append(
                {
                    "resource": f"{item['count']} × {name}",
                    "hosts": ", ".join(h["name"] or h["uid"] for h in item["hosts"]),
                    "rate": item["su_factor"],
                    "subtotal": item["count"] * item["su_factor"],
                }
            )
    return items


def _lease_timing(lease, now):
    """The lease's status, and how long until it starts or ends, or since it ended"""
    if lease["end"] <= now:
        return "completed", timesince(lease["end"], now, depth=2)
    if lease["start"] > now:
        return "pending", timeuntil(lease["start"], now, depth=2)
    return "active", timeuntil(lease["end"], now, depth=2)


@login_required
def usage(request):
    now = timezone.now()
    leases = defaultdict(list)
    for lease in _lease_summaries(request.user):
        lease["status"], lease["relative"] = _lease_timing(lease, now)
        lease["hours"] = (lease["end"] - lease["start"]) / timedelta(hours=1)
        lease["encumbered_sus"] = lease["total_sus"] - lease["used_sus"]
        lease["hourly_sus"] = sum(r["hourly_cost"] for r in lease["reservations"])
        lease["items"] = _lease_items(lease)
        leases[lease["project"]].append(lease)

    recent, inactive = [], []
    for p in _project_summaries(request):
        allocations = sorted(
            p["allocations"], key=lambda a: ALLOCATION_STATUSES.index(a["status"])
        )
        for alloc in allocations:
            alloc["start"] = alloc["start"] and parse_datetime(alloc["start"])
            alloc["end"] = alloc["end"] and parse_datetime(alloc["end"])
        a = p["allocation"] = allocations[0] if allocations else None
        p["other_allocations"] = allocations[1:]
        if a and a["status"] == "active":
            p["sus_left"] = a["allocated"] - a["used"] - a["encumbered"]
            days_left = a["end"] and (a["end"] - now).days
            if days_left is not None and 0 <= days_left < 30:
                p["expires_in_days"] = days_left
        p["leases"] = sorted(
            leases[p["charge_code"]],
            key=lambda lease: (LEASE_STATUSES.index(lease["status"]), lease["start"]),
        )
        p["completed_leases"] = sum(
            lease["status"] == "completed" for lease in p["leases"]
        )
        p["hourly_sus"] = sum(
            lease["hourly_sus"] for lease in p["leases"] if lease["status"] == "active"
        )
        recently_active = any(
            alloc["status"] != "inactive"
            or (alloc["end"] and alloc["end"] > now - timedelta(days=30))
            for alloc in allocations
        )
        (recent if recently_active else inactive).append(p)

    return render(
        request,
        "allocations/usage.html",
        {"projects": recent, "inactive_projects": inactive},
    )


@login_required
@user_passes_test(allocation_admin_or_superuser, login_url="/admin/")
def approval(request):
    resp = {}
    errors = {}
    status = ""
    if request.POST:
        mapper = ProjectAllocationMapper(request)
        data = json.loads(request.body)
        data["reviewer"] = request.user.username
        data["reviewerId"] = request.user.id
        logger.info("Allocation approval requested by admin: %s", request.user)
        logger.info("Allocation approval request data: %s", json.dumps(data))
        validate_datestring = validators.RegexValidator(r"^\d{4}-\d{2}-\d{2}$")
        if not data["decisionSummary"]:
            errors["decisionSummary"] = "Decision Summary is required."

        if not data["status"]:
            errors["status"] = "Status is required. "
        elif not data["status"] in [
            "Pending",
            "pending",
            "Approved",
            "approved",
            "Rejected",
            "rejected",
            "Waiting",
            "waiting",
        ]:
            errors["status"] = (
                'Status must be "Pending", "pending", "Approved", "approved", "Rejected", "rejected"'
            )
        else:
            if data["start"]:
                try:
                    validate_datestring(data["start"])
                except ValidationError:
                    errors["start"] = (
                        'Start date must be a valid date string e.g. "2015-05-20" .'
                    )
            elif data["status"].lower() == "approved":
                errors["start"] = "Start date is required."

            if data["end"]:
                try:
                    validate_datestring(data["end"])
                except ValidationError:
                    errors["end"] = (
                        'Start date must be a valid date string e.g. "2015-05-20" .'
                    )
            elif data["status"].lower() == "approved":
                errors["end"] = "Start date is required."

        if data["computeAllocated"]:
            try:
                data["computeAllocated"] = int(data["computeAllocated"])
            except ValueError:
                errors["computeAllocated"] = "Compute Allocated must be a number."

        if not data["project"]:
            errors["project"] = "Project charge code is required."

        if data["reviewerId"]:
            try:
                data["reviewerId"] = int(data["reviewerId"])
            except ValueError:
                errors["reviewerId"] = "Reviewer id must be number."
        else:
            errors["reviewerId"] = "Reviewer id is required."

        if data["dateReviewed"]:
            try:
                validate_datestring(data["dateReviewed"])
            except ValidationError:
                errors["dateReviewed"] = (
                    'Reviewed date must be a valid date string e.g. "2015-05-20" .'
                )
        else:
            errors["dateReviewed"] = "Reviewed date is required."
        if len(errors) == 0:
            # source
            data["source"] = "Chameleon"

            try:
                mapper.allocation_approval(data, request.get_host())
                status = "success"
            except Exception as e:
                logger.exception("Error processing allocation approval.")
                status = "error"
                errors["message"] = (
                    "An unexpected error occurred. If this problem persists please create a help ticket."
                )

        else:
            logger.info("Request data failed validation. %s", list(errors.values()))
            status = "error"

    else:
        status = "error"
        errors["message"] = "Only POST method allowed."
    resp["status"] = status
    resp["errors"] = errors
    return HttpResponse(json.dumps(resp), content_type="application/json")


@login_required
@user_passes_test(allocation_admin_or_superuser, login_url="/admin/")
def contact(request):
    resp = {}
    errors = {}
    status = ""
    if request.POST:
        mapper = ProjectAllocationMapper(request)
        data = json.loads(request.body)
        data["rt"]["owner"] = request.user.username

        if data["allocation"]["status"] not in ["Pending", "pending"]:
            errors["allocation"] = "Contacting PI when allocation is pending."

        if len(errors) == 0:
            try:
                mapper.contact_pi_via_rt(data)
                status = "success"
            except Exception:
                logger.exception("Error contacting PI.")
                status = "error"
                errors["message"] = (
                    "An unexpected error occurred. If this problem persists please create a help ticket."
                )

        else:
            logger.info("Request data failed validation. %s", list(errors.values()))
            status = "error"

    else:
        status = "error"
        errors["message"] = "Only POST method allowed."
    resp["status"] = status
    resp["errors"] = errors
    return HttpResponse(json.dumps(resp), content_type="application/json")

