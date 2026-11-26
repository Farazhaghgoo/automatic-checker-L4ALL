"""End-to-end tests proving preview, apply, identity rules, replay safety, concurrency, and crash recovery."""

from __future__ import annotations

import csv
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from hr_moodle_import.cli import main as cli_main
from hr_moodle_import.config import load_config
from hr_moodle_import.engine import ImportEngine
from hr_moodle_import.moodle_client import IndeterminateMoodleError, MoodleError, SimulatedMoodleBackend
from hr_moodle_import.state_store import ConcurrentFileLockError


REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = REPO_ROOT / "samples" / "simulated_moodle_seed.json"
FICTIONAL_CSV_PATH = REPO_ROOT / "samples" / "hr_learners_fictional.csv"


def _write_temp_demo_config(
    work_dir: Path,
    changed_email_policy: str = "flag_for_review",
) -> Path:
    cfg_dir = work_dir / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    seed_copy = work_dir / "seed.json"
    shutil.copyfile(SEED_PATH, seed_copy)

    cfg_path = cfg_dir / "test_sim.toml"
    cfg_path.write_text(
        f"""
[environment]
name = "l4all-unit-test"
allowed_test_site_url = "https://test-lms.l4all.example"

[moodle]
backend = "simulated"
site_url = "https://test-lms.l4all.example"
simulated_state_file = "var/sim_moodle.json"
simulated_seed_file = "seed.json"
course_lookup_field = "shortname"
student_role_id = 5
default_auth_method = "manual"

[identity]
username_prefix = "l4all_"
match_by_idnumber = true
match_legacy_by_email = true
require_name_match_on_legacy_email = true
changed_email_policy = "{changed_email_policy}"

[validation]
allowed_recipient_domains = ["pilot-test.l4all.example"]
reject_role_addresses = true
check_common_domain_typos = true

[paths]
state_db = "var/state.sqlite3"
inbox_dir = "var/inbox"
processing_dir = "var/processing"
processed_dir = "var/processed"
failed_dir = "var/failed"
reports_dir = "var/reports"
""",
        encoding="utf-8",
    )
    return cfg_path


