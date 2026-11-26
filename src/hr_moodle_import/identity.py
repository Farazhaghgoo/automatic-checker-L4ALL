"""Learner identity reconciliation between HR records and existing Moodle accounts."""

from __future__ import annotations

import re
import unicodedata

from .config import AppConfig
from .models import HRRow, IdentityResolution, MoodleUser
from .moodle_client import MoodleBackend


def build_planned_username(row: HRRow, config: AppConfig) -> str:
    """Build a deterministic, Moodle-compliant lowercase username from employee_id."""
    raw = f"{config.identity.username_prefix}{row.employee_id}".strip().lower()
    normalized = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    # Standard Moodle usernames allow lowercase [a-z0-9._@-]
    sanitized = re.sub(r"[^a-z0-9._-]+", "_", normalized).strip("._-")
    return sanitized or "l4all_learner"


def _normalize_person_name(first_name: str, last_name: str) -> tuple[str, str]:
    def norm(part: str) -> str:
        ascii_part = unicodedata.normalize("NFKD", part).encode("ascii", "ignore").decode("ascii")
        return re.sub(r"\s+", " ", ascii_part.strip().lower())

    return norm(first_name), norm(last_name)


def _dedupe_users(users: list[MoodleUser]) -> list[MoodleUser]:
    seen: dict[int, MoodleUser] = {}
    for user in users:
        seen[user.id] = user
    return list(seen.values())


