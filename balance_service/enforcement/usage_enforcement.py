# Copyright (c) 2018 University of Chicago
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import collections
import datetime
import json
import logging
import math

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
import requests

from allocations.models import Charge, ChargeBudget
from balance_service.enforcement import exceptions
from balance_service.models import ConfigVariable
from balance_service.utils import su_calculators
from projects.models import Project, ResourceGroup
from projects.util import get_user_by_reference
from util.keycloak_client import KeycloakClient

LOG = logging.getLogger(__name__)

DEFAULT_SU_FACTOR = 1.0
# Allocation property that distinguishes resources of one type for pricing
RESOURCE_CLASS_PROPERTY = {
    "physical:host": "node_type",
    "flavor:instance": "node_type",
    "network": "stitch_provider",
    "device": "machine_name",
}
# Allocation properties that can identify one specific resource
RESOURCE_NAME_PROPERTIES = ["node_name", "name", "uid", "hypervisor_hostname"]

REFERENCE_API_URL = "https://api.chameleoncloud.org"
GPU_NODE_UIDS_CACHE_KEY = "balance_service_gpu_node_uids"
GPU_NODE_UIDS_CACHE_SECONDS = 3600

LeaseEval = collections.namedtuple(
    "LeaseEval", ["project", "user", "region", "duration", "total_su_factor", "amount"]
)

TMP_RESOURCE_ID_PREFIX = "TMP"
TMP_RESOURCE_ID = "{prefix}/{project_id}/{user_id}/{start_date}/{name}"


def dt_hours(dt):
    return dt.total_seconds() / 3600.0


def breakdown_sus(breakdown):
    return sum(item["count"] * item["su_factor"] for item in breakdown)


def debug_lease_reservations(msg, lease):
    for r in lease["reservations"]:
        _r = r.copy()
        _r["num_allocations"] = len(_r.pop("allocations"))
        LOG.debug(f"{msg}: {_r}")


