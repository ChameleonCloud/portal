import logging
import secrets
from operator import attrgetter
from datetime import timedelta


from django.conf import settings
from django.db import models, transaction, DataError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.contrib.sites.models import Site
from django.core.validators import MinValueValidator

logger = logging.getLogger(__name__)


# DEPRECATED (needs to be removed, but kept for migration)
class Type(models.Model):
    name = models.CharField(max_length=255, blank=False, unique=True)

    def __str__(self) -> str:
        return self.name


class Tag(models.Model):
    name = models.CharField(max_length=255, blank=False, unique=True)
    description = models.CharField(max_length=255, blank=False, unique=True)
    expose = models.BooleanField(default=True)

    def __str__(self) -> str:
        return self.name


class AdminTag(models.Model):
    name = models.CharField(max_length=255, unique=True)

    def __str__(self) -> str:
        return self.name


class ResourceGroup(models.Model):
    """Node types an allocation must include for its leases to use them"""

    name = models.CharField(max_length=255, unique=True)
    node_types = models.JSONField(
        default=list, help_text='e.g. ["gpu_a100_pcie", "gpu_a100_nvlink"]'
    )

    def __str__(self) -> str:
        return self.name


class Tier(models.Model):
    """Values a new allocation starts from, which reviewers can change"""

    name = models.CharField(max_length=255, unique=True)
    su_allocated = models.PositiveIntegerField("SUs per allocation")
    max_pending_sus = models.PositiveIntegerField("Max SUs in leases not yet started")
    max_active_sus = models.PositiveIntegerField("Max SUs in leases running at once")
    resource_groups = models.ManyToManyField(ResourceGroup, blank=True)

    def __str__(self) -> str:
        return self.name


class PITier(models.Model):
    pi = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        primary_key=True,
        related_name="pi_tier",
        on_delete=models.CASCADE,
    )
    tier = models.ForeignKey(Tier, on_delete=models.PROTECT)
    comment = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "PI tier"

    def __str__(self) -> str:
        return f"{self.pi}: {self.tier}"


class Project(models.Model):
    tag = models.ForeignKey(
        Tag, related_name="projects", null=True, on_delete=models.CASCADE
    )
    admin_tags = models.ManyToManyField(
        AdminTag, through="ProjectAdminTag", related_name="projects", blank=True
    )
    automatically_tagged = models.BooleanField(default=False)
    description = models.TextField()
    pi = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="project_pi", on_delete=models.CASCADE
    )
    title = models.TextField(blank=False)
    nickname = models.CharField(max_length=255, blank=False, unique=True)
    charge_code = models.CharField(max_length=50, blank=False, unique=True)
    default_su_budget = models.IntegerField(
        default=0, validators=[MinValueValidator(0)]
    )
    tier = models.ForeignKey(
        Tier,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        help_text="Blank follows the PI's tier",
    )

    def __str__(self) -> str:
        return self.charge_code

    @property
    def effective_tier(self):
        if self.tier:
            return self.tier
        pi_tier = PITier.objects.filter(pi=self.pi_id).first()
        return pi_tier.tier if pi_tier else None

    def as_dict(self, **kwargs):
        return Project.to_dict(self, **kwargs)

    @classmethod
    def to_dict(cls, proj, fetch_allocations=True, alloc_status=None):
        if alloc_status is None:
            alloc_status = []
        json_proj = {
            "description": proj.description,
            "piId": proj.pi.id,
            "title": proj.title,
            "nickname": proj.nickname,
            "chargeCode": proj.charge_code,
            "tagId": proj.tag.id if proj.tag else None,
            "tag": f"{proj.tag.name} — {proj.tag.description}" if proj.tag else None,
            "allocations": [],
            "source": "Chameleon",
            "pi": proj.pi.as_dict(role="PI"),
            "id": proj.id,
        }

        if fetch_allocations:
            allocations_qs = proj.allocations.all()
            # NOTE(jason): we cannot sort using .order_by().reverse() or any
            # other Django ORM utility here! It will break the prefetch_related
            # behavior and cause a huge performance degradation.
            # We can ONLY do proj.allocations.all() -- this is because we have
            # already called this function when (possibly) fetching allocation
            # balances, and we store the balance counters over top of the DB
            # values in that case. If we do a different type of query, those
            # cached values get effectively ignored. This is pretty hacky; we
            # should probably somehow store the pre-fetched balances in a
            # separate structure and pull it in here somehow.
            allocs = sorted(
                allocations_qs, key=attrgetter("date_requested"), reverse=True
            )
            if alloc_status:
                allocs = [a for a in allocs if a.status in alloc_status]
            json_proj["allocations"] = [a.as_dict() for a in allocs]

        return json_proj

    def __hash__(self):
        return hash(self.id)


