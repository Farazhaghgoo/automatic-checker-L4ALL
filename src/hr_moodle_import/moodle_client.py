"""Moodle Web Services REST client and stateful local simulator."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import socket
import ssl
from typing import Any, Protocol
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from .config import ConfigError, normalize_site_url, redact_secrets
from .models import MoodleCourse, MoodleUser, SiteInfo


REQUIRED_WS_FUNCTIONS = frozenset(
    {
        "core_webservice_get_site_info",
        "core_user_get_users_by_field",
        "core_user_create_users",
        "core_course_get_courses_by_field",
        "core_enrol_get_users_courses",
        "enrol_manual_enrol_users",
    }
)


class MoodleError(RuntimeError):
    """Definitive error reported by Moodle before committing a change."""


class IndeterminateMoodleError(RuntimeError):
    """Transport/5xx failure where Moodle might or might not have accepted a write."""


class TargetSiteMismatchError(ConfigError):
    """Raised if the connected Moodle site URL differs from allowed_test_site_url."""


class MoodleBackend(Protocol):
    """Supported read/write operations against Moodle."""

    def verify_target_site(self, expected_site_url: str) -> SiteInfo: ...

    def get_users_by_field(self, field: str, value: str) -> list[MoodleUser]: ...

    def get_course_by_field(self, field: str, value: str) -> MoodleCourse | None: ...

    def create_user(
        self,
        username: str,
        firstname: str,
        lastname: str,
        email: str,
        idnumber: str,
        auth: str = "manual",
        create_password: bool = True,
    ) -> MoodleUser: ...

    def get_user_courses(self, user_id: int) -> list[MoodleCourse]: ...

    def enrol_user(self, user_id: int, course_id: int, role_id: int = 5) -> None: ...


def encode_moodle_form_params(data: dict[str, Any]) -> list[tuple[str, str]]:
    """Flatten nested dicts/lists into Moodle's PHP-style bracket notation."""
    pairs: list[tuple[str, str]] = []

    def _walk(prefix: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, dict):
            for k, v in value.items():
                next_prefix = f"{prefix}[{k}]" if prefix else str(k)
                _walk(next_prefix, v)
        elif isinstance(value, (list, tuple)):
            for idx, item in enumerate(value):
                _walk(f"{prefix}[{idx}]", item)
        elif isinstance(value, bool):
            pairs.append((prefix, "1" if value else "0"))
        else:
            pairs.append((prefix, str(value)))

    _walk("", data)
    return pairs