class UsageEnforcer(object):
    def __init__(self, keystone_api_client):
        self.keystone_api = keystone_api_client

    def get_remaining_balance(self, project_id):
        balances = su_calculators.project_balances([project_id])[0]
        remaining = balances["allocated"] - balances["total"]
        LOG.debug(
            "Remaining balance for project {}: {:.2f}".format(project_id, remaining)
        )

        return remaining

    def _get_project_charge_code(self, keystone_project_id):
        """Get project charge code from Keystone"""
        keystone_project = self.keystone_api.get_project(keystone_project_id)
        enforcement_key = "name"

        charge_code = keystone_project.get(enforcement_key)

        if not charge_code:
            raise exceptions.BillingError(
                message=(
                    f"Enforcement attribute '{enforcement_key}' is not defined for "
                    f"project {keystone_project.name} ({keystone_project.id})"
                )
            )

        return charge_code

    def _get_keystone_user(self, keystone_user_id):
        """Get username from Keystone"""
        keystone_user = self.keystone_api.get_user(keystone_user_id)
        username = keystone_user.get("name")
        if not username:
            raise exceptions.BillingError(
                message=(f"Username is not found for {keystone_user_id}")
            )

        return {
            "username": username,
            "email": keystone_user.get("email"),
        }

    def _get_portal_project(self, charge_code):
        return Project.objects.get(charge_code=charge_code)

    def _get_charges_by_reservation(self, resource_id, region):
        return Charge.objects.filter(resource_id=resource_id).filter(region_name=region)

    def get_lease_duration_hrs(self, lease_values):
        start_date = self._date_from_string(lease_values["start_date"])
        end_date = self._date_from_string(lease_values["end_date"])

        return dt_hours(end_date - start_date)

    def _evaluate_lease(self, context, lease_values):
        project_charge_code = self._get_project_charge_code(context["project_id"])
        duration = self.get_lease_duration_hrs(lease_values)
        ks_user = self._get_keystone_user(context["user_id"])

        lease_eval = LeaseEval(
            self._get_portal_project(project_charge_code),
            get_user_by_reference(username=ks_user["username"], email=ks_user["email"]),
            context["region_name"],
            duration,
            None,
            None,
        )
        total_su_factor = self._total_su_factor(lease_values, lease_eval)
        return lease_eval._replace(
            total_su_factor=total_su_factor, amount=duration * total_su_factor
        )

    def get_balance_service_version(self, data):
        """Get the balance service version of the project"""
        keystone_project_id = data["context"]["project_id"]
        project_charge_code = self._get_project_charge_code(keystone_project_id)
        proj = self._get_portal_project(project_charge_code)
        alloc = su_calculators.get_active_allocation(proj)
        if alloc:
            return alloc.balance_service_version
        else:
            return 2

    def _check_usage_against_user_budget(self, user, project, new_charge):
        """Raises error if user charges exceed allocated budget

        Raises:
            exceptions.BillingError:
        """
        try:
            user_budget = ChargeBudget.objects.get(user=user, project=project)
        except ChargeBudget.DoesNotExist:
            # if the default SU budget for project is 0, then there are no limits
            if project.default_su_budget == 0:
                return
            else:
                user_budget = ChargeBudget(
                    user=user, project=project, su_budget=project.default_su_budget
                )
                user_budget.save()
        left = user_budget.su_budget - su_calculators.calculate_user_total_su_usage(
            user, project
        )
        if left < new_charge:
            raise exceptions.BillingError(
                message=(
                    "Reservation for user {} would spend {:.2f} SUs, "
                    "only {:.2f} left in user budget".format(
                        user.username, new_charge, left
                    )
                )
            )

    def check_usage_against_allocation(self, data):
        """Check if we have enough available SUs for this reservation

        Raises a BillingError if we don't have enough available SUs.
        """
        lease = data["lease"]
        lease_eval = self._evaluate_lease(data["context"], lease)
        self._check_gpu_restriction(lease, lease_eval)

        LOG.debug(f"Evaluating new lease request: {lease} ({lease_eval})")
        debug_lease_reservations("New reservation", lease)

        left = self.get_remaining_balance(lease_eval.project.id)

        if left - lease_eval.amount < 0:
            raise exceptions.BillingError(
                message=(
                    "Reservation for project {} would spend {:.2f} SUs, "
                    "only {:.2f} left".format(
                        lease_eval.project.charge_code, lease_eval.amount, left
                    )
                )
            )

        alloc = su_calculators.get_active_allocation(lease_eval.project)
        keycloak_client = KeycloakClient()
        role, scopes = keycloak_client.get_user_project_role_scopes(
            lease_eval.user, lease_eval.project.charge_code
        )
        if role == "member":
            self._check_usage_against_user_budget(
                lease_eval.user, lease_eval.project, lease_eval.amount
            )
        approved_alloc = su_calculators.get_consecutive_approved_allocation(
            lease_eval.project, alloc
        )
        self._check_alloc_expiration_date(lease, alloc, approved_alloc)
        self._check_region_end_date(lease, lease_eval)
        self._check_lease_duration(
            lease, lease_eval, lease["start_date"], lease["end_date"]
        )
        self._check_resource_groups(lease, lease_eval, alloc)
        self._check_su_limits(lease, lease_eval, alloc)

        # create new charges
        for reservation in lease["reservations"]:
            # Use tmp resource id if not given
            resource_id = reservation.get(
                "id",
                TMP_RESOURCE_ID.format(
                    prefix=TMP_RESOURCE_ID_PREFIX,
                    project_id=lease["project_id"],
                    user_id=lease["user_id"],
                    start_date=lease["start_date"],
                    name=lease["name"],
                ),
            )
            breakdown = self.get_reservation_breakdown(reservation, lease_eval)
            new_charge = Charge(
                allocation=alloc,
                user=lease_eval.user,
                region_name=lease_eval.region,
                resource_id=resource_id,
                resource_type=reservation["resource_type"],
                start_time=self._convert_to_localtime(
                    self._date_from_string(lease["start_date"])
                ),
                end_time=self._convert_to_localtime(
                    self._date_from_string(lease["end_date"])
                ),
                hourly_cost=breakdown_sus(breakdown),
                lease_id=reservation.get("lease_id"),
                lease_name=lease["name"],
                breakdown=breakdown,
            )
            new_charge.save()

    def check_usage_against_allocation_update(self, data):
        """Check if we have enough available SUs for update"""
        context = data["context"]
        old_lease = data["current_lease"]
        new_lease = data["lease"]

        old_lease_eval = self._evaluate_lease(context, old_lease)
        new_lease_eval = self._evaluate_lease(context, new_lease)
        self._check_gpu_restriction(new_lease, new_lease_eval)

        LOG.debug(
            (
                "Evaluating lease update request: "
                f"old_lease={old_lease_eval}, new_lease={new_lease_eval}"
            )
        )
        debug_lease_reservations("Old reservation", old_lease)
        debug_lease_reservations("New reservation", new_lease)

        left = self.get_remaining_balance(old_lease_eval.project.id)

        change_amount = new_lease_eval.amount - old_lease_eval.amount

        if change_amount > left:
            raise exceptions.BillingError(
                "Reservation update would spend {:.2f} more SUs, only "
                "{:.2f} left".format(change_amount, left)
            )

        # A lease that hasn't started is checked on its whole new length, as
        # on create. A running lease is checked on how far its end moves.
        if self._date_from_string(old_lease["start_date"]) > timezone.now():
            duration_start = new_lease["start_date"]
        else:
            duration_start = old_lease["end_date"]
        self._check_lease_duration(
            new_lease, new_lease_eval, duration_start, new_lease["end_date"]
        )
        self._check_lease_update_window(old_lease, new_lease, new_lease_eval)

        # create/update charges
        now = timezone.now()
        end_date_changed = old_lease["end_date"] != new_lease["end_date"]
        alloc = su_calculators.get_active_allocation(new_lease_eval.project)
        approved_alloc = su_calculators.get_consecutive_approved_allocation(
            new_lease_eval.project, alloc
        )
        self._check_alloc_expiration_date(new_lease, alloc, approved_alloc)
        self._check_region_end_date(new_lease, new_lease_eval)
        self._check_resource_groups(new_lease, new_lease_eval, alloc)
        self._check_su_limits(
            new_lease,
            new_lease_eval,
            alloc,
            {r["id"] for r in old_lease["reservations"]},
        )
        for reservation in new_lease["reservations"]:
            breakdown = self.get_reservation_breakdown(reservation, new_lease_eval)
            new_hourly_cost = breakdown_sus(breakdown)
            if not end_date_changed:
                # check if hourly_cost changed
                old_reservation = [
                    r for r in old_lease["reservations"] if r["id"] == reservation["id"]
                ]
                old_hourly_cost = None
                if len(old_reservation) > 0:
                    old_reservation = old_reservation[0]
                    old_hourly_cost = self._get_reservation_sus(
                        old_reservation, old_lease_eval
                    )
                if new_hourly_cost == old_hourly_cost:
                    # nothing changed
                    continue
            reservation_charges = self._get_charges_by_reservation(
                reservation["id"], new_lease_eval.region
            )

            # get the ongoing charge
            ongoing_charge = [c for c in reservation_charges if c.end_time > now]
            # should have exactly one ongoing charge
            if len(ongoing_charge) == 1:
                ongoing_charge = ongoing_charge[0]
                ongoing_charge.end_time = now
                ongoing_charge.save()
            else:
                raise exceptions.BillingError(
                    message=(
                        f"Wrong number of ongoing charges for reservation {reservation['id']}"
                    )
                )
            new_charge = Charge(
                allocation=alloc,
                user=new_lease_eval.user,
                region_name=new_lease_eval.region,
                resource_id=reservation["id"],
                resource_type=reservation["resource_type"],
                start_time=max(
                    now,
                    self._convert_to_localtime(
                        self._date_from_string(new_lease["start_date"])
                    ),
                ),
                end_time=self._convert_to_localtime(
                    self._date_from_string(new_lease["end_date"])
                ),
                hourly_cost=new_hourly_cost,
                lease_id=reservation.get("lease_id", old_lease.get("id")),
                lease_name=new_lease.get("name", old_lease.get("name")),
                breakdown=breakdown,
            )
            new_charge.save()

    def stop_charging(self, data):
        """Stop charging SUs"""
        context = data["context"]
        lease = data["lease"]

        lease_eval = self._evaluate_lease(context, lease)

        LOG.debug(f"Stop charging for lease: {lease} ({lease_eval})")
        debug_lease_reservations("Ending reservation", lease)

        now = timezone.now()
        for reservation in lease["reservations"]:
            reservation_charges = self._get_charges_by_reservation(
                reservation["id"], lease_eval.region
            )

            for charge in reservation_charges:
                if charge.end_time > now:
                    charge.end_time = now
                    charge.save()

    def _get_su_factor(self, su_factors, resource, reservation, lease_eval):
        resource_type = reservation["resource_type"]
        class_property = RESOURCE_CLASS_PROPERTY.get(resource_type)
        scope = dict(
            flavor_id=_get_reservation_flavor_id(reservation),
            username=lease_eval.user.username,
            charge_code=lease_eval.project.charge_code,
            region=lease_eval.region,
            resource_type=resource_type,
            resource_class=resource.get(class_property) if class_property else None,
            resource_names={
                str(resource[p]) for p in RESOURCE_NAME_PROPERTIES if resource.get(p)
            },
        )
        su_factor = ConfigVariable.pick_value(su_factors, **scope)
        # Blazar's su_factor is never charged, only compared against portal's to
        # catch resources that are priced in Blazar but not in portal
        blazar_su_factor = resource.get("su_factor")
        if su_factor is None:
            if blazar_su_factor and float(blazar_su_factor) != DEFAULT_SU_FACTOR:
                LOG.warning(
                    f"Blazar overrides su_factor to {blazar_su_factor} for {scope}, "
                    f"but portal does not, using {DEFAULT_SU_FACTOR}"
                )
            return DEFAULT_SU_FACTOR
        return float(su_factor)

    def get_reservation_breakdown(self, reservation, lease_eval):
        """Hourly SUs of a reservation's allocations, grouped by class and rate"""
        resource_type = reservation["resource_type"]
        class_property = RESOURCE_CLASS_PROPERTY.get(resource_type)
        su_factors = list(ConfigVariable.objects.filter(key="su_factor"))
        groups = collections.defaultdict(list)
        # For flavors there is 1 allocation per reservation["amount"]
        for alloc in reservation["allocations"]:
            su_factor = self._get_su_factor(su_factors, alloc, reservation, lease_eval)
            if resource_type == "flavor:instance":
                # What propotion of the host is being used by this reservation
                su_factor *= reservation["vcpus"] / alloc.get(
                    "vcpus", reservation["vcpus"]
                )
            resource_class = alloc.get(class_property) if class_property else None
            groups[resource_class, su_factor].append(alloc)
        return [
            {
                "resource_type": resource_type,
                "resource_class": resource_class,
                "count": len(allocs),
                "su_factor": su_factor,
                "hosts": [
                    {"uid": a["hypervisor_hostname"], "name": a.get("node_name")}
                    for a in allocs
                    if resource_type == "physical:host" and "hypervisor_hostname" in a
                ],
            }
            for (resource_class, su_factor), allocs in groups.items()
        ]

    def _get_reservation_sus(self, reservation, lease_eval):
        return breakdown_sus(self.get_reservation_breakdown(reservation, lease_eval))

    def _total_su_factor(self, lease_values, lease_eval):
        """Gets the total SUs for the lease.
        See https://docs.openstack.org/blazar/latest/admin/usage-enforcement.html#externalservicefilter
        """
        total_su_factor = 0

        for reservation in lease_values["reservations"]:
            total_su_factor += self._get_reservation_sus(reservation, lease_eval)

        return total_su_factor

    def _date_from_string(self, date_string, date_format="%Y-%m-%d %H:%M:%S"):
        try:
            date = datetime.datetime.strptime(date_string, date_format)
        except ValueError:
            # Blazar introduces a new dateformat
            new_date_format = "%Y-%m-%dT%H:%M:%S"
            date = datetime.datetime.strptime(date_string, new_date_format)
        return date.replace(tzinfo=datetime.timezone.utc)

    def _convert_to_localtime(self, utctime):
        utc = utctime.replace(tzinfo=datetime.timezone.utc)
        localtz = utc.astimezone(timezone.get_current_timezone())
        return localtz

    def _check_region_end_date(self, lease, lease_eval):
        timestamp = ConfigVariable.get_value(
            "region_end_date", region=lease_eval.region
        )
        if timestamp is None:
            return
        region_end = datetime.datetime.fromtimestamp(float(timestamp), tz=datetime.timezone.utc)
        lease_end = self._date_from_string(lease["end_date"])
        if lease_end > region_end:
            raise exceptions.BillingError(
                message=(
                    f"Lease end date {lease_end.date()} exceeds retirement "
                    f"date {region_end.date()} for region {lease_eval.region}"
                )
            )

    def _check_gpu_restriction(self, lease, lease_eval):
        blocked = ConfigVariable.get_value(
            "block_gpu",
            username=lease_eval.user.username,
            charge_code=lease_eval.project.charge_code,
            region=lease_eval.region,
        )
        if not blocked:
            return
        gpu_node_uids = cache.get_or_set(
            GPU_NODE_UIDS_CACHE_KEY, _fetch_gpu_node_uids, GPU_NODE_UIDS_CACHE_SECONDS
        )
        # Blazar's hypervisor_hostname is the Ironic node UUID, which the
        # reference API uses as the node uid
        for reservation in lease["reservations"]:
            for resource in reservation["allocations"]:
                if resource.get("hypervisor_hostname") in gpu_node_uids:
                    raise exceptions.BillingError(
                        message=(
                            f"Project {lease_eval.project.charge_code} is not "
                            "permitted to reserve GPU nodes"
                        )
                    )

    def _check_resource_groups(self, lease, lease_eval, alloc):
        if not alloc.limit_resources:
            return
        allowed = {t for g in alloc.resource_groups.all() for t in g.node_types}
        groups = {t: g for g in ResourceGroup.objects.all() for t in g.node_types}
        for reservation in lease["reservations"]:
            for resource in reservation["allocations"]:
                node_type = resource.get("node_type")
                if node_type in groups and node_type not in allowed:
                    raise exceptions.ResourceGroupNotAllocatedError(
                        project=lease_eval.project.charge_code,
                        group=groups[node_type].name,
                    )

    def _check_su_limits(self, lease, lease_eval, alloc, exclude_reservation_ids=()):
        now = timezone.now()
        start = max(now, self._date_from_string(lease["start_date"]))
        end = self._date_from_string(lease["end_date"])
        active_by = now + datetime.timedelta(
            seconds=settings.ENFORCEMENT_ACTIVE_LEASE_BUFFER_SECONDS
        )
        before, after = [], [(start, end, lease_eval.total_su_factor)]
        for c in Charge.objects.filter(
            allocation__project=lease_eval.project, end_time__gt=now
        ):
            # Leases count the SUs they have left to charge, so a running lease
            # counts from now
            charge = (max(c.start_time, now), c.end_time, c.hourly_cost)
            before.append(charge)
            if c.resource_id not in exclude_reservation_ids:
                after.append(charge)

        def usage(leases):
            leases = [(s, e, cost * dt_hours(e - s)) for s, e, cost in leases]
            # fsum doesn't depend on order, so moving a lease compares equal
            pending = math.fsum(sus for s, _, sus in leases if s > active_by)
            # Sweep the lease's window, summing the SUs of leases running at
            # each change. Ends sort before starts at the same time.
            events = []
            for s, e, sus in leases:
                if s < end and e > start:
                    events += [(max(s, start), sus), (e, -sus)]
            held = peak = 0
            peak_time = None
            for time, change in sorted(events):
                held += change
                if held > peak:
                    peak, peak_time = held, time
            return pending, peak, peak_time

        pending, peak, peak_time = usage(after)
        pending_before, peak_before, _ = usage(before)
        project = lease_eval.project.charge_code
        # A project already over a cap, e.g. after it was lowered, can still
        # make changes that don't add to it
        if pending > alloc.max_pending_sus and pending > pending_before:
            raise exceptions.MaxPendingSUsError(
                project=project, sus=pending, limit=alloc.max_pending_sus
            )
        if peak > alloc.max_active_sus and peak > peak_before:
            raise exceptions.MaxActiveSUsError(
                project=project,
                sus=peak,
                time=f"{peak_time:%Y-%m-%d %H:%M} UTC",
                limit=alloc.max_active_sus,
            )

    def _check_alloc_expiration_date(self, lease, alloc, approved_alloc):
        lease_end = self._convert_to_localtime(
            self._date_from_string(lease["end_date"])
        )
        if (approved_alloc and lease_end > approved_alloc.expiration_date) or (
            not approved_alloc and lease_end > alloc.expiration_date
        ):
            raise exceptions.LeasePastExpirationError()

    def _check_lease_duration(self, lease, lease_eval, start_date_str, end_date_str):
        # Note that start_date_str and end_date_str are passed in as parameters
        # to support updates, where the dates are in the new_lease dict
        start_date = self._date_from_string(start_date_str)
        end_date = self._date_from_string(end_date_str)
        max_duration = get_config_value(
            "max_lease_length",
            lease,
            lease_eval,
            default=settings.ENFORCEMENT_MAX_LEASE_LENGTH_SECONDS,
        )
        # we subtract 1 here to account for rounding because we are dealing with floats
        duration = (end_date - start_date).total_seconds() - 1
        if duration > max_duration:
            raise exceptions.MaxLeaseDurationError(
                lease_duration=duration,
                max_duration=max_duration,
            )

    def _check_lease_update_window(self, old_lease, new_lease, new_lease_eval):
        old_start_date = self._date_from_string(old_lease["start_date"])
        old_end_date = self._date_from_string(old_lease["end_date"])
        new_end_date = self._date_from_string(new_lease["end_date"])

        # If lease is not being extended, no need to check
        if old_end_date >= new_end_date and old_start_date >= self._date_from_string(
            new_lease["start_date"]
        ):
            return

        # If lease hasn't started yet, no need to check
        update_at = timezone.now()
        if old_start_date > update_at:
            return

        # Only permit update within extension window or 2/7ths of max lease duration
        # e.g. for a 7 day max lease, permit update within 2 days of end, but for
        # a 28 day lease, permit update within 8 days of end.
        extension_window = get_config_value(
            "lease_update_window",
            new_lease,
            new_lease_eval,
            default=settings.ENFORCEMENT_LEASE_UPDATE_WINDOW_SECONDS,
        )
        min_window = old_end_date - datetime.timedelta(seconds=int(extension_window))
        max_duration = get_config_value(
            "max_lease_length",
            new_lease,
            new_lease_eval,
            default=settings.ENFORCEMENT_MAX_LEASE_LENGTH_SECONDS,
        )
        min_window_percent = old_end_date - datetime.timedelta(
            seconds=int(max_duration * 2 / 7)
        )
        # We must update before at least 1 of the windows
        if not (update_at > min_window or update_at > min_window_percent):
            raise exceptions.MaxLeaseUpdateWindowException(
                extension_window=extension_window
            )