class ProjectAdminTag(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    tag = models.ForeignKey(AdminTag, on_delete=models.CASCADE)
    detail = models.CharField(max_length=255, blank=True)

    def __str__(self) -> str:
        return f"{self.tag} ({self.detail})" if self.detail else str(self.tag)


class ProjectExtras(models.Model):
    tas_project_id = models.IntegerField(primary_key=True)
    charge_code = models.CharField(max_length=50, blank=False, null=False)
    nickname = models.CharField(max_length=50, blank=False, null=False, unique=True)


class ProjectPIAlias(models.Model):
    pi = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="pi", on_delete=models.CASCADE
    )
    alias = models.CharField(max_length=100)


class InvitationQuerySet(models.QuerySet):
    pass


class InvitationManager(models.Manager):
    pass


def _generate_secret():
    """Generate secure code.

    https://docs.python.org/3/library/secrets.html#secrets.token_urlsafe
    Each byte creates 1.3 characters on average, but we need to store into
    a fixed length field. Using nchars for both bytes and characters ensures
    that we always have sufficient randomness, but will fit in the db field.
    As of 2021, a resonable standard is 20 bytes of randomness, or 26 characters.
    """
    nbytes = 26
    nchars = nbytes
    return secrets.token_urlsafe(nbytes)[:nchars]


def _generate_expiration():
    now = timezone.now()
    duration = timezone.timedelta(days=Invitation.default_days_until_expiration())
    return now + duration


class Invitation(models.Model):
    """Model to hold invitations of users to projects."""

    STATUS_ISSUED = "ISSUED"
    STATUS_ACCEPTED = "ACCEPTED"
    STATUS_BEYOND_DURATION = "BEYOND_DURATION"
    STATUSES = [
        (STATUS_ISSUED, "Issued"),
        (STATUS_ACCEPTED, "Accepted"),
        (STATUS_BEYOND_DURATION, "Beyond Duration"),
    ]

    @staticmethod
    def default_days_until_expiration():
        return 30

    # This information is needed on creation
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    user_issued = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.DO_NOTHING, editable=False
    )
    date_issued = models.DateTimeField(auto_now_add=True, editable=False)
    date_expires = models.DateTimeField(default=_generate_expiration, editable=True)
    email_address = models.EmailField(null=True)
    email_code = models.CharField(
        max_length=26, default=_generate_secret, editable=False, null=True
    )

    status = models.CharField(
        choices=STATUSES, max_length=30, default=STATUS_ISSUED, editable=False
    )

    # This information is filled on response
    user_accepted = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="accepted_user",
        editable=False,
        null=True,
    )
    date_accepted = models.DateTimeField(auto_now_add=False, editable=False, null=True)
    duration = models.IntegerField(null=True)

    def date_exceeds_duration(self):
        return self.date_accepted + timedelta(hours=self.duration)

    def __str__(self) -> str:
        return f"{self.email_address}, {self.email_code}, {self.status}, {'EXPIRED' if self._is_expired() else self.date_expires}"

    objects = InvitationManager()

    def accept(self, user):
        self.status = Invitation.STATUS_ACCEPTED
        self.date_accepted = timezone.now()
        self.user_accepted = user
        self.save()

    def get_cant_accept_reason(self):
        if not self._is_accepted():
            return "This invitation has already been accepted!"
        elif not self._is_expired():
            return "This invitation has expired!"

    def can_accept(self):
        return not self._is_accepted() and not self._is_expired()

    def _is_accepted(self):
        return self.status == Invitation.STATUS_ACCEPTED

    def _is_expired(self):
        return self.date_expires < timezone.now()

    def get_invite_url(self, request=None):
        """Returns invitation URL

        Args:
            request (HttpRequest, optional): Returns absolute URL if the invitation.
                Defaults to None.

        Returns:
            str
        """
        relative_url = reverse(
            "projects:accept_invite", kwargs={"invite_code": self.email_code}
        )
        if request:
            return request.build_absolute_uri(relative_url)
        return relative_url


