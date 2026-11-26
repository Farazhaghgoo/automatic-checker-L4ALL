"""Command-line interface for manual preview/apply runs and scheduled folder runs."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .config import ConfigError, load_config, redact_secrets
from .engine import ImportEngine, build_moodle_backend
from .moodle_client import MoodleError, REQUIRED_WS_FUNCTIONS
from .state_store import ConcurrentFileLockError
from .validator import CsvFormatError


def _print_summary(summary) -> None:
    counts = summary.counts_by_outcome
    counts_str = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    print(f"Batch ID    : {summary.batch_id}")
    print(f"Mode        : {summary.mode}")
    print(f"Source CSV  : {summary.source_file}")
    print(f"Report CSV  : {summary.report_path}")
    print(f"Row outcomes: {counts_str}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hr-moodle-import",
        description="Validate HR learner files, reconcile Moodle accounts, enrol courses, and report row outcomes.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # preview
    p_prev = sub.add_parser("preview", help="Preview account & enrolment actions without changing Moodle or sending mail.")
    p_prev.add_argument("--config", type=Path, required=True, help="Path to TOML configuration file.")
    p_prev.add_argument("--file", type=Path, required=True, help="Path to HR learner CSV file.")
    p_prev.add_argument("--report", type=Path, default=None, help="Optional output path for the Excel CSV report.")
    p_prev.add_argument("--env-file", type=Path, default=None, help="Optional .env file containing token.")
    p_prev.add_argument(
        "--offline",
        action="store_true",
        help="Run local file checks only without contacting Moodle (marks lookups as unverified).",
    )

    # apply
    p_apply = sub.add_parser("apply", help="Create/reconcile accounts and enrol learners on the configured L4ALL test site.")
    p_apply.add_argument("--config", type=Path, required=True, help="Path to TOML configuration file.")
    p_apply.add_argument("--file", type=Path, required=True, help="Path to HR learner CSV file.")
    p_apply.add_argument("--report", type=Path, default=None, help="Optional output path for the Excel CSV report.")
    p_apply.add_argument("--env-file", type=Path, default=None, help="Optional .env file containing token.")
    p_apply.add_argument(
        "--delivery-evidence",
        type=Path,
        default=None,
        help="Optional CSV of verified Postfix/Brevo delivery events (defaults email_delivery_status to 'unknown').",
    )
    p_apply.add_argument(
        "--simulate-interrupt-before-enrol",
        action="append",
        default=[],
        metavar="MOODLE_USERNAME",
        help="(Simulated backend only) Drop connection after creating this username and before enrolling.",
    )

    # run-folder (scheduled job command using the exact same ImportEngine.process_file logic)
    p_folder = sub.add_parser(
        "run-folder",
        help="Process all approved HR CSV files waiting in the configured shared inbox folder.",
    )
    p_folder.add_argument("--config", type=Path, required=True, help="Path to TOML configuration file.")
    p_folder.add_argument("--inbox", type=Path, default=None, help="Override configured inbox directory.")
    p_folder.add_argument("--env-file", type=Path, default=None, help="Optional .env file containing token.")
    p_folder.add_argument("--delivery-evidence", type=Path, default=None, help="Optional delivery evidence CSV.")

    # check-connection
    p_check = sub.add_parser(
        "check-connection",
        help="Verify L4ALL test-site URL lock, Moodle version, and Web Service token permissions.",
    )
    p_check.add_argument("--config", type=Path, required=True, help="Path to TOML configuration file.")
    p_check.add_argument("--env-file", type=Path, default=None, help="Optional .env file containing token.")

    # ui (simple local browser screen for non-technical HR / office staff)
    p_ui = sub.add_parser(
        "ui",
        help="Open a simple local browser upload screen for HR/office staff (no command-line flags needed).",
    )
    p_ui.add_argument("--config", type=Path, default=None, help="Optional default TOML configuration file.")
    p_ui.add_argument("--port", type=int, default=8765, help="Localhost port (default: 8765).")
    p_ui.add_argument("--open-browser", action="store_true", help="Open default browser automatically.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "ui":
        from .web_ui import serve_web_ui

        project_root = (
            args.config.resolve().parent.parent
            if (args.config and args.config.resolve().parent.name.lower() == "config")
            else Path.cwd()
        )
        serve_web_ui(
            project_root=project_root,
            port=args.port,
            default_config=args.config,
            open_browser=args.open_browser,
        )
        return 0

    config = None
    try:
        config = load_config(args.config, env_file=getattr(args, "env_file", None))
        engine = ImportEngine(config)

        if args.command == "preview":
            summary = engine.process_file(
                csv_path=args.file,
                mode="preview",
                report_path=args.report,
                force_offline_preview=args.offline,
            )
            _print_summary(summary)
            return 0

        if args.command == "apply":
            interrupt_set = {u.strip().lower() for u in args.simulate_interrupt_before_enrol if u.strip()}
            summary = engine.process_file(
                csv_path=args.file,
                mode="apply",
                report_path=args.report,
                delivery_evidence_csv=args.delivery_evidence,
                interrupt_before_enrol_usernames=interrupt_set or None,
            )
            _print_summary(summary)
            return 0

        if args.command == "run-folder":
            summaries = engine.process_inbox_folder(
                inbox_dir=args.inbox,
                delivery_evidence_csv=args.delivery_evidence,
            )
            if not summaries:
                print("No unprocessed CSV files found in inbox folder.")
                return 0
            for summary in summaries:
                _print_summary(summary)
                print("-" * 60)
            return 0

        if args.command == "check-connection":
            backend = build_moodle_backend(config, mode="apply")
            assert backend is not None
            info = backend.verify_target_site(config.environment.allowed_test_site_url)
            print(f"Connected site : {info.sitename}")
            print(f"Verified URL   : {info.siteurl}")
            print(f"Moodle release : {info.release} (version {info.version})")
            if info.available_functions:
                missing = sorted(REQUIRED_WS_FUNCTIONS - info.available_functions)
                if missing:
                    print("WARNING: External service token is missing required functions: " + ", ".join(missing))
                    return 2
                print("Web Service    : All 6 required Moodle functions are enabled.")
            return 0

    except ConcurrentFileLockError as exc:
        print(f"SKIPPED (concurrent batch active): {exc}", file=sys.stderr)
        return 3
    except (ConfigError, CsvFormatError, MoodleError) as exc:
        secret_list = (config.get_moodle_token(required=False),) if config is not None else ()
        print(f"ERROR: {redact_secrets(str(exc), secret_list)}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
