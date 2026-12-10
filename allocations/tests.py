import json
import logging
import time

from datetime import timedelta
from unittest import mock

from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.contrib.auth import get_user_model

from balance_service.models import ConfigVariable
from projects.models import PITier, Project, ResourceGroup, Tier
from util.keycloak_client import KeycloakClient
from util.project_allocation_mapper import ProjectAllocationMapper

from allocations import tasks
from allocations.models import Allocation, Charge

LOG = logging.getLogger(__name__)


class StatusTests(TestCase):
    def setUp(self):
        User = get_user_model()

        self.test_requestor = User.objects.create_user(
            username="test_requestor",
            password="test_password",
        )

        self.test_reviewer = User.objects.create_user(
            username="test_reviewer",
            password="test_password",
        )

        self.test_project = Project(
            tag=None,
            automatically_tagged=False,
            description="This is a test project for allocations.",
            pi=self.test_requestor,
            title="Test Project",
            nickname="test_project",
            charge_code="TEST123",
        )

        self.test_project.save()

    def tearDown(self):
        self.test_requestor.delete()
        self.test_reviewer.delete()
        self.test_project.delete()

    @mock.patch.object(
        KeycloakClient,
        "_lookup_group",
        return_value={"attributes": {"has_active_allocation": False}},
    )
    @mock.patch.object(KeycloakClient, "update_project", return_value=None)
    def test_deactivate_active_allocation(self, update_project_mock, lookup_group_mock):
        """Tests whether deactivate_active_allocation()
        updates an active allocation's status to inactive
        """
        test_active_allocation = Allocation(
            project=self.test_project,
            status="active",
            justification="This is a test allocation.",
            requestor=self.test_requestor,
            date_requested=timezone.now(),
            decision_summary="Test decision summary.",
            reviewer=self.test_reviewer,
            date_reviewed=timezone.now(),
            expiration_date=timezone.now(),
            su_requested=100.0,
            start_date=timezone.now(),
            su_allocated=50.0,
            su_used=25.0,
            balance_service_version=2,
        )
        sample_dict = {"has_active_allocation": False}
        sample_dict.get("has_active_allocation")
        tasks._deactivate_allocation(test_active_allocation)

        update_project_mock.assert_called_once_with(
            test_active_allocation.project.charge_code, has_active_allocation="false"
        )
        lookup_group_mock.assert_called_once_with(
            test_active_allocation.project.charge_code
        )

        self.assertEqual(test_active_allocation.status, "inactive")

    @mock.patch.object(
        KeycloakClient,
        "_lookup_group",
        return_value={"attributes": {"has_active_allocation": False}},
    )
    @mock.patch.object(KeycloakClient, "update_project", return_value=None)
    def test_deactivate_inactive_allocation(
        self, update_project_mock, lookup_group_mock
    ):
        """Tests whether deactivate_active_allocation() does not update
        an inactive allocation's status
        """
        test_inactive_allocation = Allocation(
            project=self.test_project,
            status="inactive",
            justification="This is a test allocation.",
            requestor=self.test_requestor,
            date_requested=timezone.now(),
            decision_summary="Test decision summary.",
            reviewer=self.test_reviewer,
            date_reviewed=timezone.now(),
            expiration_date=timezone.now(),
            su_requested=100.0,
            start_date=timezone.now(),
            su_allocated=50.0,
            su_used=25.0,
            balance_service_version=2,
        )
        sample_dict = {"has_active_allocation": False}
        sample_dict.get("has_active_allocation")
        tasks._deactivate_allocation(test_inactive_allocation)

        update_project_mock.assert_called_once_with(
            test_inactive_allocation.project.charge_code, has_active_allocation="false"
        )
        lookup_group_mock.assert_called_once_with(
            test_inactive_allocation.project.charge_code
        )

        self.assertEqual(test_inactive_allocation.status, "inactive")

    def test_deactivate_multiple_allocations_of_projects(self):
        """Tests whether deactivate_multiple_active_allocations_of_projects()
        deactivates all allocations but the latest expiry date one
        """
        test_project_multiple_alloc = Project(
            tag=None,  # You can set the tag if necessary
            automatically_tagged=False,
            description="This is a test project for allocations.",
            pi=self.test_requestor,  # Replace my_user with an actual User instance
            title="Multiple Alloc Project",
            nickname="multiple_alloc_project",
            charge_code="multiple_alloc",  # You can set a unique charge code
        )

        test_project_multiple_alloc.save()

        test_active_allocation_1 = Allocation(
            project=test_project_multiple_alloc,
            status="active",
            justification="later alloc",
            requestor=self.test_requestor,
            date_requested=timezone.now(),
            decision_summary="Test decision summary.",
            reviewer=self.test_reviewer,
            date_reviewed=timezone.now(),
            expiration_date=timezone.now() + timedelta(hours=1, minutes=0),
            su_requested=100.0,
            start_date=timezone.now(),
            su_allocated=50.0,
            su_used=25.0,
            balance_service_version=2,
        )

        test_active_allocation_2 = Allocation(
            project=test_project_multiple_alloc,
            status="active",
            justification="earlier alloc",
            requestor=self.test_requestor,
            date_requested=timezone.now(),
            decision_summary="Test decision summary.",
            reviewer=self.test_reviewer,
            date_reviewed=timezone.now(),
            expiration_date=timezone.now(),
            su_requested=100.0,
            start_date=timezone.now(),
            su_allocated=50.0,
            su_used=25.0,
            balance_service_version=2,
        )

        test_active_allocation_1.save()
        test_active_allocation_2.save()

        tasks.deactivate_multiple_active_allocations_of_projects()

        inactive_allocs = Allocation.objects.filter(project=test_project_multiple_alloc)

        passed_assertions = 0
        for alloc in inactive_allocs:
            if alloc.justification == "earlier alloc":
                self.assertEqual(alloc.status, "inactive")
                passed_assertions += 1
                alloc.delete()
            if alloc.justification == "later alloc":
                self.assertEqual(alloc.status, "active")
                passed_assertions += 1
                alloc.delete()

        test_project_multiple_alloc.delete()

        self.assertEqual(passed_assertions, 2)

    @mock.patch.object(
        KeycloakClient,
        "_lookup_group",
        return_value={"attributes": {"has_active_allocation": True}},
    )
    @mock.patch.object(KeycloakClient, "update_project", return_value=None)
    def test_active_approved_allocations(self, update_project_mock, lookup_group_mock):
        """Tests that active_approved_allocations() changes the status of
        approved allocations to active
        """
        test_approved_allocation = Allocation(
            project=self.test_project,
            status="approved",
            justification="approved alloc",
            requestor=self.test_requestor,
            date_requested=timezone.now(),
            decision_summary="Test decision summary.",
            reviewer=self.test_reviewer,
            date_reviewed=timezone.now(),
            expiration_date=timezone.now(),
            su_requested=100.0,
            start_date=timezone.now(),
            su_allocated=50.0,
            su_used=25.0,
            balance_service_version=2,
        )

        test_approved_allocation.save()
        tasks.active_approved_allocations()

        test_allocations = Allocation.objects.filter(
            project=self.test_project, justification="approved alloc"
        )

        update_project_mock.assert_called_once_with(
            test_approved_allocation.project.charge_code, has_active_allocation="true"
        )
        lookup_group_mock.assert_called_once_with(
            test_approved_allocation.project.charge_code
        )

        for alloc in test_allocations:
            self.assertEqual(alloc.status, "active")
            alloc.delete()

        test_approved_allocation.delete()

    @mock.patch.object(
        KeycloakClient,
        "_lookup_group",
        return_value={"attributes": {"has_active_allocation": False}},
    )
    @mock.patch.object(KeycloakClient, "update_project", return_value=None)
    def test_nonapproved_active_approved_allocation(
        self, update_project_mock, lookup_group_mock
    ):
        """Tests that active_approved_allocations() does not change
        the status of non-approved allocations
        """
        test_nonapproved_allocation = Allocation(
            project=self.test_project,
            status="pending",
            justification="pending alloc",
            requestor=self.test_requestor,
            date_requested=timezone.now(),
            decision_summary="Test decision summary.",
            reviewer=self.test_reviewer,
            date_reviewed=timezone.now(),
            expiration_date=timezone.now() + timedelta(hours=1, minutes=0),
            su_requested=100.0,
            start_date=timezone.now(),
            su_allocated=50.0,
            su_used=25.0,
            balance_service_version=2,
        )

        test_nonapproved_allocation.save()
        tasks.active_approved_allocations()

        test_allocations = Allocation.objects.filter(
            project=self.test_project, justification="pending alloc"
        )

        for alloc in test_allocations:
            self.assertEqual(alloc.status, "pending")
            alloc.delete()

        update_project_mock.assert_not_called()
        lookup_group_mock.assert_not_called()

        test_nonapproved_allocation.delete()


