"""HR CSV parsing, multi-course expansion, and row/file validation."""

from __future__ import annotations

import csv
import io
from pathlib import Path
import re

from .config import AppConfig
from .models import HRRow, ValidatedAssignment, ValidationIssue


EMAIL_SYNTAX_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
ALLOWED_AUTH_METHODS = frozenset({"manual", "oauth2", "oidc", "ldap", "saml2"})


def _is_valid_course_identifier(code: str) -> bool:
    """Validate Moodle course shortname/idnumber (supports spaces, parentheses, apostrophes, accents)."""
    if not code or len(code) > 150:
        return False
    if "@" in code or "://" in code:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in code):
        return False
    return any(ch.isalnum() for ch in code)

COMMON_DOMAIN_TYPOS: dict[str, str] = {
    "gmial.com": "gmail.com",
    "gamil.com": "gmail.com",
    "gnail.com": "gmail.com",
    "gmail.it": "gmail.com",
    "hotnail.com": "hotmail.com",
    "outlok.com": "outlook.com",
    "libero.i": "libero.it",
    "aruba.i": "aruba.it",
    "pec.i": "pec.it",
    "virgilio.i": "virgilio.it",
    "tiscali.i": "tiscali.it",
}

ROLE_LOCAL_PARTS = frozenset(
    {
        "info",
        "admin",
        "amministrazione",
        "hr",
        "segreteria",
        "support",
        "supporto",
        "helpdesk",
        "noreply",
        "no-reply",
        "ufficio",
        "contabilita",
    }
)


class CsvFormatError(ValueError):
    """Raised when the CSV file itself cannot be decoded or lacks required headers."""


def _read_csv_text(csv_path: Path, encoding: str, allow_cp1252_fallback: bool) -> str:
    raw_bytes = csv_path.read_bytes()
    try:
        return raw_bytes.decode(encoding)
    except UnicodeDecodeError as exc:
        if allow_cp1252_fallback:
            return raw_bytes.decode("cp1252")
        raise CsvFormatError(
            f"Could not decode '{csv_path.name}' as {encoding}. Save the file as 'CSV UTF-8' in Excel."
        ) from exc


def _detect_delimiter(header_line: str, configured: str) -> str:
    if configured != "auto":
        return configured
    # Italian Excel defaults to semicolon ';', international CSV defaults to comma ','
    semicolons = header_line.count(";")
    commas = header_line.count(",")
    return ";" if semicolons > commas else ","


def _normalize_header(name: str) -> str:
    cleaned = name.strip().lower()
    cleaned = re.sub(r"[\s-]+", "_", cleaned)
    return cleaned


def _resolve_header_map(headers: list[str], config: AppConfig) -> dict[str, int]:
    norm_to_idx = {_normalize_header(h): idx for idx, h in enumerate(headers) if h is not None and h.strip()}
    cols = config.csv.columns
    required_specs = {
        "employee_id": cols.employee_id,
        "first_name": cols.first_name,
        "last_name": cols.last_name,
        "email": cols.email,
        "course_code": cols.course_code,
    }
    optional_specs = {
        "auth_method": cols.auth_method,
    }

    mapping: dict[str, int] = {}
    missing_fields: list[str] = []

    for canonical, aliases in required_specs.items():
        found_idx = None
        for alias in aliases:
            norm_alias = _normalize_header(alias)
            if norm_alias in norm_to_idx:
                found_idx = norm_to_idx[norm_alias]
                break
        if found_idx is None:
            missing_fields.append(f"{canonical} (accepted headers: {', '.join(aliases)})")
        else:
            mapping[canonical] = found_idx

    if missing_fields:
        raise CsvFormatError(
            "HR file is missing required column header(s): " + "; ".join(missing_fields)
        )

    for canonical, aliases in optional_specs.items():
        for alias in aliases:
            norm_alias = _normalize_header(alias)
            if norm_alias in norm_to_idx:
                mapping[canonical] = norm_to_idx[norm_alias]
                break

    return mapping


def _split_courses(raw_cell: str, csv_delimiter: str, separators: tuple[str, ...]) -> list[str]:
    cell = raw_cell.strip()
    if not cell:
        return [""]
    active_seps = set(separators)
    if csv_delimiter == ";":
        active_seps.add(",")
    pattern = "[" + re.escape("".join(sorted(active_seps))) + "]"
    parts = [part.strip() for part in re.split(pattern, cell) if part.strip()]
    return parts if parts else [""]


