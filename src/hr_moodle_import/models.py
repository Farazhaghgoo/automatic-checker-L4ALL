"""Domain models for HR learner rows, Moodle entities, validation, and batch outcomes."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class HRRow:
    """Single normalized learner-course assignment originating from an HR CSV row."""

    source_row_number: int
    employee_id: str
    first_name: str
    last_name: str
    email: str
    course_code: str
    auth_method: str
    raw_course_cell: str = ""

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


@dataclass(frozen=True)
class ValidationIssue:
    """Row-level or cross-row validation problem with HR-facing guidance."""

    code: str
    reason: str
    suggested_action: str
    severity: str = "error"  # "error" | "warning"


@dataclass(frozen=True)
class ValidatedAssignment:
    """An HRRow paired with all validation issues discovered locally."""

    row: HRRow
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def has_errors(self) -> bool:
        return any(issue.severity == "error" for issue in self.issues)


@dataclass(frozen=True)
class SiteInfo:
    """Metadata returned by Moodle `core_webservice_get_site_info`."""

    sitename: str
    siteurl: str
    release: str = ""
    version: str = ""
    available_functions: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class MoodleUser:
    """Subset of a Moodle user record needed for safe reconciliation."""

    id: int
    username: str
    email: str
    firstname: str
    lastname: str
    idnumber: str = ""
    auth: str = "manual"
    suspended: bool = False


@dataclass(frozen=True)
class MoodleCourse:
    """Subset of a Moodle course record needed for enrolment lookup."""

    id: int
    shortname: str
    fullname: str
    idnumber: str = ""
    visible: bool = True


@dataclass(frozen=True)
class IdentityResolution:
    """Result of reconciling an HR learner against Moodle user accounts."""

    status: str
    # Possible statuses:
    # - "new_user"
    # - "matched_existing"
    # - "ambiguous_match"
    # - "email_changed_review"
    # - "suspended_account_review"
    # - "unverified_offline"
    matched_user: MoodleUser | None
    planned_username: str
    reason: str = ""
    suggested_action: str = ""


@dataclass(frozen=True)
class RowResult:
    """Row-level import or preview result formatted for HR's Excel CSV report."""

    batch_id: str
    mode: str
    source_row_number: int
    employee_id: str
    learner_name: str
    email: str
    course_code: str
    overall_outcome: str
    verification_level: str
    account_outcome: str
    moodle_username: str
    enrolment_outcome: str
    email_welcome_trigger: str
    email_delivery_status: str
    reason: str
    suggested_action: str


@dataclass(frozen=True)
class BatchRunSummary:
    """Summary returned by an import or preview batch execution."""

    batch_id: str
    mode: str
    source_file: str
    file_sha256: str
    report_path: str
    results: tuple[RowResult, ...]
    skipped_concurrent_lock: bool = False

    @property
    def counts_by_outcome(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.results:
            counts[item.overall_outcome] = counts.get(item.overall_outcome, 0) + 1
        return counts