class ExpireTests(TestCase):
    def setUp(self):
        User = get_user_model()

        self.test_requestor = User.objects.create_user(
            username="test_requestor",
            password="test_password",
        )

        self.test_reviewer = User.objects.create_user(
            username="test_reviewer",  # Replace with the desired username
            password="test_password",  # Replace with the desired password
        )

        self.test_project = Project(
            tag=None,  # You can set the tag if necessary
            automatically_tagged=False,
            description="This is a test project for allocations.",
            pi=self.test_requestor,  # Replace my_user with an actual User instance
            title="Test Project",
            nickname="test_project",
            charge_code="TEST123",  # You can set a unique charge code
        )

        self.test_project.save()

    def tearDown(self):
        self.test_requestor.delete()
        self.test_reviewer.delete()
        self.test_project.delete()

    @mock.patch.object(
        KeycloakClient,
        "_lookup_group",
        return_value={"attributes": {"has_active_allocation": False}},
    )
    @mock.patch.object(KeycloakClient, "update_project", return_value=None)
    def test_expire_expired_alloc_allocations(
        self, update_project_mock, lookup_group_mock
    ):
        """Tests that expore_allocations() changes the status
        of all expired allocations to inactive
        """
        test_expired_allocation = Allocation(
            project=self.test_project,
            status="active",
            justification="expired allocation",
            requestor=self.test_requestor,
            date_requested=timezone.now(),
            decision_summary="Test decision summary.",
            reviewer=self.test_reviewer,
            date_reviewed=timezone.now(),
            expiration_date=timezone.now() - timedelta(hours=1, minutes=0),
            su_requested=100.0,
            start_date=timezone.now(),
            su_allocated=50.0,
            su_used=25.0,
            balance_service_version=2,
        )

        test_expired_allocation.save()

        tasks.expire_allocations()

        update_project_mock.assert_called_once_with(
            test_expired_allocation.project.charge_code, has_active_allocation="false"
        )
        lookup_group_mock.assert_called_once_with(
            test_expired_allocation.project.charge_code
        )

        expired_allocations = Allocation.objects.filter(
            project=self.test_project,
            justification="expired allocation",
            expiration_date__lte=timezone.now(),
        )

        for alloc in expired_allocations:
            self.assertTrue(alloc.status, "inactive")
            alloc.delete()

    @mock.patch.object(
        KeycloakClient,
        "_lookup_group",
        return_value={"attributes": {"has_active_allocation": False}},
    )
    @mock.patch.object(KeycloakClient, "update_project", return_value=None)
    def test_expire_non_expired_alloc_allocations(
        self, update_project_mock, lookup_group_mock
    ):
        """Tests that expore_allocations() does not change the status
        of unexpired allocations
        """
        test_expired_allocation = Allocation(
            project=self.test_project,
            status="active",
            justification="non expired allocation",
            requestor=self.test_requestor,
            date_requested=timezone.now(),
            decision_summary="Test decision summary.",
            reviewer=self.test_reviewer,
            date_reviewed=timezone.now(),
            expiration_date=timezone.now() + timedelta(hours=1, minutes=0),
            su_requested=100.0,
            start_date=timezone.now(),
            su_allocated=50.0,
            su_used=25.0,
            balance_service_version=2,
        )

        test_expired_allocation.save()

        tasks.expire_allocations()

        update_project_mock.assert_not_called()
        lookup_group_mock.assert_not_called()

        expired_allocations = Allocation.objects.filter(
            project=self.test_project,
            justification="non expired allocation",
        )

        for alloc in expired_allocations:
            self.assertTrue(alloc.status, "active")
            alloc.delete()


