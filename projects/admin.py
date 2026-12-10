from datetime import date
from django import forms
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.db.models import Count
from django.http import HttpResponseRedirect
from django.shortcuts import redirect
from django.utils.html import format_html, format_html_join
from django.urls import reverse, path
from django.utils.safestring import mark_safe

from chameleon.tasks import AdminTaskManager
from djangoRT import rtUtil
from projects.forms import AddBibtexPublicationForm
from projects.pub_views import create_pubs_from_bibtext_string
from projects.user_publication import utils
from projects.user_publication.deduplicate import get_originals_for_duplicate_pub
from projects.user_publication.publications import (
    import_pubs_science_direct_task,
    import_pubs_scopus_task,
    import_pubs_semantic_scholar_task,
    import_pubs_openalex_task,
    update_citations_task,
)

from allocations.models import Allocation
from balance_service.models import ConfigVariable
from balance_service.utils import su_calculators
from projects.models import (
    AdminTag,
    ChameleonPublication,
    VenueSeries,
    VenueSeriesAlias,
    VenueEdition,
    Funding,
    Invitation,
    PITier,
    Project,
    ResourceGroup,
    ProjectAdminTag,
    Publication,
    PublicationCitation,
    PublicationQuery,
    PublicationSource,
    RawPublication,
    Tier,
)
from projects.user_publication.utils import get_projects_for_author_names
from projects.views import resend_invitation

from magpub.models import PublicationData

import logging

LOG = logging.getLogger(__name__)


class ProjectFields:
    def project_charge_code(self, model):
        """Obtain the charge_code attribute from the `project` relation."""
        project = getattr(model, "project", None)
        return getattr(project, "charge_code", None)


class InvitationAdmin(admin.ModelAdmin):
    list_display = ["email_address", "status", "date_issued", "expiry_list_display"]
    fields = [
        "project",
        "email_address",
        "status",
        "invite_link",
        "user_issued",
        "date_issued",
        "user_accepted",
        "date_accepted",
        "date_expires",
        "duration",
    ]
    readonly_fields = [
        "invite_link",
        "user_issued",
        "date_issued",
        "email_address",
        "user_accepted",
        "date_accepted",
        "status",
    ]
    list_filter = ["status", "date_issued"]
    search_fields = ["project__charge_code"]
    actions = ["resend_invitation"]

    def invite_link(self, obj):
        if obj.status == Invitation.STATUS_ISSUED:
            url = obj.get_invite_url()
            return format_html('<a href="{}" target="_blank">Invite Link</a>', url)
        return ""

    @admin.display(description="Expiry")
    def expiry_list_display(self, obj):
        return f"{'EXPIRED' if obj._is_expired() else obj.date_expires}"

    def resend_invitation(self, request, invitations):
        user_issued = request.user
        for invitation in invitations:
            resend_invitation(invitation.id, user_issued, request)
            self.message_user(request, f"Invitations resent by {user_issued}.")

    resend_invitation.short_description = "Resend Invitations"

    def has_add_permission(self, request, obj=None):
        return False


class ProjectPublicationInline(admin.TabularInline):
    model = Publication
    exclude = ["tas_project_id"]
    extra = 0

    def has_add_permission(self, request, obj=None):
        return False


class FundingInline(admin.TabularInline):
    model = Funding
    extra = 1


class ProjectAdminTagInline(admin.TabularInline):
    model = ProjectAdminTag
    extra = 0


class InvitationInline(admin.TabularInline):
    model = Invitation
    readonly_fields = [
        "email_address",
        "status",
        "invite_link",
        "user_issued",
        "date_issued",
        "user_accepted",
        "date_accepted",
        "date_expires",
        "duration",
    ]

    def invite_link(self, obj):
        if obj.status == Invitation.STATUS_ISSUED:
            url = obj.get_invite_url()
            return format_html('<a href="{}" target="_blank">Invite Link</a>', url)
        return ""

    def has_add_permission(self, req, obj):
        return False


