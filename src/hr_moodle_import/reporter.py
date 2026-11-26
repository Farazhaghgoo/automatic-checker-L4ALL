"""Excel-compatible CSV reporting and optional external delivery-evidence lookup."""

from __future__ import annotations

import csv
from pathlib import Path

from .models import RowResult


REPORT_COLUMNS = (
    "batch_id",
    "mode",
    "source_row_number",
    "employee_id",
    "learner_name",
    "email",
    "course_code",
    "overall_outcome",
    "verification_level",
    "account_outcome",
    "moodle_username",
    "enrolment_outcome",
    "email_welcome_trigger",
    "email_delivery_status",
    "reason",
    "suggested_action",
)

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_excel_cell(value: str | int) -> str:
    """Prevent spreadsheet formula execution when HR opens untrusted CSV input in Excel."""
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if text.startswith(FORMULA_PREFIXES):
        return f"'{text}"
    return text


def load_delivery_evidence(evidence_csv_path: Path | None) -> dict[str, str]:
    """Load optional verified mail-delivery events (email -> status) exported from Postfix/Brevo."""
    if evidence_csv_path is None or not evidence_csv_path.is_file():
        return {}
    evidence: dict[str, str] = {}
    with evidence_csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            email = (row.get("email") or "").strip().lower()
            status = (row.get("delivery_status") or row.get("status") or "").strip().lower()
            if email and status:
                evidence[email] = status
    return evidence


def write_hr_report_csv(results: list[RowResult] | tuple[RowResult, ...], report_path: Path) -> Path:
    """Write HR report as UTF-8 with BOM (`utf-8-sig`) so Excel opens Italian accents cleanly."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, delimiter=",")
        writer.writerow(REPORT_COLUMNS)
        for res in results:
            writer.writerow(
                [
                    sanitize_excel_cell(res.batch_id),
                    sanitize_excel_cell(res.mode),
                    res.source_row_number,
                    sanitize_excel_cell(res.employee_id),
                    sanitize_excel_cell(res.learner_name),
                    sanitize_excel_cell(res.email),
                    sanitize_excel_cell(res.course_code),
                    sanitize_excel_cell(res.overall_outcome),
                    sanitize_excel_cell(res.verification_level),
                    sanitize_excel_cell(res.account_outcome),
                    sanitize_excel_cell(res.moodle_username),
                    sanitize_excel_cell(res.enrolment_outcome),
                    sanitize_excel_cell(res.email_welcome_trigger),
                    sanitize_excel_cell(res.email_delivery_status),
                    sanitize_excel_cell(res.reason),
                    sanitize_excel_cell(res.suggested_action),
                ]
            )
    return report_path