class WarningTests(TestCase):
    def setUp(self):
        self.test_pi = get_user_model().objects.create_user(
            username="test_pi",
            password="test_password",
            email="pi@example.com",
        )
        self.test_project = Project.objects.create(
            automatically_tagged=False,
            description="This is a test project for allocations.",
            pi=self.test_pi,
            title="Test Project",
            nickname="test_project",
            charge_code="TEST123",
        )
        self.test_allocation = Allocation.objects.create(
            project=self.test_project,
            status="active",
            requestor=self.test_pi,
            date_requested=timezone.now(),
            expiration_date=timezone.now() + timedelta(days=5),
            su_requested=100.0,
            start_date=timezone.now(),
            su_allocated=100.0,
        )

    @mock.patch.object(tasks, "send_mail", return_value=1)
    def test_warn_user_for_expiring_allocation(self, send_mail_mock):
        tasks.warn_user_for_expiring_allocation()

        send_mail_mock.assert_called_once()
        self.test_allocation.refresh_from_db()
        self.assertIsNotNone(self.test_allocation.expiration_warning_issued)

    @mock.patch.object(tasks, "send_mail", return_value=1)
    @mock.patch.object(
        tasks, "project_balances", return_value=[{"total": 95.0, "allocated": 100.0}]
    )
    def test_warn_user_for_low_allocations(self, balances_mock, send_mail_mock):
        tasks.warn_user_for_low_allocations()

        send_mail_mock.assert_called_once()
        self.test_allocation.refresh_from_db()
        self.assertIsNotNone(self.test_allocation.low_allocation_warning_issued)

    @mock.patch.object(tasks, "send_mail", side_effect=Exception("SMTP down"))
    @mock.patch.object(
        tasks, "project_balances", return_value=[{"total": 95.0, "allocated": 100.0}]
    )
    def test_warn_user_for_low_allocations_send_failure(
        self, balances_mock, send_mail_mock
    ):
        with self.assertLogs(tasks.LOG, "ERROR") as logs:
            tasks.warn_user_for_low_allocations()

        self.assertIsNotNone(logs.records[0].exc_info)
        self.assertIn("low allocation warning", logs.records[-1].getMessage())
        self.test_allocation.refresh_from_db()
        self.assertIsNone(self.test_allocation.low_allocation_warning_issued)


