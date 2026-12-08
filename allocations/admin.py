from datetime import timedelta

from django.contrib import admin
from django.contrib.admin.widgets import AutocompleteSelect
from django.db import models
from django import forms
from django.utils import timezone
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe
from django.urls import reverse

from balance_service.utils import su_calculators
from projects.models import PITier, Project, ResourceGroup, Tier
from util.keycloak_client import KeycloakClient

from .models import Allocation, Charge


class ChargeInline(admin.TabularInline):
    model = Charge
    extra = 1
    fields = [
        "region_name",
        "user",
        "resource_type",
        "resource_id",
        "start_time",
        "end_time",
        "hourly_cost",
    ]
    readonly_fields = ["region_name", "user"]

    formfield_overrides = {
        models.TextField: {"widget": forms.TextInput(attrs={"size": "10"})},
    }

    def has_change_permission(self, request, obj):
        return False


class ReviewWeekListFilter(admin.DateFieldListFilter):
    """Date filter plus the most recently completed Saturday-Friday weeks."""

    weeks = 3

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        today = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        last_saturday = today - timedelta(days=(today.weekday() - 5) % 7)
        self.links += tuple(
            (
                f"Review week {start:%b %d} - {start + timedelta(days=6):%b %d}",
                {
                    self.lookup_kwarg_since: start,
                    self.lookup_kwarg_until: start + timedelta(weeks=1),
                },
            )
            for start in (
                last_saturday - timedelta(weeks=n) for n in range(1, self.weeks + 1)
            )
        )