class AllocationInline(admin.TabularInline):
    model = Allocation
    extra = 0
    ordering = ["-date_requested"]
    fields = [
        "admin_link",
        "date_requested",
        "status",
        "start_date",
        "expiration_date",
        "su_used",
        "su_allocated",
        "tier",
        "max_pending_sus",
        "max_active_sus",
    ]
    readonly_fields = [
        "admin_link",
        "date_requested",
        "status",
        "start_date",
        "expiration_date",
        "su_used",
        "su_allocated",
        "tier",
        "max_pending_sus",
        "max_active_sus",
    ]

    @admin.display(description="Allocation")
    def admin_link(self, obj):
        if not obj.pk:
            return "(save first)"
        url = reverse("admin:allocations_allocation_change", args=[obj.pk])
        return format_html('<a href="{}" target="_blank">{}</a>', url, obj.pk)

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ProjectAdminForm(forms.ModelForm):
    block_gpu = forms.BooleanField(
        required=False,
        label="Block GPU nodes",
        help_text="Reject this project's leases on GPU nodes. Rules for regions, "
        "users or all projects are set in the balance service config variables.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["block_gpu"] = bool(
            ConfigVariable.objects.filter(**self._block_gpu_scope())
            .values_list("value", flat=True)
            .first()
        )

    def _block_gpu_scope(self):
        return dict(
            key="block_gpu",
            project_charge_code=self.instance.charge_code,
            flavor_id=None,
            username=None,
            region=None,
        )

    def save(self, commit=True):
        if "block_gpu" in self.changed_data:
            scope = self._block_gpu_scope()
            if self.cleaned_data["block_gpu"]:
                ConfigVariable.objects.update_or_create(**scope, defaults={"value": 1})
            else:
                ConfigVariable.objects.filter(**scope).delete()
        return super().save(commit)


def pi_tier_html(project):
    pi_tier = PITier.objects.filter(pi=project.pi_id).first()
    if not pi_tier:
        url = reverse("admin:projects_pitier_add") + f"?pi={project.pi_id}"
        return format_html('None <a href="{}">(set)</a>', url)
    url = reverse("admin:projects_pitier_change", args=[pi_tier.pk])
    return format_html(
        '<a href="{}">{}</a><div>{}</div>', url, pi_tier.tier, pi_tier.comment
    )


class ProjectAdmin(admin.ModelAdmin):
    form = ProjectAdminForm
    list_display = ["charge_code", "pi", "nickname", "title"]
    search_fields = [
        "charge_code",
        "pi__username",
        "pi__email",
        "nickname",
        "title",
        "projectadmintag__detail",
    ]
    list_filter = ["tag", "admin_tags"]
    readonly_fields = [
        "charge_code_link",
        "automatically_tagged",
        "join_url",
        "lease_limits",
    ]
    fields = [
        "charge_code_link",
        "title",
        "nickname",
        "description",
        "pi",
        "join_url",
        "tier",
        "lease_limits",
        "block_gpu",
    ]

    def charge_code_link(self, obj):
        return format_html(
            '<a href="{}" target="_blank">{}</a>',
            reverse("projects:view_project", args=[obj.id]),
            obj.charge_code,
        )

    def join_url(self, obj):
        return format_html(
            '<a href="{}" target="_blank">Join Link</a>', obj.join_link.get_url()
        )

    @admin.display(description="Lease limits")
    def lease_limits(self, obj):
        rows = [("Allocation", "No active allocation")]
        alloc = su_calculators.get_active_allocation(obj)
        if alloc:
            limits = su_calculators.get_lease_limits(alloc)
            url = reverse("admin:allocations_allocation_change", args=[alloc.pk])
            if alloc.limit_resources:
                groups = ", ".join(g.name for g in alloc.resource_groups.all())
            else:
                groups = "Any node"
            rows = [
                ("Allocation", format_html('<a href="{}">{}</a>', url, alloc)),
                ("Tier", alloc.tier or "None"),
                (
                    "Active leases",
                    f"{limits['active_sus']:,.2f} of {limits['max_active_sus']:,} SUs",
                ),
                (
                    "Pending leases",
                    f"{limits['pending_sus']:,.2f} of {limits['max_pending_sus']:,} SUs",
                ),
                ("Resource groups", groups or "None"),
            ]
        rows.append(("PI tier", pi_tier_html(obj)))
        return format_html(
            "<table>{}</table>",
            format_html_join("", "<tr><td><b>{}</b></td><td>{}</td></tr>", rows),
        )

    inlines = [
        ProjectAdminTagInline,
        ProjectPublicationInline,
        FundingInline,
        InvitationInline,
        AllocationInline,
    ]

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class PublicationSourceInline(admin.TabularInline):
    model = PublicationSource
    extra = 0
    fields = (
        "name",
        "is_found_by_algorithm",
        "cites_chameleon",
        "acknowledges_chameleon",
        "approved_with",
        "entry_created_date",
        "citation_count",
    )