def resolve_learner_identity(
    row: HRRow,
    backend: MoodleBackend,
    config: AppConfig,
) -> IdentityResolution:
    """Reconcile an HR learner against Moodle without ever silently creating duplicates."""
    planned_username = build_planned_username(row, config)

    by_idnumber: list[MoodleUser] = []
    if config.identity.match_by_idnumber and row.employee_id:
        by_idnumber = _dedupe_users(backend.get_users_by_field("idnumber", row.employee_id))

    by_email = _dedupe_users(backend.get_users_by_field("email", row.email))
    by_username = _dedupe_users(backend.get_users_by_field("username", planned_username))

    # 1. Multiple Moodle accounts share the same employee idnumber
    if len(by_idnumber) > 1:
        names = ", ".join(f"'{u.username}' (id={u.id})" for u in by_idnumber)
        return IdentityResolution(
            status="ambiguous_match",
            matched_user=None,
            planned_username=planned_username,
            reason=f"Ambiguous match: multiple Moodle accounts share employee ID '{row.employee_id}': {names}.",
            suggested_action=(
                "Ask a Moodle administrator to merge or clean up the duplicate idnumber records before importing."
            ),
        )

    # 2. Multiple Moodle accounts share the same email address
    if len(by_email) > 1:
        names = ", ".join(f"'{u.username}' (id={u.id})" for u in by_email)
        return IdentityResolution(
            status="ambiguous_match",
            matched_user=None,
            planned_username=planned_username,
            reason=f"Ambiguous match: multiple Moodle accounts share email '{row.email}': {names}.",
            suggested_action=(
                "Ask a Moodle administrator to identify which Moodle account is active for this learner."
            ),
        )

    # 3. Employee ID matches Account A while email matches a DIFFERENT Account B
    if len(by_idnumber) == 1 and len(by_email) == 1 and by_idnumber[0].id != by_email[0].id:
        user_a = by_idnumber[0]
        user_b = by_email[0]
        return IdentityResolution(
            status="ambiguous_match",
            matched_user=None,
            planned_username=planned_username,
            reason=(
                f"Ambiguous match: employee ID '{row.employee_id}' belongs to Moodle user '{user_a.username}' "
                f"({user_a.email}), while email '{row.email}' belongs to a different Moodle user '{user_b.username}'."
            ),
            suggested_action=(
                "Do not create another account. Confirm with HR and Moodle admin whether these two accounts "
                "belong to the same person or whether the email/employee ID in HR needs correction."
            ),
        )

    # 4. Single match by employee ID (idnumber)
    if len(by_idnumber) == 1:
        matched = by_idnumber[0]
        if matched.suspended:
            return IdentityResolution(
                status="suspended_account_review",
                matched_user=matched,
                planned_username=matched.username,
                reason=f"Matched existing Moodle account '{matched.username}', but the account is currently suspended.",
                suggested_action=(
                    "Confirm with HR/admin whether this returning employee's Moodle account should be reactivated first."
                ),
            )

        if matched.email.strip().lower() != row.email.strip().lower():
            if config.identity.changed_email_policy == "flag_for_review":
                return IdentityResolution(
                    status="email_changed_review",
                    matched_user=matched,
                    planned_username=matched.username,
                    reason=(
                        f"Employee ID '{row.employee_id}' matched existing Moodle account '{matched.username}', "
                        f"but Moodle has email '{matched.email}' while HR provided '{row.email}'."
                    ),
                    suggested_action=(
                        f"Confirm whether '{matched.username}' changed email to '{row.email}' and update it in Moodle "
                        "(or fix the HR CSV) before enrolling, so no duplicate account is created."
                    ),
                )
            return IdentityResolution(
                status="matched_existing",
                matched_user=matched,
                planned_username=matched.username,
                reason=(
                    f"Matched existing Moodle account '{matched.username}' by employee ID '{row.employee_id}' "
                    f"(kept existing Moodle email '{matched.email}'; HR file had '{row.email}')."
                ),
            )

        return IdentityResolution(
            status="matched_existing",
            matched_user=matched,
            planned_username=matched.username,
            reason=f"Matched existing Moodle account '{matched.username}' by employee ID '{row.employee_id}'.",
        )

    # 5. No idnumber match, single email match (e.g. staff who used Moodle before this app)
    if len(by_email) == 1:
        matched = by_email[0]
        existing_idnum = matched.idnumber.strip()
        if existing_idnum and existing_idnum.lower() != row.employee_id.strip().lower():
            return IdentityResolution(
                status="ambiguous_match",
                matched_user=None,
                planned_username=planned_username,
                reason=(
                    f"Ambiguous match: email '{row.email}' belongs to Moodle account '{matched.username}' "
                    f"with a different employee ID ('{existing_idnum}' vs HR '{row.employee_id}')."
                ),
                suggested_action=(
                    "Check with HR whether the employee ID in the file is wrong or two staff members share an email."
                ),
            )

        if not config.identity.match_legacy_by_email:
            return IdentityResolution(
                status="ambiguous_match",
                matched_user=None,
                planned_username=planned_username,
                reason=(
                    f"Email '{row.email}' already exists on legacy Moodle account '{matched.username}' "
                    "without an employee ID."
                ),
                suggested_action=(
                    f"Add employee ID '{row.employee_id}' to Moodle user '{matched.username}' or enable "
                    "identity.match_legacy_by_email."
                ),
            )

        if matched.suspended:
            return IdentityResolution(
                status="suspended_account_review",
                matched_user=matched,
                planned_username=matched.username,
                reason=f"Legacy Moodle account '{matched.username}' matched by email is suspended.",
                suggested_action="Confirm with HR/admin whether this suspended Moodle account should be reactivated.",
            )

        if config.identity.require_name_match_on_legacy_email:
            hr_name = _normalize_person_name(row.first_name, row.last_name)
            moodle_name = _normalize_person_name(matched.firstname, matched.lastname)
            if hr_name != moodle_name:
                return IdentityResolution(
                    status="ambiguous_match",
                    matched_user=None,
                    planned_username=planned_username,
                    reason=(
                        f"Ambiguous match: email '{row.email}' is already used by legacy Moodle account "
                        f"'{matched.username}' ('{matched.firstname} {matched.lastname}'), which does not match "
                        f"HR name '{row.full_name}'."
                    ),
                    suggested_action=(
                        "Verify in Moodle whether this is the same person (e.g. name change) and set their idnumber "
                        f"to '{row.employee_id}' once confirmed."
                    ),
                )

        return IdentityResolution(
            status="matched_existing",
            matched_user=matched,
            planned_username=matched.username,
            reason=(
                f"Matched pre-existing Moodle account '{matched.username}' by email '{row.email}' "
                "(legacy account without employee ID)."
            ),
        )

    # 6. Neither idnumber nor email matched, but planned username is already taken by someone else
    if by_username:
        taken = by_username[0]
        return IdentityResolution(
            status="ambiguous_match",
            matched_user=None,
            planned_username=planned_username,
            reason=(
                f"Planned Moodle username '{planned_username}' already belongs to existing user "
                f"'{taken.firstname} {taken.lastname}' ({taken.email})."
            ),
            suggested_action=(
                "Check in Moodle why this username already exists before creating a new account."
            ),
        )

    # 7. Brand-new learner
    return IdentityResolution(
        status="new_user",
        matched_user=None,
        planned_username=planned_username,
        reason=f"No existing Moodle account found; ready to create '{planned_username}'.",
    )