class JoinLink(models.Model):
    """
    Model similar to invitations, but a single link which allows many users to request
    to join a project. The link generated by this model doesn't expire.
    """

    project = models.OneToOneField(
        Project, on_delete=models.CASCADE, related_name="join_link", editable=False
    )
    secret = models.CharField(max_length=26, default=_generate_secret, unique=True)

    def get_url(self, request=None):
        rel_url = reverse("projects:reqeust_to_join", args=[self.secret])
        if request:
            return request.build_absolute_uri(rel_url)
        return rel_url

    def has_pending_join_request(self, user):
        return self.join_requests.filter(
            user=user, status=JoinRequest.Status.PENDING
        ).exists()


class JoinRequest(models.Model):
    """
    Represents a "click" on a JoinLink
    """

    class Status(models.TextChoices):
        PENDING = "pending", _("pending")
        ACCEPTED = "accepted", _("accepted")
        REJECTED = "rejected", _("rejected")

    join_link = models.ForeignKey(
        JoinLink,
        on_delete=models.DO_NOTHING,
        related_name="join_requests",
        editable=False,
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        editable=False,
        related_name="join_requests",
    )
    status = models.CharField(
        choices=Status.choices,
        max_length=max(len(c) for c in Status.values),
        default=Status.PENDING,
    )
    decided_at = models.DateTimeField(null=True)

    def is_accepted(self):
        return self.status == JoinRequest.Status.ACCEPTED

    def is_rejected(self):
        return self.status == JoinRequest.Status.REJECTED

    def is_pending(self):
        return self.status == JoinRequest.Status.PENDING

    @transaction.atomic
    def _update_status(self, status):
        if not self.is_pending():
            raise DataError(
                "Attempted to update join link that has already been decided!"
            )
        self.status = status
        self.decided_at = timezone.now()
        self.save(update_fields=["status", "decided_at"])

    def accept(self):
        self._update_status(JoinRequest.Status.ACCEPTED)

    def reject(self):
        self._update_status(JoinRequest.Status.REJECTED)


PUB_TYPE_CHOICES = [
    ("preprint", "Preprint"),
    ("journal article", "Journal Article"),
    ("conference paper", "Conference Paper"),
    ("conference short paper", "Conference Short Paper"),
    ("conference poster", "Conference Poster"),
    ("conference demo", "Conference Demo"),
    ("tech report", "Tech Report"),
    ("ms thesis", "MS Thesis"),
    ("phd thesis", "PhD Thesis"),
    ("thesis", "Thesis"),
    ("software", "Software"),
    ("book chapter", "Book Chapter"),
    ("patent", "Patent"),
    ("poster", "Poster"),
    ("other", "Other"),
]

PUB_TYPE_VALUES = [v for v, _ in PUB_TYPE_CHOICES]