def _get_reservation_flavor_id(reservation):
    # Blazar stores original flavor details in resource properties
    if reservation["resource_type"] == "flavor:instance":
        try:
            properties = json.loads(reservation["resource_properties"])
            return properties.get("id")
        except (KeyError, AttributeError, json.JSONDecodeError):
            return None
    return None


def get_config_value(key, lease, lease_eval, default):
    # Use the minimum value among all reservations
    min_value = None
    for reservation in lease["reservations"]:
        resource_type = reservation["resource_type"]
        flavor_id = (
            _get_reservation_flavor_id(reservation)
            if resource_type == "flavor:instance"
            else None
        )
        v = ConfigVariable.get_value(
            key,
            flavor_id=flavor_id,
            username=lease_eval.user.username,
            charge_code=lease_eval.project.charge_code,
            region=lease_eval.region,
        )
        if min_value is None or (v is not None and v < min_value):
            min_value = v
    if min_value is not None:
        return min_value
    return default


def _fetch_gpu_node_uids():
    uids = set()
    while True:
        page = requests.get(
            f"{REFERENCE_API_URL}/nodes/search",
            params={"gpu": "true", "limit": 500, "offset": len(uids)},
            timeout=10,
        ).json()
        uids.update(node["uid"] for node in page["items"])
        if not page["items"] or len(uids) >= page["total"]:
            return uids