def parse_and_validate_hr_csv(csv_path: Path, config: AppConfig) -> list[ValidatedAssignment]:
    """Read HR CSV, expand multi-course cells, and run row-level + cross-row checks."""
    if not csv_path.is_file():
        raise CsvFormatError(f"HR CSV file does not exist: {csv_path}")

    text = _read_csv_text(csv_path, config.csv.encoding, config.csv.allow_cp1252_fallback)
    lines = text.splitlines()
    if not lines:
        raise CsvFormatError(f"HR CSV file '{csv_path.name}' is empty.")

    delimiter = _detect_delimiter(lines[0], config.csv.delimiter)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)

    try:
        headers = next(reader)
    except StopIteration as exc:
        raise CsvFormatError(f"HR CSV file '{csv_path.name}' has no header row.") from exc

    col_map = _resolve_header_map(headers, config)

    expanded_rows: list[HRRow] = []
    for row_idx, raw_cells in enumerate(reader, start=2):
        if not raw_cells or all(not cell.strip() for cell in raw_cells):
            continue

        def get_cell(field_name: str) -> str:
            idx = col_map.get(field_name)
            if idx is None or idx >= len(raw_cells):
                return ""
            return raw_cells[idx].strip()

        employee_id = get_cell("employee_id")
        first_name = get_cell("first_name")
        last_name = get_cell("last_name")
        email = get_cell("email").lower()
        raw_course = get_cell("course_code")
        auth_raw = get_cell("auth_method").lower()
        auth_method = auth_raw if auth_raw else config.moodle.default_auth_method

        courses = _split_courses(raw_course, delimiter, config.csv.multi_course_separators)
        for course_code in courses:
            expanded_rows.append(
                HRRow(
                    source_row_number=row_idx,
                    employee_id=employee_id,
                    first_name=first_name,
                    last_name=last_name,
                    email=email,
                    course_code=course_code,
                    auth_method=auth_method,
                    raw_course_cell=raw_course,
                )
            )

    # Track cross-row consistency across the file
    emp_to_emails: dict[str, set[str]] = {}
    emp_to_first_row: dict[str, int] = {}
    email_to_emps: dict[str, set[str]] = {}
    email_to_first_row: dict[str, int] = {}
    seen_emp_course: dict[tuple[str, str], int] = {}

    for item in expanded_rows:
        emp_key = item.employee_id.lower()
        if emp_key:
            emp_to_first_row.setdefault(emp_key, item.source_row_number)
            if item.email:
                emp_to_emails.setdefault(emp_key, set()).add(item.email)
        if item.email and emp_key:
            email_to_first_row.setdefault(item.email, item.source_row_number)
            email_to_emps.setdefault(item.email, set()).add(emp_key)

    validated: list[ValidatedAssignment] = []
    for item in expanded_rows:
        issues = _validate_single_assignment(
            item=item,
            config=config,
            emp_to_emails=emp_to_emails,
            emp_to_first_row=emp_to_first_row,
            email_to_emps=email_to_emps,
            email_to_first_row=email_to_first_row,
            seen_emp_course=seen_emp_course,
        )
        validated.append(ValidatedAssignment(row=item, issues=tuple(issues)))

    return validated