class RawPublicationInline(admin.TabularInline):
    model = RawPublication
    extra = 0
    fields = (
        "admin_link",
        "name",
        "is_found_by_algorithm",
        "cites_chameleon",
        "acknowledges_chameleon",
        "approved_with",
        "entry_created_date",
        "citation_count",
    )
    readonly_fields = ("admin_link",)

    def admin_link(self, obj):
        if not obj.pk:
            return "(save first)"
        url = reverse(
            "admin:projects_rawpublication_change",  # CHANGE THIS
            args=[obj.pk],
        )
        return format_html('<a href="{}" target="_blank">Open</a>', url)

    admin_link.short_description = "Edit"


class ChameleonPublicationRawPublicationInline(admin.TabularInline):
    model = ChameleonPublication.raw_publications.through
    extra = 0
    can_delete = False
    verbose_name = "Raw Publication"
    verbose_name_plural = "Raw Publications"

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class ChameleonPublicationAdmin(admin.ModelAdmin):
    fields = ("title", "semantic_scholar_ref", "scopus_ref", "openalex_ref")
    list_display = ("title", "semantic_scholar_ref", "scopus_ref", "openalex_ref")
    inlines = [ChameleonPublicationRawPublicationInline]


class PublicationCitationInline(admin.StackedInline):
    model = PublicationCitation
    fields = (
        "scopus_source_id",
        "scopus_citation_count",
        "semantic_scholar_source_id",
        "semantic_scholar_citation_count",
    )
    can_delete = False
    verbose_name = "Citation"
    verbose_name_plural = "Citations"


class QueryRawPublicationInline(admin.TabularInline):
    model = RawPublication.publication_queries.through
    extra = 0
    can_delete = False
    verbose_name = "Raw Publication"
    verbose_name_plural = "Raw Publications"

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class PublicationQueryAdmin(admin.ModelAdmin):
    list_display = ("source_type", "query")
    inlines = [QueryRawPublicationInline]


class PublicationFields:
    def publication_id(self, model):
        """Obtain the publication id attribute from the `publication` relation"""
        publication = getattr(model, "publication", None)
        return getattr(publication, "id", None)

    def publication_title(self, model):
        """Obtain the publication title attribute from the `publication` relation"""
        publication = getattr(model, "publication", None)
        return getattr(publication, "title", None)


class PublicationSourceAdmin(PublicationFields, admin.ModelAdmin):
    readonly_fields = [
        "citation_count",
    ]

    fields = (
        "name",
        "source_id",
        "publication",
        "citation_count",
        "entry_created_date",
    )

    list_display = (
        "id",
        "name",
        "source_id",
        "citation_count",
        "publication",
        "entry_created_date",
    )

    list_filter = (
        "name",
        "entry_created_date",
    )


class NullSourceIdFilter(admin.SimpleListFilter):
    title = "Source ID"
    parameter_name = "source_id_null"

    def lookups(self, request, model_admin):
        return (
            ("yes", "Null"),
            ("no", "Set"),
        )

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(source_id__isnull=True)
        if self.value() == "no":
            return queryset.filter(source_id__isnull=False)


class ChameleonPublicationFilter(admin.SimpleListFilter):
    title = "Chameleon publication"
    parameter_name = "chameleon_pub"

    def lookups(self, request, model_admin):
        from projects.models import ChameleonPublication

        choices = [("none", "(None)")]
        for cp in ChameleonPublication.objects.order_by("title"):
            choices.append((cp.pk, cp.title))
        return choices

    def queryset(self, request, queryset):
        if self.value() == "none":
            return queryset.filter(chameleon_publications__isnull=True)
        if self.value():
            return queryset.filter(chameleon_publications__pk=self.value())