class EndToEndProofTests(unittest.TestCase):
    def test_preview_offline_and_live_make_zero_changes_and_send_zero_mail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cfg_path = _write_temp_demo_config(work)
            cfg = load_config(cfg_path)
            engine = ImportEngine(cfg)

            # 1. Offline preview labels lookups as unverified
            off_summary = engine.process_file(FICTIONAL_CSV_PATH, mode="preview", force_offline_preview=True)
            self.assertEqual(off_summary.mode, "preview_offline")
            by_emp_off = {(r.employee_id, r.course_code): r for r in off_summary.results}
            self.assertEqual(by_emp_off[("EMP-2001", "L4ALL-SAFE-01")].verification_level, "unverified_offline")
            self.assertEqual(by_emp_off[("EMP-2002", "L4ALL-SAFE-01")].overall_outcome, "rejected_fix_row")

            # 2. Live/simulated preview verifies existing accounts & unknown courses without mutating state
            live_summary = engine.process_file(FICTIONAL_CSV_PATH, mode="preview")
            self.assertEqual(live_summary.mode, "preview_live")
            by_emp_live = {(r.employee_id, r.course_code): r for r in live_summary.results}
            self.assertEqual(by_emp_live[("EMP-2001", "L4ALL-SAFE-01")].account_outcome, "would_create_account")
            self.assertEqual(
                by_emp_live[("EMP-2001", "L4ALL-GDPR-01")].account_outcome,
                "would_reuse_new_batch_account",
            )
            self.assertEqual(by_emp_live[("EMP-1042", "L4ALL-SAFE-01")].account_outcome, "would_use_existing_account")
            self.assertEqual(by_emp_live[("EMP-2003", "L4ALL-SAFE-01")].account_outcome, "flagged_ambiguous_match")
            self.assertEqual(by_emp_live[("EMP-2004", "L4ALL-UNKNOWN-99")].enrolment_outcome, "flagged_unknown_course")

            # Confirm simulated Moodle has zero new users and zero welcome events
            sim_state = json.loads((work / "var/sim_moodle.json").read_text(encoding="utf-8"))
            self.assertEqual(len(sim_state["users"]), 4)
            self.assertEqual(len(sim_state["welcome_queue_events"]), 0)

    def test_full_fictional_batch_run_twice_and_interruption_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cfg_path = _write_temp_demo_config(work)
            cfg = load_config(cfg_path)
            engine = ImportEngine(cfg)

            # RUN 1: Apply fictional HR batch WITH simulated interruption between account creation & enrolment
            # for EMP-2005 (username 'l4all_emp-2005')
            run1 = engine.process_file(
                FICTIONAL_CSV_PATH,
                mode="apply",
                interrupt_before_enrol_usernames={"l4all_emp-2005"},
            )
            r1_map = {(r.employee_id, r.course_code): r for r in run1.results}

            # Chiara (new learner, 2 courses): 1 account created, both courses enrolled, delivery unknown
            self.assertEqual(r1_map[("EMP-2001", "L4ALL-SAFE-01")].account_outcome, "account_created")
            self.assertEqual(r1_map[("EMP-2001", "L4ALL-SAFE-01")].enrolment_outcome, "enrolled")
            self.assertEqual(r1_map[("EMP-2001", "L4ALL-SAFE-01")].email_delivery_status, "unknown")
            self.assertEqual(r1_map[("EMP-2001", "L4ALL-GDPR-01")].account_outcome, "existing_account_same_batch")
            self.assertEqual(r1_map[("EMP-2001", "L4ALL-GDPR-01")].enrolment_outcome, "enrolled")

            # Sara (returning learner): existing account reused, enrolled in 2nd course
            self.assertEqual(r1_map[("EMP-1042", "L4ALL-SAFE-01")].account_outcome, "existing_account_reused")
            self.assertEqual(r1_map[("EMP-1042", "L4ALL-SAFE-01")].moodle_username, "sara.rossi")
            self.assertEqual(r1_map[("EMP-1042", "L4ALL-SAFE-01")].enrolment_outcome, "enrolled")

            # Luca (missing email on row 4): rejected with row number, reason, and suggested correction
            luca_r1 = r1_map[("EMP-2002", "L4ALL-SAFE-01")]
            self.assertEqual(luca_r1.source_row_number, 4)
            self.assertEqual(luca_r1.overall_outcome, "rejected_fix_row")
            self.assertIn("Missing required email", luca_r1.reason)
            self.assertIn("row 4", luca_r1.suggested_action)

            # Marco (ambiguous match): flagged for review, no duplicate account created
            self.assertEqual(r1_map[("EMP-2003", "L4ALL-SAFE-01")].account_outcome, "flagged_ambiguous_match")
            self.assertEqual(r1_map[("EMP-2003", "L4ALL-SAFE-01")].enrolment_outcome, "not_enrolled_account_flagged")

            # Elena (unknown course): flagged for review, orphan account held back
            self.assertEqual(r1_map[("EMP-2004", "L4ALL-UNKNOWN-99")].account_outcome, "held_until_course_verified")
            self.assertEqual(r1_map[("EMP-2004", "L4ALL-UNKNOWN-99")].enrolment_outcome, "flagged_unknown_course")

            # Matteo (interrupted between account creation and enrolment): account created, enrolment uncertain/review
            matteo_r1 = r1_map[("EMP-2005", "L4ALL-SAFE-01")]
            self.assertEqual(matteo_r1.account_outcome, "account_created")
            self.assertEqual(matteo_r1.enrolment_outcome, "unknown_review_required")
            self.assertEqual(matteo_r1.overall_outcome, "review_required")

            # Check Moodle state after Run 1: Chiara + Matteo created (2 welcomes queued), Matteo NOT yet enrolled
            state_after_r1 = json.loads((work / "var/sim_moodle.json").read_text(encoding="utf-8"))
            self.assertEqual(len(state_after_r1["welcome_queue_events"]), 2)

            # RUN 2: Re-run the exact same file (recovers Matteo AND proves replay safety for Chiara & Sara!)
            run2 = engine.process_file(FICTIONAL_CSV_PATH, mode="apply")
            r2_map = {(r.employee_id, r.course_code): r for r in run2.results}

            # Chiara & Sara on replay: already enrolled, no duplicate welcome triggered
            for key in [
                ("EMP-2001", "L4ALL-SAFE-01"),
                ("EMP-2001", "L4ALL-GDPR-01"),
                ("EMP-1042", "L4ALL-SAFE-01"),
            ]:
                self.assertEqual(r2_map[key].overall_outcome, "already_up_to_date")
                self.assertEqual(r2_map[key].enrolment_outcome, "already_enrolled_no_change")
                self.assertEqual(r2_map[key].email_welcome_trigger, "none_replay_no_change")
                self.assertEqual(r2_map[key].email_delivery_status, "not_triggered")

            # Matteo on Run 2: account recovered without triggering a second welcome, enrolment now completed!
            matteo_r2 = r2_map[("EMP-2005", "L4ALL-SAFE-01")]
            self.assertEqual(matteo_r2.account_outcome, "existing_account_recovered")
            self.assertEqual(matteo_r2.enrolment_outcome, "enrolled")
            self.assertEqual(matteo_r2.email_welcome_trigger, "none_on_recovery_queued_in_prior_run")

            # RUN 3: Run the exact same file once more after recovery -> 100% idempotent no-op for valid learners
            run3 = engine.process_file(FICTIONAL_CSV_PATH, mode="apply")
            r3_map = {(r.employee_id, r.course_code): r for r in run3.results}
            self.assertEqual(r3_map[("EMP-2005", "L4ALL-SAFE-01")].overall_outcome, "already_up_to_date")
            self.assertEqual(r3_map[("EMP-2005", "L4ALL-SAFE-01")].email_delivery_status, "not_triggered")

            # Inspect final simulated Moodle state:
            final_state = json.loads((work / "var/sim_moodle.json").read_text(encoding="utf-8"))
            # Original 4 users + Chiara + Matteo = 6 total (no duplicate for Sara, Marco, Elena, Chiara, or Matteo!)
            self.assertEqual(len(final_state["users"]), 6)
            # Welcome queue STILL has only 2 events (1 for Chiara, 1 for Matteo — zero replay welcomes!)
            self.assertEqual(len(final_state["welcome_queue_events"]), 2)

            # Verify returning learner Sara kept her password hash, auth, original course, and training history
            sara = next(u for u in final_state["users"] if u["username"] == "sara.rossi")
            self.assertEqual(sara["password_hash"], "$2y$10$existing_sara_bcrypt_hash_preserved")
            self.assertEqual(sara["auth"], "manual")
            self.assertEqual(len(sara["training_history"]), 1)
            sara_courses = [e["course_id"] for e in final_state["enrolments"] if e["user_id"] == 42]
            self.assertEqual(sorted(sara_courses), [10, 11])

            # Verify CSV report has UTF-8 BOM for Excel and expected columns
            raw_report_bytes = Path(run2.report_path).read_bytes()
            self.assertTrue(raw_report_bytes.startswith(b"\xef\xbb\xbf"))
            with Path(run2.report_path).open("r", encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.DictReader(fh))
                self.assertEqual(len(rows), 7)

    def test_changed_email_and_legacy_pre_app_account_never_create_second_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cfg_path = _write_temp_demo_config(work, changed_email_policy="flag_for_review")
            cfg = load_config(cfg_path)
            engine = ImportEngine(cfg)

            special_csv = work / "legacy_and_changed_email.csv"
            special_csv.write_text(
                "employee_id,first_name,last_name,email,course_code\n"
                # Sara (EMP-1042) with a CHANGED email address -> must NOT create a second account!
                "EMP-1042,Sara,Rossi,sara.newmail@pilot-test.l4all.example,L4ALL-GDPR-01\n"
                # Giulia Neri (used Moodle before this app, empty idnumber in Moodle) -> matched safely!
                "EMP-1060,Giulia,Neri,giulia.neri@pilot-test.l4all.example,L4ALL-SAFE-01\n",
                encoding="utf-8",
            )
            summary = engine.process_file(special_csv, mode="apply")
            by_emp = {r.employee_id: r for r in summary.results}

            self.assertEqual(by_emp["EMP-1042"].account_outcome, "flagged_email_changed_review")
            self.assertEqual(by_emp["EMP-1042"].moodle_username, "sara.rossi")
            self.assertEqual(by_emp["EMP-1060"].account_outcome, "existing_account_reused")
            self.assertEqual(by_emp["EMP-1060"].moodle_username, "g.neri")
            self.assertEqual(by_emp["EMP-1060"].enrolment_outcome, "enrolled")

            final_state = json.loads((work / "var/sim_moodle.json").read_text(encoding="utf-8"))
            self.assertEqual(len(final_state["users"]), 4)  # Zero new accounts created!

    def test_concurrent_scheduled_runs_on_same_file_and_shared_folder_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cfg_path = _write_temp_demo_config(work)
            cfg = load_config(cfg_path)
            engine = ImportEngine(cfg)

            # 1. Test active SQLite batch lock blocks a second concurrent run on the exact same file
            sha = "a" * 64
            with engine.state_store.claim_file_lock(sha, "BATCH-1"):
                with self.assertRaises(ConcurrentFileLockError):
                    with engine.state_store.claim_file_lock(sha, "BATCH-2"):
                        pass

            # 2. Test scheduled shared-folder mode (`run-folder`) uses identical import logic & archives file
            inbox = cfg.paths.inbox_dir
            inbox.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / "samples" / "hr_single_learner_pilot.csv", inbox / "approved_batch.csv")

            exit_code = cli_main(["run-folder", "--config", str(cfg_path)])
            self.assertEqual(exit_code, 0)
            self.assertEqual(list(inbox.glob("*.csv")), [])
            self.assertEqual(len(list(cfg.paths.processed_dir.glob("*approved_batch.csv"))), 1)

            # Second scheduled tick sees empty inbox -> clean no-op
            exit_code_2 = cli_main(["run-folder", "--config", str(cfg_path)])
            self.assertEqual(exit_code_2, 0)

    def test_indeterminate_write_followed_by_confirmed_moodle_state_succeeds_without_duplicate(self) -> None:
        """If HTTP times out AFTER Moodle actually enrolled the learner, state check detects success."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cfg_path = _write_temp_demo_config(work)
            cfg = load_config(cfg_path)
            engine = ImportEngine(cfg)

            class TimeoutAfterCommitBackend(SimulatedMoodleBackend):
                def enrol_user(self, user_id: int, course_id: int, role_id: int = 5) -> None:
                    super().enrol_user(user_id, course_id, role_id)
                    raise IndeterminateMoodleError("Read timed out after Moodle committed enrolment")

            backend = TimeoutAfterCommitBackend(
                state_file=work / "var/sim_moodle.json",
                seed_file=work / "seed.json",
            )
            pilot_csv = REPO_ROOT / "samples" / "hr_single_learner_pilot.csv"
            summary = engine.process_file(pilot_csv, mode="apply", backend=backend)
            self.assertEqual(len(summary.results), 1)
            self.assertEqual(summary.results[0].account_outcome, "account_created")
            self.assertEqual(summary.results[0].enrolment_outcome, "enrolled")
            self.assertEqual(summary.results[0].overall_outcome, "imported")


if __name__ == "__main__":
    unittest.main()