class MoodleRestClient:
    """Official Moodle REST Web Services client (`/webservice/rest/server.php`)."""

    def __init__(
        self,
        site_url: str,
        token: str,
        timeout_seconds: int = 20,
        verify_tls: bool = True,
    ) -> None:
        self._site_url = normalize_site_url(site_url)
        self._endpoint = f"{self._site_url}/webservice/rest/server.php"
        self._token = token
        self._timeout = timeout_seconds
        self._ssl_context = ssl.create_default_context()
        if not verify_tls:
            self._ssl_context.check_hostname = False
            self._ssl_context.verify_mode = ssl.CERT_NONE

    def __repr__(self) -> str:
        return f"MoodleRestClient(site_url={self._site_url!r}, token='[REDACTED]')"

    def _call(self, wsfunction: str, params: dict[str, Any] | None = None, is_write: bool = False) -> Any:
        payload: dict[str, Any] = {
            "wstoken": self._token,
            "wsfunction": wsfunction,
            "moodlewsrestformat": "json",
        }
        if params:
            payload.update(params)

        encoded_body = urllib_parse.urlencode(encode_moodle_form_params(payload)).encode("utf-8")
        req = urllib_request.Request(
            self._endpoint,
            data=encoded_body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": "L4ALL-HR-Moodle-Import/0.1",
            },
            method="POST",
        )

        try:
            with urllib_request.urlopen(req, timeout=self._timeout, context=self._ssl_context) as resp:
                raw_text = resp.read().decode("utf-8")
        except urllib_error.HTTPError as exc:
            safe_msg = redact_secrets(f"HTTP {exc.code} calling {wsfunction}", (self._token,))
            if is_write and exc.code >= 500:
                raise IndeterminateMoodleError(
                    f"{safe_msg}: Moodle returned a server error during a write; state check required."
                ) from exc
            raise MoodleError(safe_msg) from exc
        except (urllib_error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError) as exc:
            safe_msg = redact_secrets(f"Network error calling {wsfunction}: {exc}", (self._token,))
            if is_write:
                raise IndeterminateMoodleError(
                    f"{safe_msg}. Outcome uncertain; check Moodle state before retrying."
                ) from exc
            raise MoodleError(safe_msg) from exc

        try:
            parsed = json.loads(raw_text) if raw_text.strip() else None
        except json.JSONDecodeError as exc:
            safe_snippet = redact_secrets(raw_text[:200], (self._token,))
            if is_write:
                raise IndeterminateMoodleError(
                    f"Non-JSON response from Moodle during {wsfunction}: {safe_snippet}"
                ) from exc
            raise MoodleError(f"Non-JSON response from Moodle during {wsfunction}: {safe_snippet}") from exc

        if isinstance(parsed, dict) and ("exception" in parsed or "errorcode" in parsed):
            err_code = parsed.get("errorcode", "unknown_error")
            err_msg = redact_secrets(str(parsed.get("message", "")), (self._token,))
            raise MoodleError(f"Moodle error in {wsfunction} [{err_code}]: {err_msg}")

        return parsed

    def verify_target_site(self, expected_site_url: str) -> SiteInfo:
        expected = normalize_site_url(expected_site_url)
        data = self._call("core_webservice_get_site_info")
        if not isinstance(data, dict):
            raise MoodleError("Unexpected response from core_webservice_get_site_info.")
        reported_url = normalize_site_url(str(data.get("siteurl", "")))
        if reported_url != expected:
            raise TargetSiteMismatchError(
                f"Connected Moodle reported siteurl '{reported_url}', which does not match "
                f"allowed_test_site_url '{expected}'. Aborting to protect non-test sites."
            )
        funcs = frozenset(
            str(fn.get("name", ""))
            for fn in data.get("functions", [])
            if isinstance(fn, dict) and fn.get("name")
        )
        return SiteInfo(
            sitename=str(data.get("sitename", "")),
            siteurl=reported_url,
            release=str(data.get("release", "")),
            version=str(data.get("version", "")),
            available_functions=funcs,
        )

    def get_users_by_field(self, field: str, value: str) -> list[MoodleUser]:
        if not value:
            return []
        data = self._call("core_user_get_users_by_field", {"field": field, "values": [value]})
        if not isinstance(data, list):
            return []
        users: list[MoodleUser] = []
        for item in data:
            if not isinstance(item, dict) or "id" not in item:
                continue
            users.append(
                MoodleUser(
                    id=int(item["id"]),
                    username=str(item.get("username", "")),
                    email=str(item.get("email", "")),
                    firstname=str(item.get("firstname", "")),
                    lastname=str(item.get("lastname", "")),
                    idnumber=str(item.get("idnumber", "")),
                    auth=str(item.get("auth", "manual")),
                    suspended=bool(item.get("suspended", False)),
                )
            )
        return users

    def get_course_by_field(self, field: str, value: str) -> MoodleCourse | None:
        if not value:
            return None
        data = self._call("core_course_get_courses_by_field", {"field": field, "value": value})
        if not isinstance(data, dict):
            return None
        courses_raw = data.get("courses", [])
        if not isinstance(courses_raw, list):
            return None

        matches: list[MoodleCourse] = []
        for item in courses_raw:
            if not isinstance(item, dict) or "id" not in item:
                continue
            # Ignore Moodle site front-page course (id == 1 or format == 'site')
            if int(item["id"]) == 1 or str(item.get("format", "")) == "site":
                continue
            candidate_val = str(item.get(field, "")).strip()
            if candidate_val.lower() == value.strip().lower():
                matches.append(
                    MoodleCourse(
                        id=int(item["id"]),
                        shortname=str(item.get("shortname", "")),
                        fullname=str(item.get("fullname", "")),
                        idnumber=str(item.get("idnumber", "")),
                        visible=bool(item.get("visible", 1)),
                    )
                )

        if len(matches) > 1:
            raise MoodleError(f"Multiple Moodle courses matched {field}='{value}'.")
        return matches[0] if matches else None

    def create_user(
        self,
        username: str,
        firstname: str,
        lastname: str,
        email: str,
        idnumber: str,
        auth: str = "manual",
        create_password: bool = True,
    ) -> MoodleUser:
        user_obj: dict[str, Any] = {
            "username": username,
            "firstname": firstname,
            "lastname": lastname,
            "email": email,
            "idnumber": idnumber,
            "auth": auth,
        }
        if auth == "manual" and create_password:
            user_obj["createpassword"] = 1

        data = self._call("core_user_create_users", {"users": [user_obj]}, is_write=True)
        if not isinstance(data, list) or not data or "id" not in data[0]:
            raise IndeterminateMoodleError(
                "core_user_create_users returned an unexpected response; state verification required."
            )
        created = data[0]
        return MoodleUser(
            id=int(created["id"]),
            username=str(created.get("username", username)),
            email=email,
            firstname=firstname,
            lastname=lastname,
            idnumber=idnumber,
            auth=auth,
            suspended=False,
        )

    def get_user_courses(self, user_id: int) -> list[MoodleCourse]:
        data = self._call("core_enrol_get_users_courses", {"userid": user_id})
        if not isinstance(data, list):
            return []
        courses: list[MoodleCourse] = []
        for item in data:
            if not isinstance(item, dict) or "id" not in item:
                continue
            courses.append(
                MoodleCourse(
                    id=int(item["id"]),
                    shortname=str(item.get("shortname", "")),
                    fullname=str(item.get("fullname", "")),
                    idnumber=str(item.get("idnumber", "")),
                    visible=bool(item.get("visible", 1)),
                )
            )
        return courses

    def enrol_user(self, user_id: int, course_id: int, role_id: int = 5) -> None:
        enrolment = {"roleid": role_id, "userid": user_id, "courseid": course_id}
        self._call("enrol_manual_enrol_users", {"enrolments": [enrolment]}, is_write=True)