class PublicationQueryFilter(admin.SimpleListFilter):
    title = "Publication query"
    parameter_name = "pub_query"

    def lookups(self, request, model_admin):
        from projects.models import PublicationQuery

        choices = [("none", "(None)")]
        for pq in PublicationQuery.objects.order_by("source_type", "query"):
            choices.append((pq.pk, str(pq)))
        return choices

    def queryset(self, request, queryset):
        if self.value() == "none":
            return queryset.filter(publication_queries__isnull=True)
        if self.value():
            return queryset.filter(publication_queries__pk=self.value())


class RawPublicationAdmin(PublicationFields, admin.ModelAdmin):
    list_display = (
        "id",
        "entry_created_date",
        "audit_date",
        "name",
        "short_source_id",
        "citation_count",
        "publication",
    )

    list_filter = (
        "name",
        "entry_created_date",
        "audit_date",
        NullSourceIdFilter,
        ChameleonPublicationFilter,
        PublicationQueryFilter,
    )

    actions = ["set_audit_date_today", "clear_audit_date"]

    autocomplete_fields = ("publication",)

    search_fields = (
        "name",
        "title",
    )

    @admin.display(description="Source ID")
    def short_source_id(self, obj):
        if not obj.source_id:
            return ""
        return obj.source_id[:16]

    @admin.action(description="Set audit date to today")
    def set_audit_date_today(self, request, queryset):
        import datetime
        updated = queryset.update(audit_date=datetime.date.today())
        self.message_user(request, f"Set audit date on {updated} records.")

    @admin.action(description="Clear audit date")
    def clear_audit_date(self, request, queryset):
        updated = queryset.update(audit_date=None)
        self.message_user(request, f"Cleared audit date on {updated} records.")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "publication":
            kwargs["queryset"] = Publication.objects.order_by(
                "-status",
                "title",
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class NoSourceFilter(admin.SimpleListFilter):
    title = "Has sources"
    parameter_name = "has_sources"

    def lookups(self, request, model_admin):
        return (
            ("no", "No sources"),
            ("yes", "Has sources"),
        )

    def queryset(self, request, queryset):
        if self.value() == "no":
            return queryset.filter(raw_sources__isnull=True)
        if self.value() == "yes":
            return queryset.filter(raw_sources__isnull=False).distinct()


class PotentialDuplicateFilter(admin.SimpleListFilter):
    title = "Is a Potential Duplicate"
    parameter_name = "is_potential_duplicate_of"

    def lookups(self, request, model_admin):
        return (
            ("yes", "Yes"),
            ("no", "No"),
        )

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(
                checked_for_duplicates=False,
                status=Publication.STATUS_SUBMITTED,
            ).filter(
                id__in=[
                    pub.id
                    for pub in queryset
                    if len(get_originals_for_duplicate_pub(pub)) > 0
                ]
            )
        if self.value() == "no":
            return queryset.filter(
                checked_for_duplicates=False,
                status=Publication.STATUS_SUBMITTED,
            ).exclude(
                id__in=[
                    pub.id
                    for pub in queryset
                    if len(get_originals_for_duplicate_pub(pub)) > 0
                ]
            )


class PublicationAdmin(ProjectFields, admin.ModelAdmin):
    inlines = (RawPublicationInline, PublicationCitationInline)

    fieldsets = [
        (
            None,
            {
                "fields": [
                    "title",
                    "submitted_date",
                    "potential_project",
                    "publication_type",
                    "forum",
                    "year",
                    # "month",
                    "author",
                    "doi",
                    "clickable_link",
                    "link",
                    "added_by_username",
                    "ticket_id",
                    "ticket_link",
                ],
            },
        ),
        (
            "Review",
            {
                "description": (
                    "First, look for duplicates. Then in PDF look for "
                    "citation or acknowledgement. If neither present, then "
                    "mark as form attestation. If the publication is from "
                    "the Chameleon team, manually review."
                ),
                "fields": [
                    "quick_review",
                    "status",
                    "reviewed_date",
                    "reviewed_by",
                    "reviewed_comment",
                    "potential_duplicate_of",
                    "checked_for_duplicates",
                ],
            },
        ),
        (
            "Source comparison",
            {
                "fields": [
                    "source_comparison",
                ],
                "classes": ["collapse"],
            },
        ),
    ]
    readonly_fields = [
        "project",
        "added_by_username",
        "potential_duplicate_of",
        "potential_project",
        "clickable_link",
        "ticket_link",
        "source_comparison",
        "source_count",
        "quick_review",
    ]
    ordering = ["-status", "-id", "-year"]
    list_display = (
        "id",
        "submitted_date",
        "short_title",
        "project",
        "year",
        "checked_for_duplicates",
        "status",
        "source_count",
        "clickable_link",
    )
    list_filter = [
        NoSourceFilter,
        PotentialDuplicateFilter,
        "status",
        "year",
        "checked_for_duplicates",
        "publication_type",
    ]
    search_fields = ["title", "project__charge_code", "author", "forum"]

    actions = ["mark_checked_for_duplicates", "mark_approved"]

    change_list_template = "admin/import_publication_changelist.html"
    change_form_template = "admin/review_publication_change_form.html"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.task_managers = [
            AdminTaskManager(self.admin_site, "import_scopus", import_pubs_scopus_task),
            AdminTaskManager(
                self.admin_site,
                "import_semantic_scholar",
                import_pubs_semantic_scholar_task,
            ),
            AdminTaskManager(
                self.admin_site,
                "import_science_direct",
                import_pubs_science_direct_task,
            ),
            AdminTaskManager(
                self.admin_site,
                "import_openalex",
                import_pubs_openalex_task,
            ),
            AdminTaskManager(
                self.admin_site, "update_citations", update_citations_task
            ),
        ]

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "reviewed_by":
            kwargs["queryset"] = get_user_model().objects.filter(is_staff=True)
            kwargs["initial"] = request.user.pk
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_urls(self):
        urls = super().get_urls()
        urls += [
            path(
                "<int:duplicate_id>/create-duplicate/<int:original_id>",
                self.admin_site.admin_view(self.create_duplicate),
                name="projects_create_publication_duplicate",
            ),
        ]
        for task_manager in self.task_managers:
            urls += task_manager.get_urls()
        return urls

    def changelist_view(self, request, extra_context=None):
        if extra_context is None:
            extra_context = {}
        extra_context["task_managers"] = self.task_managers

        if request.method == "POST":
            form = AddBibtexPublicationForm(request.POST, is_admin=True)
            if form.is_valid():
                # bibtex_data = form.cleaned_data["bibtex"]
                new_pubs = create_pubs_from_bibtext_string(
                    form.cleaned_data["bibtex_string"],
                    project=None,
                    username="admin",
                    source=form.cleaned_data["source"],
                    cites_chameleon_pub_id=form.cleaned_data["cites_chameleon_pub"],
                    found_with_query_id=form.cleaned_data["found_with_query"],
                )
                LOG.info(f"Created {len(new_pubs)} new publications from bibtex.")
                duplicates_count = 0
                new_pubs_count = 0
                for pub in new_pubs:
                    matches = utils.get_publications_with_same_attributes(
                        pub, Publication
                    )
                    matches = [m for m in matches if m.id != pub.id]
                    if matches:
                        LOG.info(
                            f"Found duplicate publication for {pub.id}, merging into {matches[0].id}"
                        )
                        target_pub = matches[0]
                        source = pub.raw_sources.first()
                        if source:
                            utils.add_source_to_pub(
                                target_pub,
                                PublicationData(
                                    source_name=source.name,
                                    source_id=source.source_id,
                                    title=pub.title,
                                    author=pub.author,
                                    year=pub.year,
                                    forum=pub.forum,
                                    publication_type=pub.publication_type,
                                ),
                            )
                        pub.delete()
                        duplicates_count += 1
                    else:
                        new_pubs_count += 1

                messages.success(
                    request,
                    f"Added {new_pubs_count} new publications. Merged {duplicates_count} duplicate(s).",
                )

                return redirect(request.path)
            else:
                messages.error(request, "Error adding publication(s).")
                for error in form.bibtex_errors:
                    messages.error(request, error)
                form.bibtex_errors = []

        else:
            form = AddBibtexPublicationForm(
                is_admin=True,
                initial={"project_id": "admin", "confirmation": "confirmed"},
            )

        extra_context["add_bibtex_form"] = form

        return super().changelist_view(request, extra_context=extra_context)

    def source_count(self, obj):
        return RawPublication.objects.filter(publication=obj).count()

    def potential_duplicate_of(self, obj):
        duplicates = get_originals_for_duplicate_pub(obj)
        if not duplicates:
            return "No similar publications found"

        links = []
        for pub in duplicates:
            create_url = reverse(
                "admin:projects_create_publication_duplicate", args=[obj.pk, pub.pk]
            )
            links.append(f"""
                <li>
                <a href="{reverse("admin:projects_publication_change", args=[pub.pk])}">{str(pub)})</a>
                    <a class="btn" href="#" onclick="createDuplicate('{create_url}', '{pub.pk}')">
                        Mark Duplicate
                    </a>
                </li>
                """)
        links_html = "".join(links)
        script_html = """
            <script>
                function createDuplicate(url, title) {
                if (confirm(`Mark as duplicate of "${title}"?`)) {
                    fetch(url, {
                        method: 'POST',
                        headers: {
                            'X-CSRFToken': document.querySelector('[name=csrfmiddlewaretoken]').value
                        }
                    })
                    .then(response => {
                        if (response.ok) {
                            alert(`Successfully marked this pub as a duplicate.`);
                            window.location.reload();
                        } else {
                            alert(`Failed to mark duplicate.`);
                        }
                    });
                }
            }
            </script>
        """
        return mark_safe(f"""
            {script_html}
            <ul>{links_html}</ul>
        """)

    potential_duplicate_of.short_description = "Is Potential Duplicate Of"

    def potential_project(self, obj):
        def _project_href(proj):
            return f'<a href="/user/projects/{proj.pk}" target="_blank">{proj.charge_code}</a>'

        if obj.project:
            return mark_safe(f"submitted by {_project_href(obj.project)}")

        authors = [author.strip() for author in obj.author.split("and")]
        projects = get_projects_for_author_names(authors, obj.year)

        # Get valid projects that are active prior to the publication year
        valid_projects = []
        for project_code in projects:
            try:
                project = Project.objects.get(charge_code=project_code)
            except Project.DoesNotExist:
                LOG.info(f"{project_code} does not exist in database")
                continue
            if not obj.year or utils.is_project_prior_to_publication(project, obj.year):
                valid_projects.append(f"<li>{_project_href(project)}</li>")

        return mark_safe("<ul>" + "".join(valid_projects) + "</ul>")

    def _to_html_list(self, items):
        markup = []
        for item in items:
            markup.append(f"<li>{item}</li>")
        return mark_safe("<ul>" + "".join(markup) + "</ul>")

    def source_comparison(self, obj):
        sources = RawPublication.objects.filter(publication=obj)
        titles = {source.title for source in sources}
        forums = {source.forum for source in sources}
        publication_types = {source.publication_type for source in sources}
        authors = {source.author for source in sources}
        all_props = [
            f"<h3>Titles</h3><div>{self._to_html_list(titles)}</div>",
            f"<h3>Forums</h3><div>{self._to_html_list(forums)}</div>",
            f"<h3>Types</h3><div>{self._to_html_list(publication_types)}</div>",
            f"<h3>Authors</h3><div>{self._to_html_list(authors)}</div>",
        ]
        return self._to_html_list(all_props)

    def quick_review(self, obj):
        return format_html_join(
            " ",
            '<button type="button" class="button" '
            "onclick=\"quickApprove('{}', '{}')\">{}</button>",
            [
                ("form_attestation", "", "Approve: form attestation"),
                ("publication", "cites_chameleon", "Approve: cites Chameleon"),
                (
                    "publication",
                    "acknowledges_chameleon",
                    "Approve: acknowledges Chameleon",
                ),
            ],
        )

    def short_title(self, obj):
        max_length = 50
        if len(obj.title) > max_length:
            return f"{obj.title[:max_length]}..."
        return obj.title

    def clickable_link(self, obj):
        if obj.link:
            return mark_safe(f'<a href="{obj.link}" target="_blank">{obj.link}</a>')
        return ""

    def ticket_link(self, obj):
        if obj.ticket_id:
            link = f"https://consult.tacc.utexas.edu/Ticket/Display.html?id={obj.ticket_id}"
            return mark_safe(f'<a href="{link}" target="_blank">{link}</a>')
        return ""

    @admin.action(description="Mark selected as checked for duplicates")
    def mark_checked_for_duplicates(self, request, queryset):
        updated_count = queryset.update(checked_for_duplicates=True)
        self.message_user(
            request,
            f"{updated_count} publication(s) marked as checked for duplicates.",
            messages.SUCCESS,
        )

    @admin.action(description="Mark selected as approved")
    def mark_approved(self, request, queryset):
        updated_count = queryset.update(
            status=Publication.STATUS_APPROVED,
            checked_for_duplicates=True,
            reviewed_by=request.user,
            reviewed_date=date.today(),
        )
        self.message_user(
            request,
            f"{updated_count} publication(s) marked as approved.",
            messages.SUCCESS,
        )

    def create_duplicate(self, request, duplicate_id, original_id):
        duplicate = Publication.objects.get(pk=duplicate_id)
        original = Publication.objects.get(pk=original_id)

        RawPublication.objects.filter(publication=duplicate).update(
            publication=original
        )
        duplicate.delete()

        self.message_user(
            request,
            f"Marked '{duplicate.title}' as a duplicate of '{original.title}'.",
            messages.SUCCESS,
        )
        return HttpResponseRedirect(reverse("admin:projects_publication_changelist"))

    def save_model(self, request, obj, form, change):
        if (
            obj.status != Publication.STATUS_SUBMITTED
            and obj.ticket_id
            and obj.ticket_id
        ):
            rt = rtUtil.DjangoRt()
            rt.closeTicket(obj.ticket_id)
        super().save_model(request, obj, form, change)


class VenueSeriesAliasInline(admin.TabularInline):
    model = VenueSeriesAlias
    extra = 1


class VenueEditionInline(admin.TabularInline):
    model = VenueEdition
    extra = 0
    fields = ["year", "location", "proceedings_url"]
    ordering = ["-year"]


class VenueEditionPublicationInline(admin.TabularInline):
    model = Publication
    extra = 0
    fields = ["title", "author"]
    can_delete = False
    fk_name = "venue_edition"
    show_change_link = True

    def has_change_permission(self, request, obj=None):
        return False


class VenueSeriesAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "pub_count",
        "organization",
        "venue_type",
        "source",
    )
    search_fields = ("name", "organization", "venue_type")
    inlines = [VenueSeriesAliasInline, VenueEditionInline]
    readonly_fields = ["pub_count"]

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs.annotate(pub_count=Count("editions__publications", distinct=True))

    def pub_count(self, obj):
        return obj.pub_count

    pub_count.admin_order_field = "pub_count"
    pub_count.short_description = "Publications"