class Publication(models.Model):
    STATUS_SUBMITTED = "SUBMITTED"
    STATUS_APPROVED = "APPROVED"
    STATUS_REFERENCE_ONLY = "REFERENCE_ONLY"
    STATUS_PRODUCED_BY_CHAMELEON = "PRODUCED_BY_CHAMELEON"
    STATUS_REJECTED = "REJECTED"
    STATUS_DELETED = "DELETED"

    STATUSES = [
        (STATUS_SUBMITTED, "Submitted"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_REFERENCE_ONLY, "References, does not use Chameleon"),
        (STATUS_REJECTED, "Rejected"),
        (STATUS_DELETED, "Deleted"),
        (STATUS_PRODUCED_BY_CHAMELEON, "Produced by the Chameleon team"),
    ]

    # keys to report in __repr__
    PUBLICATION_REPORT_FIELDS = [
        "id",
        "title",
        "author",
        "year",
        "publication_type",
        "forum",
        "bibtex_source",
        "link",
        "doi",
        "status",
    ]

    tas_project_id = models.IntegerField(null=True)
    project = models.ForeignKey(
        Project,
        related_name="project_publication",
        null=True,
        on_delete=models.CASCADE,
        blank=True,
    )
    publication_type = models.CharField(
        max_length=50, null=False, choices=PUB_TYPE_CHOICES, default="other"
    )
    forum = models.CharField(max_length=500, null=True, blank=True)
    title = models.CharField(max_length=500, null=False)
    year = models.IntegerField(null=True, blank=True)
    month = models.IntegerField(null=True, blank=True)
    author = models.CharField(max_length=500, null=False)
    bibtex_source = models.TextField()
    link = models.CharField(max_length=500, null=True, blank=True)
    added_by_username = models.CharField(max_length=100)
    doi = models.CharField(max_length=500, null=True, blank=True)
    status = models.CharField(choices=STATUSES, max_length=30, null=False)
    checked_for_duplicates = models.BooleanField(default=False, null=False)
    submitted_date = models.DateField(default=timezone.now, null=True, blank=True)
    reviewed_date = models.DateField(default=timezone.now, null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    reviewed_comment = models.TextField(null=True, blank=True)
    ticket_id = models.CharField(max_length=100, null=True, blank=True)
    venue_edition = models.ForeignKey(
        "VenueEdition",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="publications",
    )

    def __str__(self) -> str:
        short_title = self.title
        if len(self.title) > 60:
            short_title = self.title[:60] + "..."
        return f"{self.id}: {self.status} '{short_title}', {self.year}"

    def delete_pub(self, using=None, keep_parents=False):
        self.status = self.STATUS_DELETED
        self.save()

    def pub_admin_page(self):
        path = reverse(
            f"admin:{self._meta.app_label}_{self._meta.model_name}_change",
            args=[self.pk],
        )
        site = Site.objects.get_current()
        domain = site.domain if site else ""
        return f"https://{domain}{path}"


class ChameleonPublication(models.Model):
    title = models.CharField(max_length=500, null=False)
    semantic_scholar_ref = models.CharField(max_length=40, null=True)
    scopus_ref = models.CharField(max_length=40, null=True)
    openalex_ref = models.CharField(max_length=100, null=True)

    def __str__(self) -> str:
        return f"{self.title}"


class Funding(models.Model):
    project = models.ForeignKey(
        Project, related_name="project_funding", null=True, on_delete=models.CASCADE
    )
    is_active = models.BooleanField(default=True, null=False)
    agency = models.CharField(max_length=200, null=False)
    award = models.CharField(max_length=200, null=True)
    grant_name = models.CharField(max_length=500, null=True)

    def __str__(self) -> str:
        return f"{self.agency} {self.award}-{self.grant_name}"


class PublicationSource(models.Model):
    """DEPRECATED: Use RawPublication instead!

    Model to hold information about source of publication and number of citations"""

    USER_REPORTED = "user_reported"
    SCOPUS = "scopus"
    SEMANTIC_SCHOLAR = "semantic_scholar"
    GOOGLE_SCHOLAR = "google_scholar"

    SOURCES = [
        (USER_REPORTED, "User Reported"),
        (SCOPUS, "Scopus"),
        (SEMANTIC_SCHOLAR, "Semantic scholar"),
        (GOOGLE_SCHOLAR, "Google Scholar"),
    ]

    APPROVED_WITH_PUBLICATION = "publication"
    APPROVED_WITH_JUSTIFICATION = "justification"
    APPROVED_WITH_EMAIL = "email"
    APPROVED_WITH_FORM_ATTESTATION = "form_attestation"

    APPROVED_WITH = [
        (APPROVED_WITH_PUBLICATION, "Publication"),
        (APPROVED_WITH_JUSTIFICATION, "Justification"),
        (APPROVED_WITH_EMAIL, "Email"),
        (APPROVED_WITH_FORM_ATTESTATION, "Form Attestation"),
    ]

    SOURCE_REPORT_FIELDS = [
        "name",
        "is_found_by_algorithm",
        "cites_chameleon",
        "acknowledges_chameleon",
        "approved_with",
    ]

    publication = models.ForeignKey(
        Publication, related_name="sources", on_delete=models.CASCADE
    )
    name = models.CharField(max_length=30, choices=SOURCES)
    citation_count = models.IntegerField(default=0, null=False)
    # auto_add_now does not allow to insert with a custom datetime
    entry_created_date = models.DateField(default=timezone.now)
    # if the publication identified by the source
    # using our algorithm to find publications ref Chamaeleon
    is_found_by_algorithm = models.BooleanField(default=False, null=False)
    cites_chameleon = models.BooleanField(default=False, null=False)
    acknowledges_chameleon = models.BooleanField(default=False, null=False)
    approved_with = models.CharField(
        choices=APPROVED_WITH, max_length=30, null=True, blank=True
    )
    source_id = models.CharField(
        null=True,
        blank=True,
        max_length=1024,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["publication", "name"], name="Unique source for a publication"
            ),
        ]

    def save(self, *args, **kwargs):
        if self.approved_with:
            self.approved_with = self.approved_with.lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

    # def __repr__(self) -> str:
    #     # line_format = "{0:24} : {1}"
    #     # lines = [
    #     #     line_format.format(ck, getattr(self, ck))
    #     #     for ck in self.SOURCE_REPORT_FIELDS
    #     # ]
    #     # return "\n" + "\n".join(lines)