class SimulatedMoodleBackend:
    """Stateful JSON-backed Moodle simulator for local verification, replay, and fault injection."""

    def __init__(
        self,
        state_file: Path,
        seed_file: Path | None = None,
        site_url: str = "https://test-lms.l4all.example",
        interrupt_before_enrol_usernames: set[str] | None = None,
    ) -> None:
        self.state_file = state_file
        self.seed_file = seed_file
        self.site_url = normalize_site_url(site_url)
        self._interrupt_usernames = {u.lower() for u in (interrupt_before_enrol_usernames or set())}
        self._disconnected_usernames: set[str] = set()
        self._ensure_state_initialized()

    def _ensure_state_initialized(self) -> None:
        if self.state_file.is_file():
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if self.seed_file and self.seed_file.is_file():
            shutil.copyfile(self.seed_file, self.state_file)
            return
        default_state = {
            "site": {
                "sitename": "L4ALL Training Portal (Simulated Test Environment)",
                "siteurl": self.site_url,
                "release": "4.5.2+ (Simulated)",
                "version": "2024100702",
            },
            "next_user_id": 100,
            "users": [],
            "courses": [],
            "enrolments": [],
            "welcome_queue_events": [],
        }
        self.state_file.write_text(json.dumps(default_state, indent=2), encoding="utf-8")

    def _load(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def _save(self, state: dict[str, Any]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")

    def verify_target_site(self, expected_site_url: str) -> SiteInfo:
        expected = normalize_site_url(expected_site_url)
        state = self._load()
        site = state.get("site", {})
        reported = normalize_site_url(str(site.get("siteurl", self.site_url)))
        if reported != expected:
            raise TargetSiteMismatchError(
                f"Simulated Moodle siteurl '{reported}' does not match allowed_test_site_url '{expected}'."
            )
        return SiteInfo(
            sitename=str(site.get("sitename", "Simulated L4ALL Test")),
            siteurl=reported,
            release=str(site.get("release", "4.5 (Simulated)")),
            version=str(site.get("version", "2024100700")),
            available_functions=REQUIRED_WS_FUNCTIONS,
        )

    def get_users_by_field(self, field: str, value: str) -> list[MoodleUser]:
        if not value:
            return []
        state = self._load()
        needle = value.strip().lower()
        found: list[MoodleUser] = []
        for u in state.get("users", []):
            candidate = str(u.get(field, "")).strip().lower()
            if candidate == needle:
                found.append(
                    MoodleUser(
                        id=int(u["id"]),
                        username=str(u["username"]),
                        email=str(u["email"]),
                        firstname=str(u["firstname"]),
                        lastname=str(u["lastname"]),
                        idnumber=str(u.get("idnumber", "")),
                        auth=str(u.get("auth", "manual")),
                        suspended=bool(u.get("suspended", False)),
                    )
                )
        return found

    def get_course_by_field(self, field: str, value: str) -> MoodleCourse | None:
        if not value:
            return None
        state = self._load()
        needle = value.strip().lower()
        matches: list[MoodleCourse] = []
        for c in state.get("courses", []):
            if str(c.get(field, "")).strip().lower() == needle:
                matches.append(
                    MoodleCourse(
                        id=int(c["id"]),
                        shortname=str(c["shortname"]),
                        fullname=str(c["fullname"]),
                        idnumber=str(c.get("idnumber", "")),
                        visible=bool(c.get("visible", True)),
                    )
                )
        if len(matches) > 1:
            raise MoodleError(f"Multiple courses in simulated Moodle match {field}='{value}'.")
        return matches[0] if matches else None

    def create_user(
        self,
        username: str,
        firstname: str,
        lastname: str,
        email: str,
        idnumber: str,
        auth: str = "manual",
        create_password: bool = True,
    ) -> MoodleUser:
        state = self._load()
        for existing in state.get("users", []):
            if existing["username"].lower() == username.lower():
                raise MoodleError(f"Username '{username}' already exists in Moodle.")
            if existing["email"].lower() == email.lower():
                raise MoodleError(f"Email '{email}' already exists in Moodle.")

        user_id = int(state.get("next_user_id", 100))
        state["next_user_id"] = user_id + 1
        now_iso = datetime.now(timezone.utc).isoformat()
        record = {
            "id": user_id,
            "username": username,
            "firstname": firstname,
            "lastname": lastname,
            "email": email,
            "idnumber": idnumber,
            "auth": auth,
            "suspended": False,
            "password_hash": "tobegenerated_by_cron" if (auth == "manual" and create_password) else "external_auth",
            "training_history": [],
            "created_at": now_iso,
        }
        state.setdefault("users", []).append(record)
        if auth == "manual" and create_password:
            state.setdefault("welcome_queue_events", []).append(
                {
                    "user_id": user_id,
                    "username": username,
                    "email": email,
                    "event": "new_account_welcome_queued",
                    "queued_at": now_iso,
                }
            )
        self._save(state)
        return MoodleUser(
            id=user_id,
            username=username,
            email=email,
            firstname=firstname,
            lastname=lastname,
            idnumber=idnumber,
            auth=auth,
            suspended=False,
        )

    def get_user_courses(self, user_id: int) -> list[MoodleCourse]:
        state = self._load()
        user_rec = next((u for u in state.get("users", []) if int(u["id"]) == int(user_id)), None)
        if user_rec and str(user_rec["username"]).lower() in self._disconnected_usernames:
            raise MoodleError(
                f"Simulated connection remains unavailable while checking courses for '{user_rec['username']}'."
            )
        enrolled_ids = {
            int(e["course_id"]) for e in state.get("enrolments", []) if int(e["user_id"]) == int(user_id)
        }
        courses: list[MoodleCourse] = []
        for c in state.get("courses", []):
            if int(c["id"]) in enrolled_ids:
                courses.append(
                    MoodleCourse(
                        id=int(c["id"]),
                        shortname=str(c["shortname"]),
                        fullname=str(c["fullname"]),
                        idnumber=str(c.get("idnumber", "")),
                        visible=bool(c.get("visible", True)),
                    )
                )
        return courses

    def enrol_user(self, user_id: int, course_id: int, role_id: int = 5) -> None:
        state = self._load()
        user_rec = next((u for u in state.get("users", []) if int(u["id"]) == int(user_id)), None)
        if user_rec is None:
            raise MoodleError(f"User id={user_id} does not exist.")

        # Fault-injection hook: simulate an interruption AFTER account creation BEFORE enrolment
        uname_lower = str(user_rec["username"]).lower()
        idnum_lower = str(user_rec.get("idnumber", "")).lower()
        matched_targets = {t for t in (uname_lower, idnum_lower) if t and t in self._interrupt_usernames}
        if matched_targets or uname_lower in self._disconnected_usernames:
            for t in matched_targets:
                self._interrupt_usernames.discard(t)
            self._disconnected_usernames.add(uname_lower)
            raise IndeterminateMoodleError(
                f"Simulated connection drop before enrolling '{user_rec['username']}' into course_id={course_id}."
            )

        already = any(
            int(e["user_id"]) == int(user_id) and int(e["course_id"]) == int(course_id)
            for e in state.get("enrolments", [])
        )
        if not already:
            state.setdefault("enrolments", []).append(
                {
                    "user_id": int(user_id),
                    "course_id": int(course_id),
                    "role_id": int(role_id),
                    "enrolled_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            self._save(state)
