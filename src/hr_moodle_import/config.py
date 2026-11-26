"""Configuration loading, secret handling, and test-environment safety checks."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import tomllib
from urllib.parse import urlparse


TEST_HOSTNAME_MARKERS = (
    "test",
    "stage",
    "staging",
    "sandbox",
    "dev",
    "uat",
    "pilot",
    "localhost",
    "127.0.0.1",
    ".example",
    ".local",
    ".invalid",
)


class ConfigError(ValueError):
    """Raised when configuration is invalid or violates test-environment safeguards."""


def normalize_site_url(url: str) -> str:
    """Normalize a Moodle base URL for strict equality checks."""
    cleaned = url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if not parsed.scheme or not parsed.netloc:
        raise ConfigError(f"Invalid Moodle URL '{url}': expected full http(s):// URL.")
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    if path.lower().endswith(".php"):
        raise ConfigError(
            f"Moodle URL '{url}' points to a specific PHP page. Use the Moodle root URL instead "
            "(for example 'https://www.inrebusdl.it/dussmann')."
        )
    return f"{scheme}://{netloc}{path}"


def load_dotenv_file(env_path: Path, override: bool = False) -> None:
    """Load simple KEY=VALUE pairs from a local .env file without external packages."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and (override or key not in os.environ):
            os.environ[key] = value


def redact_secrets(text: str, secrets: list[str] | tuple[str, ...]) -> str:
    """Scrub secret values from any log or exception message."""
    sanitized = text
    for secret in secrets:
        if secret and len(secret) >= 4 and secret in sanitized:
            sanitized = sanitized.replace(secret, "[REDACTED_TOKEN]")
    return sanitized


@dataclass(frozen=True)
class EnvironmentConfig:
    name: str
    allowed_test_site_url: str
    allow_non_test_hostname: bool = False


@dataclass(frozen=True)
class MoodleConfig:
    backend: str  # "moodle_rest" | "simulated" | "offline"
    site_url: str
    token_env_var: str = "L4ALL_MOODLE_WS_TOKEN"
    verify_tls: bool = True
    timeout_seconds: int = 20
    course_lookup_field: str = "shortname"
    student_role_id: int = 5
    default_auth_method: str = "manual"
    simulated_state_file: Path | None = None
    simulated_seed_file: Path | None = None


@dataclass(frozen=True)
class CsvColumnsConfig:
    employee_id: tuple[str, ...] = ("employee_id", "matricola", "codice_dipendente", "id_dipendente")
    first_name: tuple[str, ...] = ("first_name", "firstname", "nome")
    last_name: tuple[str, ...] = ("last_name", "lastname", "cognome")
    email: tuple[str, ...] = ("email", "e-mail", "indirizzo_email", "mail")
    course_code: tuple[str, ...] = ("course_code", "courses", "corso", "codice_corso", "course_shortname")
    auth_method: tuple[str, ...] = ("auth_method", "sign_in_method", "metodo_accesso", "auth")


@dataclass(frozen=True)
class CsvConfig:
    delimiter: str = "auto"
    encoding: str = "utf-8-sig"
    allow_cp1252_fallback: bool = True
    multi_course_separators: tuple[str, ...] = ("|", ";")
    columns: CsvColumnsConfig = field(default_factory=CsvColumnsConfig)


@dataclass(frozen=True)
class IdentityConfig:
    username_prefix: str = "l4all_"
    match_by_idnumber: bool = True
    match_legacy_by_email: bool = True
    require_name_match_on_legacy_email: bool = True
    changed_email_policy: str = "flag_for_review"


@dataclass(frozen=True)
class ValidationConfig:
    allowed_recipient_domains: tuple[str, ...] = ()
    reject_role_addresses: bool = True
    check_common_domain_typos: bool = True


@dataclass(frozen=True)
class PathsConfig:
    state_db: Path
    inbox_dir: Path
    processing_dir: Path
    processed_dir: Path
    failed_dir: Path
    reports_dir: Path