class TierTests(TestCase):
    def setUp(self):
        self.pi = get_user_model().objects.create_user(username="pi")
        self.project = Project.objects.create(
            pi=self.pi,
            title="Tier Project",
            nickname="tier_project",
            description="Project for tier tests.",
            charge_code="CHI-123456",
        )
        self.gold = Tier.objects.create(
            name="Gold", su_allocated=30000, max_pending_sus=6000, max_active_sus=12000
        )
        self.bronze = Tier.objects.create(
            name="Bronze", su_allocated=10000, max_pending_sus=1000, max_active_sus=2000
        )
        self.h100 = ResourceGroup.objects.create(name="H100", node_types=["gpu_h100"])
        self.a100 = ResourceGroup.objects.create(
            name="A100", node_types=["gpu_a100_pcie"]
        )
        self.gold.resource_groups.add(self.h100)
        for patcher in [
            mock.patch.object(
                ProjectAllocationMapper, "_send_allocation_request_notification"
            ),
            mock.patch.object(
                ProjectAllocationMapper, "_send_allocation_decision_notification"
            ),
            mock.patch("util.project_allocation_mapper.rtUtil.DjangoRt"),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _request_allocation(self):
        request = RequestFactory().get("/")
        request.user = self.pi
        ProjectAllocationMapper(request).save_allocation(
            {
                "computeRequested": 20000,
                "justification": "More experiments.",
                "requestorId": self.pi.id,
            },
            "CHI-123456",
            "testserver",
        )
        return self.project.allocations.latest("id")

    def _caps(self, allocation):
        return (
            allocation.tier,
            allocation.su_requested,
            allocation.max_pending_sus,
            allocation.max_active_sus,
        )

    def _groups(self, allocation):
        return set(allocation.resource_groups.all())

    def test_request_copies_pi_tier(self):
        PITier.objects.create(pi=self.pi, tier=self.gold, comment="Many papers")
        allocation = self._request_allocation()
        self.assertEqual(self._caps(allocation), (self.gold, 30000, 6000, 12000))
        self.assertEqual(self._groups(allocation), {self.h100})

    def test_project_tier_overrides_pi_tier(self):
        PITier.objects.create(pi=self.pi, tier=self.gold)
        self.project.tier = self.bronze
        self.project.save()
        allocation = self._request_allocation()
        self.assertEqual(self._caps(allocation), (self.bronze, 10000, 1000, 2000))

    def test_request_without_tier_gets_defaults(self):
        allocation = self._request_allocation()
        self.assertEqual(self._caps(allocation), (None, 20000, 3000, 6000))
        self.assertEqual(self._groups(allocation), set())

    def _login_staff(self, username):
        staff = get_user_model().objects.create_superuser(
            username=username, password="pw"
        )
        self.client.force_login(staff)
        # The OIDC middleware sends sessions without an unexpired token to log in
        session = self.client.session
        session["oidc_token_expiration"] = time.time() + 3600
        session.save()

    def _approve(self, allocation, tier):
        tier_id = tier.id if tier else None
        self._login_staff(f"staff{tier_id}")
        payload = {
            "id": allocation.id,
            "status": "approved",
            "project": "CHI-123456",
            "requestorId": self.pi.id,
            "dateReviewed": "2026-12-07",
            "start": "2026-12-07",
            "end": "2027-06-07",
            "decisionSummary": "Approved.",
            "computeAllocated": 15000,
            "tierId": tier_id,
            "maxPendingSus": 1500,
            "maxActiveSus": 2500,
            "resourceGroupIds": [self.a100.id],
        }
        response = self.client.post(
            reverse("allocations_admin:approval"),
            json.dumps(payload),
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(response.json()["status"], "success")
        allocation.refresh_from_db()
        self.project.refresh_from_db()

    def test_approval_sets_project_tier_only_where_it_differs_from_pi(self):
        PITier.objects.create(pi=self.pi, tier=self.gold)
        allocation = self._request_allocation()
        self._approve(allocation, self.bronze)
        self.assertEqual(
            (allocation.tier, allocation.max_pending_sus, allocation.max_active_sus),
            (self.bronze, 1500, 2500),
        )
        self.assertEqual(self._groups(allocation), {self.a100})
        self.assertEqual(self.project.tier, self.bronze)
        self._approve(allocation, self.gold)
        self.assertIsNone(self.project.tier)

    def test_approval_without_tier_keeps_project_tier(self):
        PITier.objects.create(pi=self.pi, tier=self.gold)
        self.project.tier = self.bronze
        self.project.save()
        allocation = self._request_allocation()
        self._approve(allocation, None)
        self.assertEqual(
            (allocation.tier, allocation.max_pending_sus, allocation.max_active_sus),
            (None, 1500, 2500),
        )
        self.assertEqual(self.project.tier, self.bronze)

    def test_project_admin_shows_lease_limits(self):
        PITier.objects.create(pi=self.pi, tier=self.gold, comment="Many papers")
        now = timezone.now()
        allocation = self.project.allocations.create(
            status="active",
            date_requested=now,
            start_date=now - timedelta(days=1),
            expiration_date=now + timedelta(days=30),
            su_requested=30000,
            su_allocated=30000,
            tier=self.gold,
            max_pending_sus=6000,
            max_active_sus=12000,
        )
        allocation.resource_groups.add(self.h100)
        Charge.objects.create(
            allocation=allocation,
            user=self.pi,
            region_name="CHI@UC",
            resource_id="r1",
            resource_type="physical:host",
            start_time=now + timedelta(days=1),
            end_time=now + timedelta(days=2),
            hourly_cost=100,
        )
        self._login_staff("staff")
        response = self.client.get(
            reverse("admin:projects_project_change", args=[self.project.id])
        )
        for text in [
            "<td><b>Tier</b></td><td>Gold</td>",
            "<td><b>Active leases</b></td><td>0.00 of 12,000 SUs</td>",
            "<td><b>Pending leases</b></td><td>2,400.00 of 6,000 SUs</td>",
            "<td><b>Resource groups</b></td><td>H100</td>",
            "Many papers",
        ]:
            self.assertContains(response, text)


ORIGIN = "https://discover.chameleoncloud.org"


@override_settings(
    SITE_HEADER_ALLOWED_ORIGINS=["https://*.chameleoncloud.org"],
    AUTHENTICATION_BACKENDS=["django.contrib.auth.backends.ModelBackend"],
)
class DiscoveryApiTests(TestCase):
    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.user = get_user_model().objects.create_user(username="alice")
        self.project = Project.objects.create(
            pi=self.user,
            title="API Project",
            nickname="api_project",
            description="Project for discovery API tests.",
            charge_code="CHI-123456",
        )
        self.allocation = self.project.allocations.create(
            status="active",
            requestor=self.user,
            date_requested=self.now,
            start_date=self.now - timedelta(days=1),
            expiration_date=self.now + timedelta(days=30),
            su_requested=1000,
            su_allocated=1000,
        )
        for patcher in [
            mock.patch("django.utils.timezone.now", return_value=self.now),
            mock.patch.object(
                KeycloakClient,
                "get_user_projects_by_user",
                return_value=["CHI-123456"],
            ),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client.force_login(self.user)

    def _charge(self, resource_id, start, end, hourly_cost, **fields):
        return Charge.objects.create(
            allocation=self.allocation,
            user=self.user,
            region_name="CHI@UC",
            resource_id=resource_id,
            resource_type="physical:host",
            start_time=self.now + timedelta(hours=start),
            end_time=self.now + timedelta(hours=end),
            hourly_cost=hourly_cost,
            **fields,
        )

    def _estimate(self, **params):
        return self.client.get(
            reverse("allocations_estimate"),
            {"region": "CHI@UC", "hours": 1, "host": "compute_skylake:1", **params},
        )

    def test_requires_login(self):
        self.client.logout()
        response = self.client.get(
            reverse("allocations_summary"), headers={"Origin": ORIGIN}
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")

    def test_summary(self):
        self._charge("r1", start=-2, end=3, hourly_cost=2)
        response = self.client.get(reverse("allocations_summary"))
        self.assertEqual(response.status_code, 200)
        [project] = response.json()["projects"]
        self.assertEqual(
            (project["id"], project["charge_code"]), (self.project.id, "CHI-123456")
        )
        [allocation] = project["allocations"]
        self.assertEqual(allocation["status"], "active")
        self.assertEqual(
            parse_datetime(allocation["end"]), self.allocation.expiration_date
        )
        self.assertEqual(
            (allocation["allocated"], allocation["used"], allocation["encumbered"]),
            (1000, 4, 6),
        )

    def _add_expired(self, charge_code, *days_ago):
        """Allocations that expired days_ago, creating the project if needed"""
        project, _ = Project.objects.get_or_create(
            charge_code=charge_code,
            defaults={"pi": self.user, "title": charge_code, "nickname": charge_code},
        )
        for days in days_ago:
            project.allocations.create(
                status="inactive",
                requestor=self.user,
                date_requested=self.now - timedelta(days=days + 180),
                start_date=self.now - timedelta(days=days + 180),
                expiration_date=self.now - timedelta(days=days),
                su_requested=1000,
                su_allocated=1000,
            )

    def test_summary_gives_inactive_projects_their_last_allocation(self):
        self._add_expired("CHI-000001", 60, 10)
        self._add_expired("CHI-000002")
        self._add_expired("CHI-123456", 1)
        charge_codes = ["CHI-123456", "CHI-000001", "CHI-000002"]
        with mock.patch.object(
            KeycloakClient, "get_user_projects_by_user", return_value=charge_codes
        ):
            response = self.client.get(reverse("allocations_summary"))
        self.assertEqual(
            {
                p["charge_code"]: [
                    (a["status"], parse_datetime(a["end"])) for a in p["allocations"]
                ]
                for p in response.json()["projects"]
            },
            {
                "CHI-123456": [("active", self.allocation.expiration_date)],
                "CHI-000001": [("inactive", self.now - timedelta(days=10))],
                "CHI-000002": [],
            },
        )

    def test_usage_page_groups_charges_by_lease(self):
        breakdown = [
            {
                "resource_type": "physical:host",
                "resource_class": "compute_skylake",
                "count": 3,
                "su_factor": 1.0,
                "hosts": [],
            }
        ]
        lease = {"lease_id": "lease-1", "lease_name": "my-lease"}
        self._charge("r1", start=-2, end=0, hourly_cost=2, **lease)
        self._charge("r1", start=0, end=3, hourly_cost=3, breakdown=breakdown, **lease)
        self._charge("r2", start=-2, end=3, hourly_cost=1, **lease)
        self._charge("legacy", start=-1, end=1, hourly_cost=1)
        self._charge("old", start=-200, end=-190, hourly_cost=1, lease_id="lease-0")

        [project] = self._get_usage().context["projects"]
        lease, legacy = project["leases"]
        self.assertEqual(
            (lease["id"], lease["name"], lease["project"], lease["owner"]),
            ("lease-1", "my-lease", "CHI-123456", "alice"),
        )
        self.assertEqual(lease["start"], self.now - timedelta(hours=2))
        self.assertEqual(lease["end"], self.now + timedelta(hours=3))
        self.assertAlmostEqual(lease["total_sus"], 4 + 9 + 5)
        self.assertAlmostEqual(lease["used_sus"], 4 + 2)
        self.assertEqual(
            [
                (r["id"], r["hourly_cost"], r["breakdown"])
                for r in lease["reservations"]
            ],
            [("r1", 3, breakdown), ("r2", 1, None)],
        )
        self.assertEqual((legacy["id"], legacy["total_sus"]), (None, 2))

    def _get_page(self, name, *args, **params):
        # The OIDC middleware sends sessions without an unexpired token to log in
        session = self.client.session
        session["oidc_token_expiration"] = time.time() + 3600
        session.save()
        return self.client.get(reverse(name, args=args), params)

    def _get_usage(self):
        return self._get_page("usage")

    def _get_history(self, **params):
        return self._get_page("usage_history", self.project.id, **params)

    def test_usage_page_requires_login(self):
        self.client.logout()
        self.assertEqual(self._get_usage().status_code, 302)
        self.assertEqual(self._get_history().status_code, 302)

    def test_usage_page_nests_leases_under_projects(self):
        breakdown = [
            {
                "resource_type": "physical:host",
                "resource_class": "compute_skylake",
                "count": 2,
                "su_factor": 1.0,
                "hosts": [
                    {"uid": "uuid-1", "name": "P3-CPU-001"},
                    {"uid": "uuid-2", "name": None},
                ],
            }
        ]
        self._charge("r1", start=24, end=48, hourly_cost=1, lease_name="later-lease")
        self._charge(
            "r2",
            start=-2,
            end=3,
            hourly_cost=2,
            lease_name="my-lease",
            breakdown=breakdown,
        )
        self._charge("r3", start=-30, end=-20, hourly_cost=1, lease_name="old-lease")

        response = self._get_usage()
        self.assertEqual(response.status_code, 200)
        [project] = response.context["projects"]
        self.assertEqual(
            [(lease["name"], lease["status"]) for lease in project["leases"]],
            [
                ("my-lease", "active"),
                ("later-lease", "pending"),
                ("old-lease", "completed"),
            ],
        )
        self.assertEqual(project["completed_leases"], 1)
        self.assertEqual(
            [(lease["hours"], lease["relative"]) for lease in project["leases"]],
            [(5, "3\xa0hours"), (24, "1\xa0day"), (10, "20\xa0hours")],
        )
        self.assertContains(response, "Ends in 3\xa0hours")
        self.assertContains(response, "4 used")
        self.assertContains(response, "6 encumbered")
        self.assertContains(response, "6 / 6,000 in active leases")
        self.assertContains(response, "24 / 3,000 in pending leases")
        my_lease, later_lease, _ = project["leases"]
        self.assertEqual((my_lease["used_sus"], my_lease["encumbered_sus"]), (4, 6))
        self.assertEqual(
            my_lease["items"],
            [
                {
                    "resource": "2 × compute_skylake",
                    "hosts": "P3-CPU-001, uuid-2",
                    "rate": 1.0,
                    "subtotal": 2.0,
                }
            ],
        )
        self.assertEqual(
            later_lease["items"],
            [
                {
                    "resource": "host reservation",
                    "hosts": "",
                    "rate": None,
                    "subtotal": 1,
                }
            ],
        )
        self.assertContains(response, "P3-CPU-001, uuid-2")
        self.assertContains(response, "Show 1 completed lease</span>")

    def test_usage_page_hides_projects_inactive_for_a_month(self):
        self._add_expired("CHI-000001", 10)
        self._add_expired("CHI-000002", 60)
        self._add_expired("CHI-000003")
        charge_codes = ["CHI-123456", "CHI-000001", "CHI-000002", "CHI-000003"]
        with mock.patch.object(
            KeycloakClient, "get_user_projects_by_user", return_value=charge_codes
        ):
            response = self._get_usage()
        self.assertCountEqual(
            [p["charge_code"] for p in response.context["projects"]],
            ["CHI-123456", "CHI-000001"],
        )
        self.assertCountEqual(
            [p["charge_code"] for p in response.context["inactive_projects"]],
            ["CHI-000002", "CHI-000003"],
        )
        self.assertContains(response, "Show 2 inactive projects")

    def test_usage_page_links_to_history(self):
        self.assertContains(
            self._get_usage(), reverse("usage_history", args=[self.project.id])
        )

    def test_usage_history_lists_every_lease_newest_first(self):
        self._charge("old", start=-200, end=-190, hourly_cost=1, lease_name="old")
        self._charge("new", start=-2, end=3, hourly_cost=1, lease_name="new")
        self._charge("deleted", start=-5, end=-6, hourly_cost=1, lease_name="gone")

        response = self._get_history()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [(lease["name"], lease["status"]) for lease in response.context["page"]],
            [("new", "active"), ("old", "completed")],
        )
        self.assertContains(response, "Showing 1–2 of 2 leases")

    def test_usage_history_paginates(self):
        for hours_ago in [1, 2, 3]:
            self._charge(f"r{hours_ago}", start=-hours_ago, end=1, hourly_cost=1)
        with mock.patch("allocations.views.HISTORY_PAGE_SIZE", 2):
            first = self._get_history()
            last = self._get_history(page=99)
        self.assertEqual(
            [lease["reservations"][0]["id"] for lease in first.context["page"]],
            ["r1", "r2"],
        )
        self.assertEqual(
            [lease["reservations"][0]["id"] for lease in last.context["page"]],
            ["r3"],
        )
        self.assertContains(first, "Page 1 of 2")

    def test_usage_history_hides_projects_the_user_is_not_in(self):
        other = Project.objects.create(
            pi=self.user, title="Other", nickname="other", charge_code="CHI-999999"
        )
        response = self._get_page("usage_history", other.id)
        self.assertEqual(response.status_code, 404)

    def test_estimate_default_rates(self):
        ConfigVariable.objects.create(
            key="su_factor", value=2, resource_class="gpu_rtx_6000"
        )
        ConfigVariable.objects.create(
            key="su_factor", value=0.5, resource_type="network"
        )
        ConfigVariable.objects.create(
            key="su_factor", value=9, project_charge_code="CHI-123456"
        )
        self.client.logout()
        response = self._estimate(
            hours=10, host=["gpu_rtx_6000:2", "compute_skylake:1"], networks=1
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            [
                (i["resource_class"], i["count"], i["su_factor"])
                for i in data["breakdown"]
            ],
            [("gpu_rtx_6000", 2, 2), ("compute_skylake", 1, 1), (None, 1, 0.5)],
        )
        self.assertEqual((data["hourly_sus"], data["total_sus"]), (5.5, 55))
        self.assertNotIn("remaining_sus", data)

    def test_estimate_for_project(self):
        ConfigVariable.objects.create(
            key="su_factor", value=3, project_charge_code="CHI-123456"
        )
        self._charge("r1", start=-2, end=3, hourly_cost=2)
        response = self._estimate(project="CHI-123456", hours=2)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["total_sus"], 6)
        self.assertEqual(data["remaining_sus"], 990)
        self.assertEqual(
            parse_datetime(data["allocation_end"]), self.allocation.expiration_date
        )

    def test_estimate_includes_lease_limits(self):
        self._charge("r1", start=-2, end=3, hourly_cost=2)
        self._charge("r2", start=24, end=48, hourly_cost=1)
        data = self._estimate(project="CHI-123456").json()
        self.assertEqual(
            [
                data[key]
                for key in [
                    "active_sus",
                    "max_active_sus",
                    "pending_sus",
                    "max_pending_sus",
                ]
            ],
            [6, 6000, 24, 3000],
        )

    def test_estimate_rejects_other_projects(self):
        self.assertEqual(self._estimate(project="CHI-999999").status_code, 403)
        self.client.logout()
        self.assertEqual(self._estimate(project="CHI-123456").status_code, 401)

    def test_estimate_rejects_bad_params(self):
        self.assertEqual(self._estimate(hours="a day").status_code, 400)
        self.assertEqual(self._estimate(host="compute_skylake").status_code, 400)

    def test_estimate_limits_counts(self):
        with self.settings(ALLOCATIONS_ESTIMATE_MAX_RESOURCES=3):
            response = self._estimate(host="compute_skylake:2", networks=1)
            self.assertEqual(response.status_code, 200)
            for host, networks in [
                (["compute_skylake:2", "gpu_rtx_6000:2"], 0),
                (["compute_skylake:-9", "gpu_rtx_6000:10"], 0),
                (["compute_skylake:1"], -1),
            ]:
                response = self._estimate(host=host, networks=networks)
                self.assertEqual(response.status_code, 400, (host, networks))

    def test_rates_lists_general_rates(self):
        for value, scope in [
            (0.5, {"region": "CHI@UC", "resource_type": "network"}),
            (2, {"resource_class": "gpu_rtx_6000"}),
            (9, {"project_charge_code": "CHI-123456"}),
            (8, {"username": "alice"}),
        ]:
            ConfigVariable.objects.create(key="su_factor", value=value, **scope)
        self.client.logout()
        response = self.client.get(reverse("allocations_rates"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["default_su_factor"], 1)
        self.assertEqual(
            [
                (r["region"], r["resource_type"], r["resource_class"], r["su_factor"])
                for r in data["rates"]
            ],
            [
                (None, None, "gpu_rtx_6000", 2),
                (None, "virtual:floatingip", None, 0),
                ("CHI@UC", "network", None, 0.5),
            ],
        )