class RawPublication(models.Model):
    USER_REPORTED = "user_reported"
    SCOPUS = "scopus"
    SEMANTIC_SCHOLAR = "semantic_scholar"
    GOOGLE_SCHOLAR = "google_scholar"
    SCIENCE_DIRECT = "science_direct"
    OPENALEX = "openalex"

    SOURCES = [
        (USER_REPORTED, "User Reported"),
        (SCOPUS, "Scopus"),
        (SEMANTIC_SCHOLAR, "Semantic scholar"),
        (GOOGLE_SCHOLAR, "Google Scholar"),
        (SCIENCE_DIRECT, "Science Direct"),
        (OPENALEX, "OpenAlex"),
    ]

    APPROVED_WITH_PUBLICATION = "publication"
    APPROVED_WITH_JUSTIFICATION = "justification"
    APPROVED_WITH_EMAIL = "email"
    APPROVED_WITH_FORM_ATTESTATION = "form_attestation"

    APPROVED_WITH = [
        (APPROVED_WITH_PUBLICATION, "Publication"),
        (APPROVED_WITH_JUSTIFICATION, "Justification"),
        (APPROVED_WITH_EMAIL, "Email"),
        (APPROVED_WITH_FORM_ATTESTATION, "Form Attestation"),
    ]

    SOURCE_REPORT_FIELDS = [
        "name",
        "is_found_by_algorithm",
        "cites_chameleon",
        "acknowledges_chameleon",
        "approved_with",
    ]

    publication = models.ForeignKey(
        Publication, related_name="raw_sources", on_delete=models.CASCADE
    )
    name = models.CharField(max_length=30, choices=SOURCES)
    citation_count = models.IntegerField(default=0, null=False)
    # auto_add_now does not allow to insert with a custom datetime
    entry_created_date = models.DateField(default=timezone.now)
    # if the publication identified by the source
    # using our algorithm to find publications ref Chamaeleon
    is_found_by_algorithm = models.BooleanField(default=False, null=False)
    cites_chameleon = models.BooleanField(default=False, null=False)
    acknowledges_chameleon = models.BooleanField(default=False, null=False)
    approved_with = models.CharField(
        choices=APPROVED_WITH, max_length=30, null=True, blank=True
    )
    source_id = models.CharField(
        null=True,
        blank=True,
        max_length=1024,
    )
    project = models.ForeignKey(
        Project,
        null=True,
        on_delete=models.CASCADE,
        related_name="raw_pubs",
        blank=True,
    )
    publication_type = models.CharField(max_length=50, null=False)
    forum = models.CharField(max_length=500, null=True, blank=True)
    title = models.CharField(max_length=500, null=False)
    year = models.IntegerField(null=True, blank=True)
    month = models.IntegerField(null=True, blank=True)
    author = models.CharField(max_length=500, null=False)
    bibtex_source = models.TextField()
    link = models.CharField(max_length=500, null=True, blank=True)
    added_by_username = models.CharField(max_length=100)
    doi = models.CharField(max_length=500, null=True, blank=True)
    checked_for_duplicates = models.BooleanField(default=False, null=False)
    audit_date = models.DateField(null=True, blank=True)
    chameleon_publications = models.ManyToManyField(
        "ChameleonPublication",
        blank=True,
        related_name="raw_publications",
        help_text="Chameleon publications that cite this source",
    )
    publication_queries = models.ManyToManyField(
        "PublicationQuery",
        blank=True,
        related_name="raw_publications",
        help_text="Queries that found this publication",
    )

    @classmethod
    def from_publication(cls, pub: Publication, name: str = None):
        return cls(
            publication=pub,
            name=name,
            publication_type=pub.publication_type,
            forum=pub.forum,
            title=pub.title,
            year=pub.year,
            month=pub.month,
            author=pub.author,
            bibtex_source=pub.bibtex_source,
            link=pub.link,
            added_by_username=pub.added_by_username,
            doi=pub.doi,
            checked_for_duplicates=pub.checked_for_duplicates,
        )

    def save(self, *args, **kwargs):
        if self.approved_with:
            self.approved_with = self.approved_with.lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"({self.name}) {self.title}"


