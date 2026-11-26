"""Unit tests for HR CSV parsing, Italian Excel semicolon support, and validation rules."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from hr_moodle_import.config import (
    AppConfig,
    CsvConfig,
    EnvironmentConfig,
    IdentityConfig,
    MoodleConfig,
    PathsConfig,
    ValidationConfig,
)
from hr_moodle_import.validator import CsvFormatError, parse_and_validate_hr_csv


def make_test_config(root: Path, allowed_domains: tuple[str, ...] = ("pilot-test.l4all.example",)) -> AppConfig:
    return AppConfig(
        project_root=root,
        environment=EnvironmentConfig(
            name="test",
            allowed_test_site_url="https://test-lms.l4all.example",
        ),
        moodle=MoodleConfig(
            backend="simulated",
            site_url="https://test-lms.l4all.example",
        ),
        csv=CsvConfig(),
        identity=IdentityConfig(),
        validation=ValidationConfig(allowed_recipient_domains=allowed_domains),
        paths=PathsConfig(
            state_db=root / "state.db",
            inbox_dir=root / "inbox",
            processing_dir=root / "processing",
            processed_dir=root / "processed",
            failed_dir=root / "failed",
            reports_dir=root / "reports",
        ),
    )


class ValidatorTests(unittest.TestCase):
    def test_italian_excel_semicolon_headers_and_multi_course_cell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_test_config(root)
            csv_file = root / "hr_it.csv"
            csv_file.write_text(
                "matricola;nome;cognome;indirizzo_email;codice_corso\n"
                "EMP-10;Nicolò;Riva;nicolo.riva@pilot-test.l4all.example;L4ALL-SAFE-01|L4ALL-GDPR-01\n",
                encoding="utf-8-sig",
            )
            parsed = parse_and_validate_hr_csv(csv_file, cfg)
            self.assertEqual(len(parsed), 2)
            self.assertFalse(parsed[0].has_errors)
            self.assertFalse(parsed[1].has_errors)
            self.assertEqual(parsed[0].row.source_row_number, 2)
            self.assertEqual(parsed[1].row.source_row_number, 2)
            self.assertEqual(parsed[0].row.course_code, "L4ALL-SAFE-01")
            self.assertEqual(parsed[1].row.course_code, "L4ALL-GDPR-01")
            self.assertEqual(parsed[0].row.full_name, "Nicolò Riva")

    def test_italian_descriptive_moodle_course_shortnames_with_parentheses_and_apostrophes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_test_config(root)
            csv_file = root / "dussmann_courses.csv"
            csv_file.write_text(
                "employee_id,first_name,last_name,email,course_code\n"
                "EMP-20,Sara,Rossi,sara@pilot-test.l4all.example,Corso di Onboarding (N)|Pensa all'ambiente\n"
                "EMP-21,Bad,Course,sara2@pilot-test.l4all.example,not-a-course@pilot-test.l4all.example\n",
                encoding="utf-8",
            )
            parsed = parse_and_validate_hr_csv(csv_file, cfg)
            self.assertEqual(len(parsed), 3)
            self.assertFalse(parsed[0].has_errors)
            self.assertFalse(parsed[1].has_errors)
            self.assertTrue(parsed[2].has_errors)
            self.assertIn("invalid_course_code_format", [i.code for i in parsed[2].issues])

    def test_detects_missing_email_domain_typo_role_mailbox_and_disallowed_domain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_test_config(root, allowed_domains=())
            csv_file = root / "bad_rows.csv"
            csv_file.write_text(
                "employee_id,first_name,last_name,email,course_code\n"
                "E1,Luca,Bianchi,,L4ALL-SAFE-01\n"
                "E2,Anna,Blu,anna.blu@gmial.com,L4ALL-SAFE-01\n"
                "E3,Ufficio,HR,info@company.it,L4ALL-SAFE-01\n",
                encoding="utf-8",
            )
            parsed = parse_and_validate_hr_csv(csv_file, cfg)
            self.assertEqual([p.row.source_row_number for p in parsed], [2, 3, 4])
            self.assertIn("missing_email", [i.code for i in parsed[0].issues])
            self.assertIn("suspected_domain_typo", [i.code for i in parsed[1].issues])
            self.assertIn("gmail.com", parsed[1].issues[0].suggested_action)
            self.assertIn("role_based_email", [i.code for i in parsed[2].issues])

    def test_pilot_domain_guard_blocks_external_addresses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_test_config(root, allowed_domains=("pilot-test.l4all.example",))
            csv_file = root / "external.csv"
            csv_file.write_text(
                "employee_id,first_name,last_name,email,course_code\n"
                "E9,Real,Customer,real.person@gmail.com,L4ALL-SAFE-01\n",
                encoding="utf-8",
            )
            parsed = parse_and_validate_hr_csv(csv_file, cfg)
            self.assertTrue(parsed[0].has_errors)
            self.assertIn("disallowed_email_domain", [i.code for i in parsed[0].issues])

    def test_cross_row_duplicate_and_shared_email_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_test_config(root)
            csv_file = root / "conflicts.csv"
            csv_file.write_text(
                "employee_id,first_name,last_name,email,course_code\n"
                "E1,Sara,Rossi,shared@pilot-test.l4all.example,L4ALL-SAFE-01\n"
                "E2,Marco,Rossi,shared@pilot-test.l4all.example,L4ALL-SAFE-01\n"
                "E3,Chiara,Ferri,chiara@pilot-test.l4all.example,L4ALL-SAFE-01\n"
                "E3,Chiara,Ferri,chiara@pilot-test.l4all.example,L4ALL-SAFE-01\n",
                encoding="utf-8",
            )
            parsed = parse_and_validate_hr_csv(csv_file, cfg)
            self.assertIn("duplicate_email_different_employees", [i.code for i in parsed[0].issues])
            self.assertIn("duplicate_email_different_employees", [i.code for i in parsed[1].issues])
            self.assertFalse(parsed[2].has_errors)
            self.assertIn("duplicate_assignment_in_file", [i.code for i in parsed[3].issues])

    def test_missing_required_header_raises_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_test_config(root)
            csv_file = root / "missing_col.csv"
            csv_file.write_text("employee_id,first_name,last_name\nE1,A,B\n", encoding="utf-8")
            with self.assertRaises(CsvFormatError):
                parse_and_validate_hr_csv(csv_file, cfg)


if __name__ == "__main__":
    unittest.main()
