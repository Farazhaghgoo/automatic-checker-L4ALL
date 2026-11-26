"""Core preview, apply, recovery, and shared-folder batch orchestration engine."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil

from .config import AppConfig, ConfigError, redact_secrets
from .identity import build_planned_username, resolve_learner_identity
from .models import (
    BatchRunSummary,
    HRRow,
    IdentityResolution,
    MoodleCourse,
    MoodleUser,
    RowResult,
    ValidatedAssignment,
)
from .moodle_client import (
    IndeterminateMoodleError,
    MoodleBackend,
    MoodleError,
    MoodleRestClient,
    SimulatedMoodleBackend,
)
from .reporter import load_delivery_evidence, write_hr_report_csv
from .state_store import (
    ConcurrentFileLockError,
    StateStore,
    compute_file_sha256,
    generate_batch_id,
)
from .validator import parse_and_validate_hr_csv


@dataclass
class _InBatchAccountState:
    user: MoodleUser
    created_in_this_batch: bool
    recovered_from_prior_interruption: bool
    enrolled_course_ids: set[int]


def build_moodle_backend(
    config: AppConfig,
    mode: str,
    force_offline: bool = False,
    interrupt_before_enrol_usernames: set[str] | None = None,
) -> MoodleBackend | None:
    """Instantiate the configured Moodle backend (or None when running an offline preview)."""
    if force_offline or config.moodle.backend == "offline":
        if mode == "apply":
            raise ConfigError("Cannot run 'apply' with offline backend. Configure 'moodle_rest' or 'simulated'.")
        return None

    if config.moodle.backend == "simulated":
        state_file = config.moodle.simulated_state_file or (config.project_root / "var/simulated_moodle_state.json")
        return SimulatedMoodleBackend(
            state_file=state_file,
            seed_file=config.moodle.simulated_seed_file,
            site_url=config.moodle.site_url,
            interrupt_before_enrol_usernames=interrupt_before_enrol_usernames,
        )

    # moodle_rest
    token = config.get_moodle_token(required=(mode == "apply"))
    if not token and mode == "preview":
        # Gracefully fall back to offline preview if live credentials haven't been provided yet
        return None

    return MoodleRestClient(
        site_url=config.moodle.site_url,
        token=token,
        timeout_seconds=config.moodle.timeout_seconds,
        verify_tls=config.moodle.verify_tls,
    )


class ImportEngine:
    """Executes HR-to-Moodle `preview`, `apply`, and scheduled folder runs using identical rules."""

    def __init__(self, config: AppConfig, state_store: StateStore | None = None) -> None:
        self.config = config
        self.state_store = state_store or StateStore(config.paths.state_db)

    def process_file(
        self,
        csv_path: Path,
        mode: str,
        report_path: Path | None = None,
        backend: MoodleBackend | None = None,
        force_offline_preview: bool = False,
        delivery_evidence_csv: Path | None = None,
        interrupt_before_enrol_usernames: set[str] | None = None,
    ) -> BatchRunSummary:
        if mode not in ("preview", "apply"):
            raise ValueError(f"Unsupported mode '{mode}': expected 'preview' or 'apply'.")

        resolved_csv = csv_path.resolve()
        file_sha256 = compute_file_sha256(resolved_csv)
        batch_id = generate_batch_id(file_sha256)

        active_backend = backend
        if active_backend is None:
            active_backend = build_moodle_backend(
                self.config,
                mode=mode,
                force_offline=(force_offline_preview if mode == "preview" else False),
                interrupt_before_enrol_usernames=interrupt_before_enrol_usernames,
            )

        effective_mode = (
            "apply"
            if mode == "apply"
            else ("preview_offline" if active_backend is None else "preview_live")
        )

        if report_path is None:
            suffix = "preview" if mode == "preview" else "apply"
            report_path = self.config.paths.reports_dir / f"{resolved_csv.stem}_{batch_id}_{suffix}_report.csv"
        resolved_report = report_path.resolve()

        if mode == "preview":
            if active_backend is not None:
                active_backend.verify_target_site(self.config.environment.allowed_test_site_url)
            assignments = parse_and_validate_hr_csv(resolved_csv, self.config)
            results = self._run_preview(batch_id, effective_mode, assignments, active_backend)
            write_hr_report_csv(results, resolved_report)
            return BatchRunSummary(
                batch_id=batch_id,
                mode=effective_mode,
                source_file=str(resolved_csv),
                file_sha256=file_sha256,
                report_path=str(resolved_report),
                results=tuple(results),
            )

        # Apply mode: enforce test-site lock + atomic batch file lock
        assert active_backend is not None
        active_backend.verify_target_site(self.config.environment.allowed_test_site_url)
        delivery_evidence = load_delivery_evidence(delivery_evidence_csv)

        with self.state_store.claim_file_lock(file_sha256, batch_id):
            self.state_store.start_batch(batch_id, effective_mode, str(resolved_csv), file_sha256)
            try:
                assignments = parse_and_validate_hr_csv(resolved_csv, self.config)
                results = self._run_apply(
                    batch_id=batch_id,
                    assignments=assignments,
                    backend=active_backend,
                    delivery_evidence=delivery_evidence,
                )
                write_hr_report_csv(results, resolved_report)
                has_review = any(r.overall_outcome == "review_required" for r in results)
                batch_status = "completed_with_review" if has_review else "completed"
                self.state_store.finish_batch(batch_id, batch_status, str(resolved_report))
            except Exception:
                self.state_store.finish_batch(batch_id, "failed", str(resolved_report))
                raise

        return BatchRunSummary(
            batch_id=batch_id,
            mode=effective_mode,
            source_file=str(resolved_csv),
            file_sha256=file_sha256,
            report_path=str(resolved_report),
            results=tuple(results),
        )

    def process_inbox_folder(
        self,
        inbox_dir: Path | None = None,
        delivery_evidence_csv: Path | None = None,
    ) -> list[BatchRunSummary]:
        """Scheduled-run entry point: atomically claims CSV files in inbox/ and invokes process_file."""
        target_inbox = (inbox_dir or self.config.paths.inbox_dir).resolve()
        processing_dir = self.config.paths.processing_dir.resolve()
        processed_dir = self.config.paths.processed_dir.resolve()
        failed_dir = self.config.paths.failed_dir.resolve()

        for folder in (target_inbox, processing_dir, processed_dir, failed_dir):
            folder.mkdir(parents=True, exist_ok=True)

        summaries: list[BatchRunSummary] = []
        candidates = sorted(p for p in target_inbox.glob("*.csv") if p.is_file())

        for candidate in candidates:
            claimed_path = processing_dir / candidate.name
            try:
                # Atomic filesystem move prevents two folder-watchers on the same share claiming one file
                candidate.replace(claimed_path)
            except OSError:
                # Another scheduled worker moved or locked this file milliseconds earlier
                continue

            try:
                summary = self.process_file(
                    csv_path=claimed_path,
                    mode="apply",
                    delivery_evidence_csv=delivery_evidence_csv,
                )
                dest = processed_dir / f"{summary.batch_id}_{claimed_path.name}"
                shutil.move(str(claimed_path), str(dest))
                summaries.append(summary)
            except ConcurrentFileLockError:
                # Put back or skip cleanly if locked by SHA256 elsewhere
                dest = processed_dir / f"skipped_concurrent_{claimed_path.name}"
                shutil.move(str(claimed_path), str(dest))
            except Exception:
                dest = failed_dir / claimed_path.name
                if claimed_path.exists():
                    shutil.move(str(claimed_path), str(dest))
                raise

        return summaries

    def _build_rejected_result(
        self,
        batch_id: str,
        mode: str,
        verification_level: str,
        assignment: ValidatedAssignment,
    ) -> RowResult:
        row = assignment.row
        reasons = " ".join(issue.reason for issue in assignment.issues)
        actions = " ".join(issue.suggested_action for issue in assignment.issues)
        return RowResult(
            batch_id=batch_id,
            mode=mode,
            source_row_number=row.source_row_number,
            employee_id=row.employee_id,
            learner_name=row.full_name,
            email=row.email,
            course_code=row.course_code,
            overall_outcome="rejected_fix_row",
            verification_level=verification_level,
            account_outcome="not_applicable_rejected",
            moodle_username="",
            enrolment_outcome="not_enrolled_rejected",
            email_welcome_trigger="none",
            email_delivery_status="not_triggered",
            reason=reasons,
            suggested_action=actions,
        )

    def _lookup_courses_map(
        self,
        assignments: list[ValidatedAssignment],
        backend: MoodleBackend,
    ) -> tuple[dict[str, MoodleCourse | None], dict[str, str]]:
        courses_by_key: dict[str, MoodleCourse | None] = {}
        course_errors: dict[str, str] = {}
        lookup_field = self.config.moodle.course_lookup_field
        for item in assignments:
            if item.has_errors:
                continue
            key = item.row.course_code.lower()
            if key in courses_by_key or key in course_errors:
                continue
            try:
                courses_by_key[key] = backend.get_course_by_field(lookup_field, item.row.course_code)
            except MoodleError as exc:
                course_errors[key] = str(exc)
        return courses_by_key, course_errors

    def _run_preview(
        self,
        batch_id: str,
        effective_mode: str,
        assignments: list[ValidatedAssignment],
        backend: MoodleBackend | None,
    ) -> list[RowResult]:
        if backend is None:
            results: list[RowResult] = []
            seen_new_emps: set[str] = set()
            for item in assignments:
                if item.has_errors:
                    results.append(self._build_rejected_result(batch_id, effective_mode, "unverified_offline", item))
                    continue
                row = item.row
                planned_username = build_planned_username(row, self.config)
                emp_key = row.employee_id.lower()
                seen_before = emp_key in seen_new_emps
                seen_new_emps.add(emp_key)
                results.append(
                    RowResult(
                        batch_id=batch_id,
                        mode=effective_mode,
                        source_row_number=row.source_row_number,
                        employee_id=row.employee_id,
                        learner_name=row.full_name,
                        email=row.email,
                        course_code=row.course_code,
                        overall_outcome="ready_unverified_offline",
                        verification_level="unverified_offline",
                        account_outcome=(
                            "unverified_same_learner_in_batch" if seen_before else "unverified_offline_lookup"
                        ),
                        moodle_username=planned_username,
                        enrolment_outcome="unverified_offline_lookup",
                        email_welcome_trigger="none",
                        email_delivery_status="not_triggered",
                        reason=(
                            "Local CSV checks passed. Existing Moodle accounts and course existence are unverified "
                            "(offline preview; no Moodle changes or emails sent)."
                        ),
                        suggested_action="Run preview with live test-site credentials to verify Moodle accounts and courses.",
                    )
                )
            return results

        # Live/Simulated read-only preview against Moodle
        courses_map, course_errors = self._lookup_courses_map(assignments, backend)
        identity_cache: dict[str, IdentityResolution] = {}
        enrolled_cache: dict[int, set[int]] = {}
        seen_new_in_batch: set[str] = set()
        results = []

        for item in assignments:
            if item.has_errors:
                results.append(self._build_rejected_result(batch_id, effective_mode, "verified_moodle", item))
                continue

            row = item.row
            emp_key = row.employee_id.lower()
            if emp_key not in identity_cache:
                identity_cache[emp_key] = resolve_learner_identity(row, backend, self.config)
            ident = identity_cache[emp_key]

            if ident.status in ("ambiguous_match", "email_changed_review", "suspended_account_review"):
                results.append(
                    RowResult(
                        batch_id=batch_id,
                        mode=effective_mode,
                        source_row_number=row.source_row_number,
                        employee_id=row.employee_id,
                        learner_name=row.full_name,
                        email=row.email,
                        course_code=row.course_code,
                        overall_outcome="review_required",
                        verification_level="verified_moodle",
                        account_outcome=f"flagged_{ident.status}",
                        moodle_username=ident.matched_user.username if ident.matched_user else ident.planned_username,
                        enrolment_outcome="not_enrolled_account_flagged",
                        email_welcome_trigger="none",
                        email_delivery_status="not_triggered",
                        reason=ident.reason,
                        suggested_action=ident.suggested_action,
                    )
                )
                continue

            course_key = row.course_code.lower()
            if course_key in course_errors or courses_map.get(course_key) is None:
                err_detail = course_errors.get(
                    course_key,
                    f"Course '{row.course_code}' was not found in Moodle ({self.config.moodle.course_lookup_field}).",
                )
                acct_preview = (
                    "would_use_existing_account"
                    if ident.status == "matched_existing"
                    else "held_until_course_verified"
                )
                results.append(
                    RowResult(
                        batch_id=batch_id,
                        mode=effective_mode,
                        source_row_number=row.source_row_number,
                        employee_id=row.employee_id,
                        learner_name=row.full_name,
                        email=row.email,
                        course_code=row.course_code,
                        overall_outcome="review_required",
                        verification_level="verified_moodle",
                        account_outcome=acct_preview,
                        moodle_username=ident.planned_username,
                        enrolment_outcome="flagged_unknown_course",
                        email_welcome_trigger="none",
                        email_delivery_status="not_triggered",
                        reason=err_detail,
                        suggested_action=(
                            f"Verify the exact Moodle course {self.config.moodle.course_lookup_field} for "
                            f"'{row.course_code}' with the training administrator before importing."
                        ),
                    )
                )
                continue

            course = courses_map[course_key]
            assert course is not None

            if ident.status == "matched_existing":
                assert ident.matched_user is not None
                uid = ident.matched_user.id
                if uid not in enrolled_cache:
                    enrolled_cache[uid] = {c.id for c in backend.get_user_courses(uid)}
                if course.id in enrolled_cache[uid]:
                    results.append(
                        RowResult(
                            batch_id=batch_id,
                            mode=effective_mode,
                            source_row_number=row.source_row_number,
                            employee_id=row.employee_id,
                            learner_name=row.full_name,
                            email=row.email,
                            course_code=row.course_code,
                            overall_outcome="already_up_to_date",
                            verification_level="verified_moodle",
                            account_outcome="would_use_existing_account",
                            moodle_username=ident.matched_user.username,
                            enrolment_outcome="already_enrolled_no_change",
                            email_welcome_trigger="none",
                            email_delivery_status="not_triggered",
                            reason=(
                                f"Preview: '{ident.matched_user.username}' already exists and is already enrolled in "
                                f"'{course.shortname}'. No changes or emails needed."
                            ),
                            suggested_action="No action needed.",
                        )
                    )
                else:
                    results.append(
                        RowResult(
                            batch_id=batch_id,
                            mode=effective_mode,
                            source_row_number=row.source_row_number,
                            employee_id=row.employee_id,
                            learner_name=row.full_name,
                            email=row.email,
                            course_code=row.course_code,
                            overall_outcome="ready_to_import",
                            verification_level="verified_moodle",
                            account_outcome="would_use_existing_account",
                            moodle_username=ident.matched_user.username,
                            enrolment_outcome="would_enrol",
                            email_welcome_trigger="none",
                            email_delivery_status="not_triggered",
                            reason=(
                                f"Preview: would keep existing account '{ident.matched_user.username}' (preserving "
                                f"password, sign-in method, and training history) and enrol in '{course.shortname}'."
                            ),
                            suggested_action="Run 'apply' to enrol this returning learner.",
                        )
                    )
            else:
                first_in_batch = emp_key not in seen_new_in_batch
                seen_new_in_batch.add(emp_key)
                results.append(
                    RowResult(
                        batch_id=batch_id,
                        mode=effective_mode,
                        source_row_number=row.source_row_number,
                        employee_id=row.employee_id,
                        learner_name=row.full_name,
                        email=row.email,
                        course_code=row.course_code,
                        overall_outcome="ready_to_import",
                        verification_level="verified_moodle",
                        account_outcome=(
                            "would_create_account" if first_in_batch else "would_reuse_new_batch_account"
                        ),
                        moodle_username=ident.planned_username,
                        enrolment_outcome="would_enrol",
                        email_welcome_trigger="none",
                        email_delivery_status="not_triggered",
                        reason=(
                            f"Preview: would create Moodle account '{ident.planned_username}' and enrol in '{course.shortname}'."
                            if first_in_batch
                            else f"Preview: would enrol newly created batch account '{ident.planned_username}' in '{course.shortname}'."
                        ),
                        suggested_action="Run 'apply' to create the account and enrol the learner.",
                    )
                )

        return results

    def _run_apply(
        self,
        batch_id: str,
        assignments: list[ValidatedAssignment],
        backend: MoodleBackend,
        delivery_evidence: dict[str, str],
    ) -> list[RowResult]:
        courses_map, course_errors = self._lookup_courses_map(assignments, backend)
        in_batch_accounts: dict[str, _InBatchAccountState] = {}
        flagged_identities: dict[str, IdentityResolution] = {}
        results: list[RowResult] = []

        for item in assignments:
            row = item.row
            if item.has_errors:
                res = self._build_rejected_result(batch_id, "apply", "verified_moodle", item)
                self._record_row(res)
                results.append(res)
                continue

            emp_key = row.employee_id.lower()
            course_key = row.course_code.lower()

            # Step A: If learner was already flagged earlier in this same batch, report consistently
            if emp_key in flagged_identities:
                ident = flagged_identities[emp_key]
                res = RowResult(
                    batch_id=batch_id,
                    mode="apply",
                    source_row_number=row.source_row_number,
                    employee_id=row.employee_id,
                    learner_name=row.full_name,
                    email=row.email,
                    course_code=row.course_code,
                    overall_outcome="review_required",
                    verification_level="verified_moodle",
                    account_outcome=f"flagged_{ident.status}",
                    moodle_username=ident.matched_user.username if ident.matched_user else ident.planned_username,
                    enrolment_outcome="not_enrolled_account_flagged",
                    email_welcome_trigger="none",
                    email_delivery_status="not_triggered",
                    reason=ident.reason,
                    suggested_action=ident.suggested_action,
                )
                self._record_row(res)
                results.append(res)
                continue

            # Step B: Check identity BEFORE deciding on unknown-course orphan protection
            if emp_key not in in_batch_accounts:
                ident = resolve_learner_identity(row, backend, self.config)
                if ident.status in ("ambiguous_match", "email_changed_review", "suspended_account_review"):
                    flagged_identities[emp_key] = ident
                    res = RowResult(
                        batch_id=batch_id,
                        mode="apply",
                        source_row_number=row.source_row_number,
                        employee_id=row.employee_id,
                        learner_name=row.full_name,
                        email=row.email,
                        course_code=row.course_code,
                        overall_outcome="review_required",
                        verification_level="verified_moodle",
                        account_outcome=f"flagged_{ident.status}",
                        moodle_username=ident.matched_user.username if ident.matched_user else ident.planned_username,
                        enrolment_outcome="not_enrolled_account_flagged",
                        email_welcome_trigger="none",
                        email_delivery_status="not_triggered",
                        reason=ident.reason,
                        suggested_action=ident.suggested_action,
                    )
                    self._record_row(res)
                    results.append(res)
                    continue
            else:
                ident = None  # Account already prepared earlier in this batch

            # Step C: Check whether the requested course exists in Moodle BEFORE creating an orphan account
            if course_key in course_errors or courses_map.get(course_key) is None:
                err_detail = course_errors.get(
                    course_key,
                    f"Course '{row.course_code}' was not found in Moodle ({self.config.moodle.course_lookup_field}).",
                )
                if emp_key in in_batch_accounts:
                    acct_state = in_batch_accounts[emp_key]
                    acct_outcome = (
                        "existing_account_same_batch"
                        if acct_state.created_in_this_batch
                        else "existing_account_reused"
                    )
                    uname = acct_state.user.username
                elif ident is not None and ident.status == "matched_existing" and ident.matched_user is not None:
                    acct_outcome = "existing_account_reused"
                    uname = ident.matched_user.username
                else:
                    acct_outcome = "held_until_course_verified"
                    uname = ident.planned_username if ident else build_planned_username(row, self.config)

                res = RowResult(
                    batch_id=batch_id,
                    mode="apply",
                    source_row_number=row.source_row_number,
                    employee_id=row.employee_id,
                    learner_name=row.full_name,
                    email=row.email,
                    course_code=row.course_code,
                    overall_outcome="review_required",
                    verification_level="verified_moodle",
                    account_outcome=acct_outcome,
                    moodle_username=uname,
                    enrolment_outcome="flagged_unknown_course",
                    email_welcome_trigger="none",
                    email_delivery_status="not_triggered",
                    reason=err_detail,
                    suggested_action=(
                        f"Confirm the Moodle course {self.config.moodle.course_lookup_field} for "
                        f"'{row.course_code}' with the training administrator and re-run."
                    ),
                )
                self._record_row(res)
                results.append(res)
                continue

            course = courses_map[course_key]
            assert course is not None

            # Step D: Ensure learner's Moodle account exists (or create / reconcile it safely)
            acct_outcome_for_row: str
            first_created_for_this_row = False
            if emp_key not in in_batch_accounts:
                assert ident is not None
                if ident.status == "matched_existing":
                    assert ident.matched_user is not None
                    recovered = self.state_store.was_account_created_without_completed_enrolment(
                        row.employee_id, row.course_code
                    )
                    try:
                        existing_courses = {c.id for c in backend.get_user_courses(ident.matched_user.id)}
                    except MoodleError as exc:
                        res = self._build_indeterminate_result(
                            batch_id=batch_id,
                            row=row,
                            moodle_username=ident.matched_user.username,
                            account_outcome="existing_account_reused",
                            enrolment_outcome="unknown_review_required",
                            reason=f"Could not read existing enrolments from Moodle: {exc}",
                        )
                        self._record_row(res)
                        results.append(res)
                        continue

                    in_batch_accounts[emp_key] = _InBatchAccountState(
                        user=ident.matched_user,
                        created_in_this_batch=False,
                        recovered_from_prior_interruption=recovered,
                        enrolled_course_ids=existing_courses,
                    )
                    self.state_store.record_account_ready(
                        batch_id=batch_id,
                        employee_id=row.employee_id,
                        course_code=row.course_code,
                        moodle_user_id=ident.matched_user.id,
                        moodle_username=ident.matched_user.username,
                        created_now=False,
                        welcome_triggered_now=False,
                    )
                    acct_outcome_for_row = (
                        "existing_account_recovered" if recovered else "existing_account_reused"
                    )
                else:
                    # Brand-new learner: create Moodle account
                    created_user, acct_err_result = self._create_or_reconcile_user(
                        batch_id=batch_id,
                        row=row,
                        planned_username=ident.planned_username,
                        backend=backend,
                    )
                    if acct_err_result is not None:
                        self._record_row(acct_err_result)
                        results.append(acct_err_result)
                        continue
                    assert created_user is not None
                    welcome_queued = row.auth_method == "manual"
                    self.state_store.record_account_ready(
                        batch_id=batch_id,
                        employee_id=row.employee_id,
                        course_code=row.course_code,
                        moodle_user_id=created_user.id,
                        moodle_username=created_user.username,
                        created_now=True,
                        welcome_triggered_now=welcome_queued,
                    )
                    in_batch_accounts[emp_key] = _InBatchAccountState(
                        user=created_user,
                        created_in_this_batch=True,
                        recovered_from_prior_interruption=False,
                        enrolled_course_ids=set(),
                    )
                    acct_outcome_for_row = "account_created"
                    first_created_for_this_row = True
            else:
                acct_state = in_batch_accounts[emp_key]
                self.state_store.record_account_ready(
                    batch_id=batch_id,
                    employee_id=row.employee_id,
                    course_code=row.course_code,
                    moodle_user_id=acct_state.user.id,
                    moodle_username=acct_state.user.username,
                    created_now=acct_state.created_in_this_batch,
                    welcome_triggered_now=False,
                )
                if acct_state.created_in_this_batch:
                    acct_outcome_for_row = "existing_account_same_batch"
                elif (
                    self.state_store.was_account_created_without_completed_enrolment(
                        row.employee_id, row.course_code
                    )
                ):
                    acct_outcome_for_row = "existing_account_recovered"
                else:
                    acct_outcome_for_row = "existing_account_reused"

            # Step E: Enrol learner in course if not already enrolled
            acct_state = in_batch_accounts[emp_key]
            moodle_user = acct_state.user

            if course.id in acct_state.enrolled_course_ids:
                self.state_store.record_enrolment_outcome(
                    batch_id=batch_id,
                    employee_id=row.employee_id,
                    course_code=row.course_code,
                    moodle_user_id=moodle_user.id,
                    moodle_username=moodle_user.username,
                    enrolment_completed=True,
                    status="already_enrolled_no_change",
                )
                res = RowResult(
                    batch_id=batch_id,
                    mode="apply",
                    source_row_number=row.source_row_number,
                    employee_id=row.employee_id,
                    learner_name=row.full_name,
                    email=row.email,
                    course_code=row.course_code,
                    overall_outcome="already_up_to_date",
                    verification_level="verified_moodle",
                    account_outcome="existing_account_reused",
                    moodle_username=moodle_user.username,
                    enrolment_outcome="already_enrolled_no_change",
                    email_welcome_trigger="none_replay_no_change",
                    email_delivery_status="not_triggered",
                    reason=(
                        f"Learner '{moodle_user.username}' is already enrolled in '{course.shortname}'. "
                        "Skipped duplicate enrolment; no welcome email triggered."
                    ),
                    suggested_action="No action needed.",
                )
                self._record_row(res)
                results.append(res)
                continue

            enrol_res = self._enrol_or_reconcile(
                batch_id=batch_id,
                row=row,
                acct_state=acct_state,
                acct_outcome=acct_outcome_for_row,
                first_created_for_this_row=first_created_for_this_row,
                course=course,
                backend=backend,
                delivery_evidence=delivery_evidence,
            )
            self._record_row(enrol_res)
            results.append(enrol_res)

        return results

    def _create_or_reconcile_user(
        self,
        batch_id: str,
        row: HRRow,
        planned_username: str,
        backend: MoodleBackend,
    ) -> tuple[MoodleUser | None, RowResult | None]:
        try:
            created = backend.create_user(
                username=planned_username,
                firstname=row.first_name,
                lastname=row.last_name,
                email=row.email,
                idnumber=row.employee_id,
                auth=row.auth_method,
                create_password=(row.auth_method == "manual"),
            )
            return created, None
        except IndeterminateMoodleError as exc:
            # Moodle might already have accepted the user creation before the connection failed: check state!
            try:
                found = backend.get_users_by_field("username", planned_username)
                if not found and row.employee_id:
                    found = backend.get_users_by_field("idnumber", row.employee_id)
                if len(found) == 1:
                    return found[0], None
            except MoodleError:
                pass
            return None, self._build_indeterminate_result(
                batch_id=batch_id,
                row=row,
                moodle_username=planned_username,
                account_outcome="unknown_review_required",
                enrolment_outcome="not_attempted_account_uncertain",
                reason=(
                    f"Connection interrupted during account creation and Moodle state could not be confirmed: {exc}"
                ),
            )
        except MoodleError as exc:
            safe_reason = redact_secrets(str(exc), (self.config.get_moodle_token(required=False),))
            return None, RowResult(
                batch_id=batch_id,
                mode="apply",
                source_row_number=row.source_row_number,
                employee_id=row.employee_id,
                learner_name=row.full_name,
                email=row.email,
                course_code=row.course_code,
                overall_outcome="review_required",
                verification_level="verified_moodle",
                account_outcome="failed_moodle_error",
                moodle_username=planned_username,
                enrolment_outcome="not_enrolled_account_failed",
                email_welcome_trigger="none",
                email_delivery_status="not_triggered",
                reason=f"Moodle rejected account creation: {safe_reason}",
                suggested_action="Check the learner details and Moodle Web Service permissions, then re-run.",
            )

    def _enrol_or_reconcile(
        self,
        batch_id: str,
        row: HRRow,
        acct_state: _InBatchAccountState,
        acct_outcome: str,
        first_created_for_this_row: bool,
        course: MoodleCourse,
        backend: MoodleBackend,
        delivery_evidence: dict[str, str],
    ) -> RowResult:
        user = acct_state.user
        try:
            backend.enrol_user(
                user_id=user.id,
                course_id=course.id,
                role_id=self.config.moodle.student_role_id,
            )
        except IndeterminateMoodleError as exc:
            # Check Moodle state before deciding whether enrolment succeeded or remains unconfirmed
            try:
                refreshed_ids = {c.id for c in backend.get_user_courses(user.id)}
                if course.id not in refreshed_ids:
                    # Enrolment definitely did NOT land in Moodle yet; safe to report interrupted & retry next run
                    self.state_store.record_enrolment_outcome(
                        batch_id=batch_id,
                        employee_id=row.employee_id,
                        course_code=row.course_code,
                        moodle_user_id=user.id,
                        moodle_username=user.username,
                        enrolment_completed=False,
                        status="interrupted_before_enrolment",
                    )
                    return RowResult(
                        batch_id=batch_id,
                        mode="apply",
                        source_row_number=row.source_row_number,
                        employee_id=row.employee_id,
                        learner_name=row.full_name,
                        email=row.email,
                        course_code=row.course_code,
                        overall_outcome="review_required",
                        verification_level="verified_moodle",
                        account_outcome=acct_outcome,
                        moodle_username=user.username,
                        enrolment_outcome="interrupted_not_enrolled",
                        email_welcome_trigger=(
                            "new_account_welcome_queued" if first_created_for_this_row else "none"
                        ),
                        email_delivery_status=(
                            delivery_evidence.get(row.email, "unknown")
                            if first_created_for_this_row
                            else "not_triggered"
                        ),
                        reason=(
                            f"Account '{user.username}' is present in Moodle, but enrolment into '{course.shortname}' "
                            f"was interrupted ({exc})."
                        ),
                        suggested_action=(
                            "Re-run the file once Moodle connectivity is stable; the app will reuse this account "
                            "without sending a second password email and complete the enrolment."
                        ),
                    )
            except MoodleError:
                # Could NOT confirm whether Moodle accepted the enrolment
                self.state_store.record_enrolment_outcome(
                    batch_id=batch_id,
                    employee_id=row.employee_id,
                    course_code=row.course_code,
                    moodle_user_id=user.id,
                    moodle_username=user.username,
                    enrolment_completed=False,
                    status="unknown_review_required",
                )
                return self._build_indeterminate_result(
                    batch_id=batch_id,
                    row=row,
                    moodle_username=user.username,
                    account_outcome=acct_outcome,
                    enrolment_outcome="unknown_review_required",
                    welcome_trigger=(
                        "new_account_welcome_queued" if first_created_for_this_row else "none"
                    ),
                    delivery_status=(
                        delivery_evidence.get(row.email, "unknown")
                        if first_created_for_this_row
                        else "not_triggered"
                    ),
                    reason=(
                        f"Account '{user.username}' exists, but connection dropped during enrolment into "
                        f"'{course.shortname}' and Moodle state could not be verified: {exc}"
                    ),
                )
        except MoodleError as exc:
            self.state_store.record_enrolment_outcome(
                batch_id=batch_id,
                employee_id=row.employee_id,
                course_code=row.course_code,
                moodle_user_id=user.id,
                moodle_username=user.username,
                enrolment_completed=False,
                status="failed_moodle_enrol_error",
            )
            return RowResult(
                batch_id=batch_id,
                mode="apply",
                source_row_number=row.source_row_number,
                employee_id=row.employee_id,
                learner_name=row.full_name,
                email=row.email,
                course_code=row.course_code,
                overall_outcome="review_required",
                verification_level="verified_moodle",
                account_outcome=acct_outcome,
                moodle_username=user.username,
                enrolment_outcome="failed_moodle_error",
                email_welcome_trigger=(
                    "new_account_welcome_queued" if first_created_for_this_row else "none"
                ),
                email_delivery_status=(
                    delivery_evidence.get(row.email, "unknown") if first_created_for_this_row else "not_triggered"
                ),
                reason=f"Moodle rejected course enrolment for '{course.shortname}': {exc}",
                suggested_action="Verify Manual Enrolment is enabled on this Moodle course and re-run.",
            )

        acct_state.enrolled_course_ids.add(course.id)
        self.state_store.record_enrolment_outcome(
            batch_id=batch_id,
            employee_id=row.employee_id,
            course_code=row.course_code,
            moodle_user_id=user.id,
            moodle_username=user.username,
            enrolment_completed=True,
            status="enrolled",
        )

        # Determine welcome trigger & email delivery status transparently
        ev_status = delivery_evidence.get(row.email, "unknown")
        if first_created_for_this_row:
            welcome_trigger = (
                "new_account_welcome_queued" if row.auth_method == "manual" else "sso_account_created"
            )
            reason = (
                f"Created Moodle account '{user.username}' and enrolled in '{course.shortname}'. "
                "Moodle cron queues the new-account welcome; inbox delivery is unknown until mail logs/inbox check."
            )
        elif acct_outcome == "existing_account_same_batch":
            welcome_trigger = "covered_by_batch_account_welcome"
            reason = (
                f"Enrolled newly created batch account '{user.username}' in additional course '{course.shortname}'."
            )
        elif acct_outcome == "existing_account_recovered":
            welcome_trigger = "none_on_recovery_queued_in_prior_run"
            reason = (
                f"Recovered after prior interruption: reused account '{user.username}' (without triggering a second "
                f"welcome email) and completed enrolment in '{course.shortname}'."
            )
        else:
            welcome_trigger = "no_password_email_existing_account"
            reason = (
                f"Reused existing Moodle account '{user.username}' (preserved password, sign-in method, and training "
                f"history) and enrolled in '{course.shortname}'."
            )

        return RowResult(
            batch_id=batch_id,
            mode="apply",
            source_row_number=row.source_row_number,
            employee_id=row.employee_id,
            learner_name=row.full_name,
            email=row.email,
            course_code=row.course_code,
            overall_outcome="imported",
            verification_level="verified_moodle",
            account_outcome=acct_outcome,
            moodle_username=user.username,
            enrolment_outcome="enrolled",
            email_welcome_trigger=welcome_trigger,
            email_delivery_status=ev_status,
            reason=reason,
            suggested_action="No HR data fix needed. Confirm email receipt separately via test inbox or mail logs.",
        )

    def _build_indeterminate_result(
        self,
        batch_id: str,
        row: HRRow,
        moodle_username: str,
        account_outcome: str,
        enrolment_outcome: str,
        reason: str,
        welcome_trigger: str = "unknown",
        delivery_status: str = "unknown",
    ) -> RowResult:
        return RowResult(
            batch_id=batch_id,
            mode="apply",
            source_row_number=row.source_row_number,
            employee_id=row.employee_id,
            learner_name=row.full_name,
            email=row.email,
            course_code=row.course_code,
            overall_outcome="review_required",
            verification_level="verified_moodle",
            account_outcome=account_outcome,
            moodle_username=moodle_username,
            enrolment_outcome=enrolment_outcome,
            email_welcome_trigger=welcome_trigger,
            email_delivery_status=delivery_status,
            reason=reason,
            suggested_action=(
                "Check Moodle user/course state once connectivity recovers, or re-run this file (the app will "
                "inspect Moodle before retrying any step)."
            ),
        )

    def _record_row(self, res: RowResult) -> None:
        self.state_store.record_row_event(
            batch_id=res.batch_id,
            source_row_number=res.source_row_number,
            employee_id=res.employee_id,
            course_code=res.course_code,
            overall_outcome=res.overall_outcome,
            account_outcome=res.account_outcome,
            enrolment_outcome=res.enrolment_outcome,
            email_delivery_status=res.email_delivery_status,
        )