class AllocationAdmin(admin.ModelAdmin):
    def project_title(self, obj):
        return str(obj.project.title)

    def pi_name(self, obj):
        return f"{obj.project.pi.first_name} {obj.project.pi.last_name}"

    def pi_email(self, obj):
        return f"{obj.project.pi.email}"

    def _pi_other_projects(self, obj):
        """Summarize the PI's other projects, and the status of the most
        recent allocation on each.
        """
        others = (
            obj.project.pi.project_pi.exclude(pk=obj.project.pk)
            .prefetch_related("allocations")
            .order_by("charge_code")
        )
        latest = [
            (
                project,
                max(
                    project.allocations.all(),
                    key=lambda alloc: alloc.date_requested,
                    default=None,
                ),
            )
            for project in others
        ]
        if not latest:
            return "0"

        # most recently requested allocation first, projects with none last
        latest = sorted(
            (pair for pair in latest if pair[1]),
            key=lambda pair: pair[1].date_requested,
            reverse=True,
        ) + [pair for pair in latest if not pair[1]]

        rows = []
        for project, alloc in latest:
            project_url = reverse("admin:projects_project_change", args=[project.id])
            if alloc:
                alloc_url = reverse(
                    "admin:allocations_allocation_change", args=[alloc.id]
                )
                alloc_cells = f"""
                <td><a href="{alloc_url}">{alloc.status}</a></td>
                <td>{alloc.date_requested.date()}</td>
                <td>{alloc.start_date.date() if alloc.start_date else ""}</td>
                <td>{alloc.expiration_date.date() if alloc.expiration_date else ""}</td>
                """
            else:
                alloc_cells = '<td colspan="4">No allocations</td>'
            rows.append(f"""<tr>
                <td><a href="{project_url}">{project.charge_code}</a></td>
                <td>{escape(project.title)}</td>
                <td>{len(project.allocations.all())}</td>
                {alloc_cells}
            </tr>""")

        return f"""{len(latest)}
        <table>
            <thead>
                <tr>
                    <th>Charge Code</th>
                    <th>Title</th>
                    <th>Allocations</th>
                    <th>Latest Status</th>
                    <th>Requested</th>
                    <th>Start</th>
                    <th>End</th>
                </tr>
            </thead>
            {"".join(rows)}
        </table>
        """

    def pi_info(self, obj):
        keycloak_client = KeycloakClient()
        kc_user = keycloak_client.get_user_from_portal_user(obj.project.pi)
        if not kc_user:
            kc_user = {}
        institution = kc_user.get("attributes", {}).get("affiliationInstitution")
        country = kc_user.get("attributes", {}).get("country")

        return mark_safe(f"""<table>
        <tr>
            <td><b>Name</b></td>
            <td>{obj.project.pi.first_name} {obj.project.pi.last_name}</td>
        </tr>
        <tr>
        <td><b>Email</b></td><td>
        <a href="mailto:{obj.project.pi.email}">
            <i class="fa fa-envelope-o"></i> {obj.project.pi.email}
        </a></td>
        </tr>
        <tr>
            <td><b>Institution</b></td><td>{institution}</td>
        </tr>
        <tr>
            <td><b>Country</b></td><td>{country}</td>
        </tr>
        <tr>
            <td><b>Tier</b></td><td>{self._pi_tier(obj)}</td>
        </tr>
        <tr>
            <td><b>Other Projects</b></td><td>{self._pi_other_projects(obj)}</td>
        </tr>
        </table>
        """)

    def _pi_tier(self, obj):
        pi_tier = PITier.objects.filter(pi=obj.project.pi_id).first()
        if not pi_tier:
            url = reverse("admin:projects_pitier_add") + f"?pi={obj.project.pi_id}"
            return format_html('None <a href="{}">(set)</a>', url)
        url = reverse("admin:projects_pitier_change", args=[pi_tier.pk])
        return format_html(
            '<a href="{}">{}</a><div>{}</div>', url, pi_tier.tier, pi_tier.comment
        )

    def project_info(self, obj):
        fundings = "</li><li>".join(str(f) for f in obj.project.project_funding.all())
        project_url = reverse("admin:projects_project_change", args=[obj.project.id])
        return mark_safe(f"""<table>
            <tr>
                <td><b>Charge Code</b></td><td><a href="{project_url}">{obj.project.charge_code}</a></td>
            </tr>
            <tr>
                <td><b>Title</b></td><td>{obj.project.title}</td>
            </tr>
            <tr>
                <td><b>Abstract</b></td><td>{obj.project.description}</td>
            </tr>
            <tr>
                <td><b>Tag</b></td><td>{obj.project.tag.name} - {obj.project.tag.description}</td>
            </tr>
            <tr>
                <td><b>Admin Tags</b></td><td><ul>{"".join(f"<li>{t}</li>" for t in obj.project.projectadmintag_set.all())}</ul></td>
            </tr>
            <tr>
                <td><b>Fundings</b></td><td><ul><li>{fundings}</li></ul></td>
            </tr>
        <table>""")

    def allocation_status(self, obj):
        if obj.status not in ["pending", "waiting"]:
            return f"This allocation is {obj.status}."

        rows = []
        rows.append(f"""<tr>
            <td>{obj.id}</td>
            <td>{obj.requestor}</td>
            <td>{obj.date_requested.date()}</td>
            <td><input id="allocationStatus" disabled value="{obj.status}"/></td>
            <td style="min-width: 50ch;">{obj.justification}</td>
            <td>
                <button id="approve-btn" type="button" class="btn btn-success">
                    Approve
                </button>
                <button id="reject-btn" type="button" class="btn btn-danger">
                    Reject
                </button>
                <button id="contact-btn" type="button" class="btn btn-warning">
                    Contact PI
                </button>
            </td>
        </tr>""")

        styles = """
        <style>
            .admin-modal {
                display: none;
                position: fixed;
                z-index: 100;
                left: 0;
                top: 0;
                width: 100%;
                height: 100%;
                background-color: rgba(0,0,0,0.4);
            }
            .modal-content {
                background-color: #fefefe;
                margin: 5% auto;
                padding: 20px;
                border: 1px solid #888;
                width: 40%;
            }
            .modal-content table {
                width: 100%;
            }
            .modal-footer {
                display: flex;
                flex-direction: row-reverse;
            }
            button.btn-danger {
                background-color: rgb(197, 60, 54) !important;
                color: white !important;
            }
            button.btn-warning {
                background-color: rgb(248, 148, 6) !important;
                color: white !important;
            }
            button.btn-success {
                background-color: rgb(89, 178, 89) !important;
                color: white !important;
            }
        </style>
        """
        active_alloc = (
            obj.project.allocations.filter(status="active")
            .order_by("-expiration_date")
            .first()
        )
        active_end_date = (
            active_alloc.expiration_date.date().isoformat()
            if (active_alloc and active_alloc.expiration_date)
            else ""
        )
        tier_options = format_html_join(
            "",
            '<option value="{}" data-sus="{}" data-pending="{}" data-active="{}" '
            'data-groups="{}"{}>{}</option>',
            (
                (
                    t.pk,
                    t.su_allocated,
                    t.max_pending_sus,
                    t.max_active_sus,
                    ",".join(str(g.pk) for g in t.resource_groups.all()),
                    " selected" if t.pk == obj.tier_id else "",
                    t.name,
                )
                for t in Tier.objects.prefetch_related("resource_groups").order_by(
                    "name"
                )
            ),
        )
        default_pending = Allocation._meta.get_field("max_pending_sus").default
        default_active = Allocation._meta.get_field("max_active_sus").default
        if obj.limit_resources:
            granted = set(obj.resource_groups.values_list("pk", flat=True))
            group_inputs = format_html(
                '<div id="alloc-resource-groups">{}</div>',
                format_html_join(
                    "",
                    '<label><input type="checkbox" value="{}"{}> {}</label><br>',
                    (
                        (g.pk, " checked" if g.pk in granted else "", g.name)
                        for g in ResourceGroup.objects.order_by("name")
                    ),
                ),
            )
        else:
            group_inputs = "All, as it was requested before resource groups"
        approve_modal = f"""<div id="alloc-modal-approve" class="admin-modal">
            <div class="modal-content">
                <h4>Allocation Approval</h4>
                <input type="hidden" id="active-alloc-end-date" value="{active_end_date}" />
                <table>
                    <tr><td>Project</td><td><input disabled id="chargeCode" value="{obj.project.charge_code}" /></td></tr>
                    <tr><td>Allocation ID</td><td><input disabled id="allocationId" value="{obj.id}" /></td></tr>
                    <tr><td>Requestor</td><td><input disabled id="requestor" value="{obj.requestor}" /><input disabled id="requestorId" hidden value="{obj.requestor.id}" /><input disabled hidden id="piEmail" value="{obj.project.pi.email}" /></td></tr>
                    
                    <tr><td>Date Requested</td><td>{obj.date_requested.date()}</td></tr>
                    <tr><td>Compute Requested</td><td>{obj.su_requested}</td></tr>
                    <tr><td>Tier</td><td><select id="alloc-tier"><option value="" data-pending="{default_pending}" data-active="{default_active}">None (defaults)</option>{tier_options}</select></td></tr>
                    <tr><td>Compute Allocated</td><td><input type="number" value="{obj.su_requested}" id="alloc-compute-allocated"></input></td></tr>
                    <tr><td>Max SUs in leases not yet started</td><td><input type="number" min="0" value="{obj.max_pending_sus}" id="alloc-max-pending-sus"></input></td></tr>
                    <tr><td>Max SUs in leases running at once</td><td><input type="number" min="0" value="{obj.max_active_sus}" id="alloc-max-active-sus"></input></td></tr>
                    <tr><td>Resource groups</td><td>{group_inputs}</td></tr>
                    <tr><td>Start Date</td><td><input id="alloc-start-date" type="date"></input></td></tr>
                    <tr><td>End Date</td><td><input id="alloc-end-date" type="date"></input></td></tr>
                    <tr>
                        <td>Type</td>
                        <td>
                            <select name="allocationApprovalType" id="allocationApprovalType">
                                <option value="default">Not Selected</option>
                                <option value="new">New</option>
                                <option value="renewal">Renewal</option>
                                <option value="recharge">Recharge</option>
                            </select>
                        </td>
                    </tr>
                    <tr>
                        <td>Decision Summary</td>
                        <td>
                            <textarea id="idDecisionSummary" name="decisionSummary" rows="4" cols="53" ></textarea>
                        </td>
                    </tr>
                </table>
                <div class="modal-footer">
                    <button type="button" class="btn-success" id="approve-submit-btn">Approve</button>
                    <button type="button" class="btn-danger" id="close-btn">Cancel</button>
                </div>
            </div>
        </div>
        """
        reject_modal = f"""<div id="alloc-modal-reject" class="admin-modal">
            <div class="modal-content">
                <h4>Allocation Approval</h4>
                <table>
                    <tr><td>Project</td><td>{obj.project.charge_code}</td></tr>
                    <tr><td>Allocation ID</td><td>{obj.id}</td></tr>
                    <tr><td>Requestor</td><td>{obj.requestor}</td></tr>
                    <tr><td>Date Requested</td><td>{obj.date_requested.date()}</td></tr>
                    <tr><td>Compute Requested</td><td>{obj.su_requested}</td></tr>
                    <tr>
                        <td>Decision Summary</td>
                        <td>
                            <textarea id="idDecisionSummaryReject" rows="4" cols="53" ></textarea>
                        </td>
                    </tr>
                </table>
                <div class="modal-footer">
                    <button type="button" class="btn-success" id="reject-submit-btn">Reject</button>
                    <button type="button" class="btn-danger" id="close-btn-reject">Cancel</button>
                </div>
            </div>
        </div>
        """
        contact_modal = """<div id="alloc-modal-contact" class="admin-modal">
            <div class="modal-content">
                <h4>Allocation Approval</h4>
                <table>
                    <tr>
                        <td>Message</td>
                        <td>
                            <textarea id="idContactMessage" rows="4" cols="53" ></textarea>
                        </td>
                    </tr>
                </table>
                <div class="modal-footer">
                    <button type="button" class="btn-success" id="contact-submit-btn">Contact</button>
                    <button type="button" class="btn-danger" id="close-btn-contact">Cancel</button>
                </div>
            </div>
        </div>
        """

        return mark_safe(f"""
        <table>
            <thead>
                <tr>
                    <td>ID</td>
                    <th>Requestor</th>
                    <th>Date Requested</th>
                    <th>Status</th>
                    <th>Justification</th>
                    <th>Actions</th>
                </tr>
            </thead>
            <tr>
            {"".join(rows)}
            </tr>
        </table>
        {styles}
        {approve_modal}
        {reject_modal}
        {contact_modal}
        """)

    def previous_allocations(self, obj):
        balance = su_calculators.project_balances([obj.project.id])[0]
        rows = []
        for alloc in sorted(
            obj.project.allocations.exclude(status="pending"),
            reverse=True,
            key=lambda x: x.date_requested,
        ):
            real_su_used = (
                alloc.su_used if alloc.su_used is not None else balance["used"]
            )
            pending_su_used = balance["encumbered"] if alloc.status == "active" else 0
            alloc_su_limit = alloc.su_allocated if alloc.su_allocated else 0
            used_width = 100.0 * real_su_used / alloc_su_limit if alloc_su_limit else 0
            pending_width = (
                100.0 * pending_su_used / alloc_su_limit if alloc_su_limit else 0
            )
            rows.append(f"""<tr>
                <td><a href="{reverse("admin:allocations_allocation_change", args=[alloc.id])}">{alloc.id}</a></td>
                <td>{alloc.requestor}</td>
                <td>{alloc.date_requested.date()}</td>
                <td>{alloc.status}</td>
                <td>{alloc.start_date.date() if alloc.start_date else ""}</td>
                <td>{alloc.expiration_date.date() if alloc.expiration_date else ""}</td>
                <td>
                    <div>
                        <label>
                            {real_su_used} used, {pending_su_used} pending / {alloc.su_allocated if alloc.su_allocated else ""} SUs
                        </label>
                    </div>
                    <div style="display:flex; height:10px; border-radius:4px; overflow:hidden; background:#ccc;">
                        <div style="width: {used_width}%; background:#9ad61a;"></div>
                        <div style="width: {pending_width}%; background:#f0ad4e;"></div>
                    </div>
                </td>
            </tr>
            <tr>
            <td colspan="2"></td>
                <td colspan="4" style="min-width: 50ch;"><details {"open" if alloc.status == "pending" else ""}><summary>Justification (expand)</summary>{alloc.justification}</details></td>
                <td colspan="4" style="min-width: 50ch;">
                    <details {"open" if alloc.status == "pending" else ""}>
                    <summary>Decision Summary (expand)</summary>
                    <ul>
                    <li>Reviewer - {alloc.reviewer if alloc.reviewer else ""}</li>
                    <li>Date Reviewed - {alloc.date_reviewed.date() if alloc.date_reviewed else ""}</li>
                    <li>Summary - {alloc.decision_summary}</li>
                    </ul>
                    </details>
                </td>
            </tr>""")
        return mark_safe(f"""
        <table>
            <thead>
                <tr>
                    <th>ID</th>
                    <th>Requestor</th>
                    <th>Date Requested</th>
                    <th>Status</th>
                    <th>Start</th>
                    <th>End</th>
                    <th>SU Usage</th>
                </tr>
            </thead>
            <tr>
            {"".join(rows)}
            </tr>
        </table>
        """)

    def alloc_count(self, obj):
        return obj.project.allocations.count()

    def last_su_used(self, obj):
        """Either su used for this alloc, if it isn't pending,
        or the previous allocs su_used
        """
        prev_used = None
        if obj.status == "pending":
            allocs = obj.project.allocations.all().order_by("-date_requested")
            if len(allocs) > 1:
                balance = su_calculators.project_balances([allocs[1].project.id])[0]
                prev_used = balance["total"]
        else:
            balance = su_calculators.project_balances([obj.project.id])[0]
            prev_used = balance["total"]
        return prev_used

    list_display = (
        "date_requested",
        "pi_name",
        "pi_email",
        "project",
        "project_title",
        "alloc_count",
        "status",
        "last_su_used",
        "justification",
    )
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "project_info",
                    "pi_info",
                    "allocation_status",
                    "previous_allocations",
                    "status",
                    "start_date",
                    "expiration_date",
                    "su_allocated",
                    "tier",
                    "max_pending_sus",
                    "max_active_sus",
                    "limit_resources",
                    "resource_groups",
                    "ticket_id",
                    "justification",
                ),
            },
        ),
    )
    readonly_fields = [
        "pi_info",
        "project_info",
        "allocation_status",
        "previous_allocations",
    ]
    ordering = ["-date_requested"]
    search_fields = [
        "project__charge_code",
        "project__pi__first_name",
        "project__pi__last_name",
    ]
    list_filter = ["status", ("date_requested", ReviewWeekListFilter)]
    inlines = [ChargeInline]
    # form = ReviewAllocationForm

    class Media:
        js = (
            "/static/allocations/js/admin.js",
            "/static/scripts/cannedresponses.js",
        )