class PublicationDuplicate(models.Model):
    """Model to hold information about duplicate publications"""

    duplicate = models.ForeignKey(
        Publication, related_name="duplicate_of", on_delete=models.CASCADE
    )
    original = models.ForeignKey(
        Publication, related_name="duplicates", on_delete=models.CASCADE
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["duplicate", "original"],
                name="Unique duplicate to its duplicate of publication",
            )
        ]


class PublicationQuery(models.Model):
    source_type = models.CharField(
        max_length=50, null=False, choices=RawPublication.SOURCES
    )
    query = models.TextField(null=False)

    def __str__(self):
        return f"{self.source_type}: {self.query}"


class VenueSeries(models.Model):
    class Organization(models.TextChoices):
        ACM = "acm", "ACM"
        IEEE = "ieee", "IEEE"
        USENIX = "usenix", "USENIX"
        SPRINGER = "springer", "Springer"
        ELSEVIER = "elsevier", "Elsevier"
        OTHER = "other", "Other"
        UNKNOWN = "unknown", "Unknown"

    class VenueType(models.TextChoices):
        CONFERENCE = "conference", "Conference"
        JOURNAL = "journal", "Journal"
        WORKSHOP = "workshop", "Workshop"
        SYMPOSIUM = "symposium", "Symposium"
        PREPRINT_SERVER = "preprint_server", "Preprint Server"
        OTHER = "other", "Other"
        UNKNOWN = "unknown", "Unknown"

    name = models.CharField(max_length=512, unique=True)
    organization = models.CharField(
        max_length=32, choices=Organization.choices, default=Organization.UNKNOWN
    )
    venue_type = models.CharField(
        max_length=32, choices=VenueType.choices, default=VenueType.UNKNOWN
    )
    host_series = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="workshops",
        help_text="For workshops: the conference series that hosts this workshop",
    )
    source = models.CharField(
        max_length=32,
        default="ai",
        help_text="ai | heuristic | manual",
    )
    source_comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class VenueSeriesAlias(models.Model):
    series = models.ForeignKey(
        VenueSeries, on_delete=models.CASCADE, related_name="aliases"
    )
    alias = models.CharField(max_length=512, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.alias


class VenueEdition(models.Model):
    series = models.ForeignKey(
        VenueSeries, on_delete=models.CASCADE, related_name="editions"
    )
    year = models.PositiveIntegerField()
    location = models.CharField(max_length=256, blank=True, default="")
    proceedings_url = models.URLField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("series", "year")

    def __str__(self):
        return f"{self.series.name} {self.year}"


class PublicationCitation(models.Model):
    publication = models.OneToOneField(
        Publication, related_name="citation", on_delete=models.CASCADE
    )
    scopus_citation_count = models.IntegerField(default=0)
    semantic_scholar_citation_count = models.IntegerField(default=0)
    openalex_citation_count = models.IntegerField(default=0)
    scopus_source_id = models.CharField(max_length=1024, null=True, blank=True)
    semantic_scholar_source_id = models.CharField(
        max_length=1024, null=True, blank=True
    )
    openalex_source_id = models.CharField(max_length=1024, null=True, blank=True)