@dataclass(frozen=True)
class AppConfig:
    project_root: Path
    environment: EnvironmentConfig
    moodle: MoodleConfig
    csv: CsvConfig
    identity: IdentityConfig
    validation: ValidationConfig
    paths: PathsConfig

    def get_moodle_token(self, required: bool = True) -> str:
        """Read Moodle Web Service token strictly from environment variables."""
        token = os.environ.get(self.moodle.token_env_var, "").strip()
        if required and not token:
            raise ConfigError(
                f"Missing Moodle Web Service token: set environment variable "
                f"'{self.moodle.token_env_var}' (or define it in a local .env file)."
            )
        if required and token.startswith("REPLACE_WITH_"):
            raise ConfigError(
                f"Environment variable '{self.moodle.token_env_var}' still contains the example placeholder."
            )
        return token

    def validate_test_site_guard(self) -> None:
        """Verify configured URLs match the explicitly permitted L4ALL test site."""
        allowed = normalize_site_url(self.environment.allowed_test_site_url)
        configured = normalize_site_url(self.moodle.site_url)
        if allowed != configured:
            raise ConfigError(
                f"Safety lock blocked execution: moodle.site_url ('{configured}') does not match "
                f"environment.allowed_test_site_url ('{allowed}')."
            )
        parsed = urlparse(configured)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme != "https" and hostname not in ("localhost", "127.0.0.1"):
            raise ConfigError(
                f"Refusing insecure HTTP connection to '{configured}'. Use HTTPS for Moodle Web Services."
            )
        if not self.environment.allow_non_test_hostname:
            if not any(marker in hostname for marker in TEST_HOSTNAME_MARKERS):
                raise ConfigError(
                    f"Safety lock blocked hostname '{hostname}': it does not look like a test environment. "
                    f"Confirm you are targeting the L4ALL test site before setting allow_non_test_hostname = true."
                )


def _resolve_path(base_dir: Path, raw: str | None) -> Path | None:
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_absolute() else (base_dir / p).resolve()