admin.site.register(Allocation, AllocationAdmin)


class DatalistInput(forms.TextInput):
    def __init__(self, options, attrs=None):
        super().__init__(attrs)
        self.options = options

    def render(self, name, value, attrs=None, renderer=None):
        list_id = f"{name}_options"
        return super().render(
            name, value, {**(attrs or {}), "list": list_id}, renderer
        ) + format_html(
            '<datalist id="{}">{}</datalist>',
            list_id,
            format_html_join("", '<option value="{}">', ((o,) for o in self.options)),
        )


class ChargeAddForm(forms.ModelForm):
    project = forms.ModelChoiceField(
        queryset=Project.objects.all(),
        widget=AutocompleteSelect(Allocation._meta.get_field("project"), admin.site),
        help_text="The charge is added to the project's most recently started "
        "allocation. Edit the charge afterwards to pick a different one.",
    )

    # add help text to resource_id field
    resource_id = forms.CharField(
        help_text="The lease's reservation id field."
    )

    class Meta:
        model = Charge
        fields = [
            "project",
            "user",
            "region_name",
            "resource_id",
            "resource_type",
            "start_time",
            "end_time",
            "hourly_cost",
        ]

    def clean_project(self):
        project = self.cleaned_data["project"]
        allocation = (
            project.allocations.filter(start_date__lte=timezone.now())
            .order_by("-start_date")
            .first()
        )
        if not allocation:
            raise forms.ValidationError("This project has no started allocations.")
        self.instance.allocation = allocation
        return project


class ChargeAdmin(admin.ModelAdmin):
    list_display = [
        "allocation",
        "user",
        "region_name",
        "resource_type",
        "resource_id",
        "start_time",
        "end_time",
        "hourly_cost",
    ]
    list_select_related = ["allocation__project", "user"]
    list_filter = ["region_name", "resource_type"]
    search_fields = [
        "allocation__project__charge_code",
        "user__username",
        "resource_id",
    ]
    ordering = ["-start_time"]
    autocomplete_fields = ["allocation", "user"]
    formfield_overrides = {
        models.TextField: {"widget": forms.TextInput},
    }

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name in ["region_name", "resource_type"]:
            kwargs["widget"] = DatalistInput(
                Charge.objects.order_by(db_field.name)
                .values_list(db_field.name, flat=True)
                .distinct()
            )
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def get_form(self, request, obj=None, **kwargs):
        if obj is None:
            kwargs["form"] = ChargeAddForm
        return super().get_form(request, obj, **kwargs)


admin.site.register(Charge, ChargeAdmin)