class VenueEditionAdmin(admin.ModelAdmin):
    list_display = ("__str__", "series", "year", "location")
    search_fields = ("series__name", "year", "location")
    inlines = [VenueEditionPublicationInline]


class TierAdmin(admin.ModelAdmin):
    list_display = ["name", "su_allocated", "max_pending_sus", "max_active_sus"]
    filter_horizontal = ["resource_groups"]


class ResourceGroupAdmin(admin.ModelAdmin):
    list_display = ["name", "node_types"]


class PITierAdmin(admin.ModelAdmin):
    list_display = ["pi", "tier", "updated_at"]
    list_filter = ["tier"]
    search_fields = ["pi__username", "pi__email"]
    raw_id_fields = ["pi"]


admin.site.register(Publication, PublicationAdmin)
admin.site.register(Project, ProjectAdmin)
admin.site.register(Tier, TierAdmin)
admin.site.register(PITier, PITierAdmin)
admin.site.register(ResourceGroup, ResourceGroupAdmin)
admin.site.register(AdminTag)
admin.site.register(Invitation, InvitationAdmin)
admin.site.register(ChameleonPublication, ChameleonPublicationAdmin)
# admin.site.register(PublicationSource, PublicationSourceAdmin)
admin.site.register(RawPublication, RawPublicationAdmin)
admin.site.register(PublicationQuery, PublicationQueryAdmin)
admin.site.register(VenueSeries, VenueSeriesAdmin)
admin.site.register(VenueEdition, VenueEditionAdmin)