def _validate_single_assignment(
    item: HRRow,
    config: AppConfig,
    emp_to_emails: dict[str, set[str]],
    emp_to_first_row: dict[str, int],
    email_to_emps: dict[str, set[str]],
    email_to_first_row: dict[str, int],
    seen_emp_course: dict[tuple[str, str], int],
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    row_no = item.source_row_number

    if not item.employee_id:
        issues.append(
            ValidationIssue(
                code="missing_employee_id",
                reason="Missing required employee ID.",
                suggested_action=f"Enter the HR employee ID (matricola) in row {row_no} and re-save the file.",
            )
        )

    if not item.first_name or not item.last_name:
        issues.append(
            ValidationIssue(
                code="missing_name",
                reason="Missing learner first name or last name.",
                suggested_action=(
                    f"Fill in both first_name and last_name in row {row_no} "
                    "(Moodle requires both for accounts and certificates)."
                ),
            )
        )

    if not item.email:
        issues.append(
            ValidationIssue(
                code="missing_email",
                reason="Missing required email address.",
                suggested_action=(
                    f"Enter a personal work/learner email address for {item.full_name or item.employee_id or 'this learner'} "
                    f"in row {row_no} and re-run."
                ),
            )
        )
    elif not EMAIL_SYNTAX_RE.match(item.email):
        issues.append(
            ValidationIssue(
                code="invalid_email_format",
                reason=f"Email '{item.email}' is not a valid email format.",
                suggested_action=f"Correct the email syntax in row {row_no} (for example name.surname@company.it).",
            )
        )
    else:
        local_part, domain = item.email.rsplit("@", 1)
        if config.validation.check_common_domain_typos and domain in COMMON_DOMAIN_TYPOS:
            suggested_domain = COMMON_DOMAIN_TYPOS[domain]
            issues.append(
                ValidationIssue(
                    code="suspected_domain_typo",
                    reason=f"Email domain '{domain}' looks like a typing error.",
                    suggested_action=(
                        f"Check row {row_no}: replace '@{domain}' with '@{suggested_domain}' if unintended."
                    ),
                )
            )
        if config.validation.reject_role_addresses and local_part in ROLE_LOCAL_PARTS:
            issues.append(
                ValidationIssue(
                    code="role_based_email",
                    reason=f"Shared/generic mailbox '{item.email}' cannot be assigned to an individual learner.",
                    suggested_action=(
                        f"Replace '{item.email}' in row {row_no} with the learner's individual email address."
                    ),
                )
            )
        allowed_domains = config.validation.allowed_recipient_domains
        if allowed_domains and domain not in allowed_domains:
            issues.append(
                ValidationIssue(
                    code="disallowed_email_domain",
                    reason=(
                        f"Email domain '{domain}' is outside the configured test-pilot allowlist "
                        f"({', '.join(allowed_domains)})."
                    ),
                    suggested_action=(
                        f"Use a team-controlled test inbox in row {row_no} during the test-site pilot, "
                        "or update validation.allowed_recipient_domains once IT approves live addresses."
                    ),
                )
            )

    if not item.course_code:
        issues.append(
            ValidationIssue(
                code="missing_course_code",
                reason="Missing required course identifier.",
                suggested_action=f"Enter the Moodle course shortname in row {row_no}.",
            )
        )
    elif not _is_valid_course_identifier(item.course_code):
        issues.append(
            ValidationIssue(
                code="invalid_course_code_format",
                reason=f"Course code '{item.course_code}' has an invalid format.",
                suggested_action=(
                    f"Replace '{item.course_code}' in row {row_no} with the exact Moodle course shortname."
                ),
            )
        )

    if item.auth_method not in ALLOWED_AUTH_METHODS:
        issues.append(
            ValidationIssue(
                code="invalid_auth_method",
                reason=f"Unsupported sign-in method '{item.auth_method}'.",
                suggested_action=(
                    f"Set sign-in method in row {row_no} to 'manual' (or 'oauth2'/'oidc' where SSO is enabled)."
                ),
            )
        )

    emp_key = item.employee_id.lower()
    if emp_key and len(emp_to_emails.get(emp_key, set())) > 1:
        first_row = emp_to_first_row[emp_key]
        issues.append(
            ValidationIssue(
                code="conflicting_learner_emails_in_file",
                reason=(
                    f"Employee ID '{item.employee_id}' appears with multiple different email addresses in this file "
                    f"(first seen on row {first_row})."
                ),
                suggested_action=(
                    f"Ensure employee '{item.employee_id}' uses one consistent email address across all rows."
                ),
            )
        )

    if item.email and len(email_to_emps.get(item.email, set())) > 1:
        first_row = email_to_first_row[item.email]
        issues.append(
            ValidationIssue(
                code="duplicate_email_different_employees",
                reason=(
                    f"Email '{item.email}' is shared by multiple different employee IDs in this file "
                    f"(first seen on row {first_row})."
                ),
                suggested_action=(
                    "Give each learner their own unique email address before importing to Moodle."
                ),
            )
        )

    if emp_key and item.course_code:
        dedup_key = (emp_key, item.course_code.lower())
        if dedup_key in seen_emp_course:
            prev_row = seen_emp_course[dedup_key]
            issues.append(
                ValidationIssue(
                    code="duplicate_assignment_in_file",
                    reason=(
                        f"Duplicate assignment in the same file: employee '{item.employee_id}' is already listed "
                        f"for course '{item.course_code}' on row {prev_row}."
                    ),
                    suggested_action=f"Remove the duplicate entry in row {row_no}.",
                )
            )
        else:
            seen_emp_course[dedup_key] = row_no

    return issues