def load_config(config_path: Path, env_file: Path | None = None) -> AppConfig:
    """Load TOML configuration and validate settings."""
    resolved_config = config_path.resolve()
    if not resolved_config.is_file():
        raise ConfigError(f"Configuration file not found: {resolved_config}")

    project_root = (
        resolved_config.parent.parent
        if resolved_config.parent.name.lower() == "config"
        else resolved_config.parent
    )

    if env_file is not None:
        load_dotenv_file(env_file)
    else:
        load_dotenv_file(project_root / ".env")

    raw = tomllib.loads(resolved_config.read_text(encoding="utf-8-sig"))

    env_sec = raw.get("environment", {})
    environment = EnvironmentConfig(
        name=str(env_sec.get("name", "l4all-test")),
        allowed_test_site_url=str(env_sec.get("allowed_test_site_url", "")),
        allow_non_test_hostname=bool(env_sec.get("allow_non_test_hostname", False)),
    )
    if not environment.allowed_test_site_url:
        raise ConfigError("Missing required 'environment.allowed_test_site_url' in config.")

    moodle_sec = raw.get("moodle", {})
    backend = str(moodle_sec.get("backend", "moodle_rest")).strip().lower()
    if backend not in ("moodle_rest", "simulated", "offline"):
        raise ConfigError(f"Unsupported moodle.backend '{backend}'. Expected moodle_rest, simulated, or offline.")

    course_lookup_field = str(moodle_sec.get("course_lookup_field", "shortname")).strip().lower()
    if course_lookup_field not in ("shortname", "idnumber"):
        raise ConfigError("moodle.course_lookup_field must be 'shortname' or 'idnumber'.")

    moodle = MoodleConfig(
        backend=backend,
        site_url=str(moodle_sec.get("site_url", environment.allowed_test_site_url)),
        token_env_var=str(moodle_sec.get("token_env_var", "L4ALL_MOODLE_WS_TOKEN")),
        verify_tls=bool(moodle_sec.get("verify_tls", True)),
        timeout_seconds=int(moodle_sec.get("timeout_seconds", 20)),
        course_lookup_field=course_lookup_field,
        student_role_id=int(moodle_sec.get("student_role_id", 5)),
        default_auth_method=str(moodle_sec.get("default_auth_method", "manual")).strip().lower(),
        simulated_state_file=_resolve_path(project_root, moodle_sec.get("simulated_state_file")),
        simulated_seed_file=_resolve_path(project_root, moodle_sec.get("simulated_seed_file")),
    )

    csv_sec = raw.get("csv", {})
    cols_sec = csv_sec.get("columns", {})
    columns = CsvColumnsConfig(
        employee_id=tuple(cols_sec.get("employee_id", CsvColumnsConfig.employee_id)),
        first_name=tuple(cols_sec.get("first_name", CsvColumnsConfig.first_name)),
        last_name=tuple(cols_sec.get("last_name", CsvColumnsConfig.last_name)),
        email=tuple(cols_sec.get("email", CsvColumnsConfig.email)),
        course_code=tuple(cols_sec.get("course_code", CsvColumnsConfig.course_code)),
        auth_method=tuple(cols_sec.get("auth_method", CsvColumnsConfig.auth_method)),
    )
    csv_cfg = CsvConfig(
        delimiter=str(csv_sec.get("delimiter", "auto")),
        encoding=str(csv_sec.get("encoding", "utf-8-sig")),
        allow_cp1252_fallback=bool(csv_sec.get("allow_cp1252_fallback", True)),
        multi_course_separators=tuple(csv_sec.get("multi_course_separators", ["|", ";"])),
        columns=columns,
    )

    id_sec = raw.get("identity", {})
    changed_policy = str(id_sec.get("changed_email_policy", "flag_for_review")).strip().lower()
    if changed_policy not in ("flag_for_review", "reuse_existing_keep_moodle_email"):
        raise ConfigError(
            "identity.changed_email_policy must be 'flag_for_review' or 'reuse_existing_keep_moodle_email'."
        )
    identity_cfg = IdentityConfig(
        username_prefix=str(id_sec.get("username_prefix", "l4all_")),
        match_by_idnumber=bool(id_sec.get("match_by_idnumber", True)),
        match_legacy_by_email=bool(id_sec.get("match_legacy_by_email", True)),
        require_name_match_on_legacy_email=bool(id_sec.get("require_name_match_on_legacy_email", True)),
        changed_email_policy=changed_policy,
    )

    val_sec = raw.get("validation", {})
    validation_cfg = ValidationConfig(
        allowed_recipient_domains=tuple(
            d.strip().lower().lstrip("@") for d in val_sec.get("allowed_recipient_domains", []) if str(d).strip()
        ),
        reject_role_addresses=bool(val_sec.get("reject_role_addresses", True)),
        check_common_domain_typos=bool(val_sec.get("check_common_domain_typos", True)),
    )

    paths_sec = raw.get("paths", {})
    paths_cfg = PathsConfig(
        state_db=_resolve_path(project_root, paths_sec.get("state_db", "var/state.sqlite3")) or project_root / "var/state.sqlite3",
        inbox_dir=_resolve_path(project_root, paths_sec.get("inbox_dir", "var/inbox")) or project_root / "var/inbox",
        processing_dir=_resolve_path(project_root, paths_sec.get("processing_dir", "var/processing")) or project_root / "var/processing",
        processed_dir=_resolve_path(project_root, paths_sec.get("processed_dir", "var/processed")) or project_root / "var/processed",
        failed_dir=_resolve_path(project_root, paths_sec.get("failed_dir", "var/failed")) or project_root / "var/failed",
        reports_dir=_resolve_path(project_root, paths_sec.get("reports_dir", "var/reports")) or project_root / "var/reports",
    )

    app_cfg = AppConfig(
        project_root=project_root,
        environment=environment,
        moodle=moodle,
        csv=csv_cfg,
        identity=identity_cfg,
        validation=validation_cfg,
        paths=paths_cfg,
    )
    if backend != "offline":
        app_cfg.validate_test_site_guard()
    return app_cfg
