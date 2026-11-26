# L4ALL HR-to-Moodle Learner Import (`hr-moodle-import`)

A zero-dependency Python 3.11+ tool that reads an HR-approved learner CSV, validates rows and course codes, safely matches or creates Moodle accounts on the **L4ALL Moodle test environment**, enrols learners into courses, and writes an Excel-ready CSV report separating **account**, **enrolment**, and **email** outcomes.

---

## 1. Architecture & Safety Safeguards

- **Integration method**: Official Moodle Web Services REST API (`/webservice/rest/server.php`, JSON responses, PHP-bracket form-urlencoded POST requests) using 6 core functions standard across Moodle 3.10, 4.1 LTS–4.5 LTS, and 5.x:
  - `core_webservice_get_site_info`
  - `core_user_get_users_by_field`
  - `core_user_create_users` (`createpassword=1` for `manual` accounts so Moodle's standard cron queues one new-account welcome)
  - `core_course_get_courses_by_field`
  - `core_enrol_get_users_courses`
  - `enrol_manual_enrol_users`
- **Explicit test-site lock**: Live runs verify both `moodle.site_url` and Moodle's own `core_webservice_get_site_info` response against `environment.allowed_test_site_url`, and refuse production-looking hostnames unless explicitly overridden.
- **Pilot inbox allowlist**: `validation.allowed_recipient_domains` blocks accidental sends to real learner domains while testing on a cloned environment.
- **No secret leakage**: Web Service tokens are read strictly from environment variables (or a gitignored `.env` file), sent in POST bodies (never URLs), and scrubbed from any error output.
- **Safe person matching**: Checks `idnumber` (employee ID), `email`, and planned `username` before writing. Returning learners keep their existing account, password, sign-in method, enrolments, and training history. Changed emails and ambiguous matches are flagged for review—never creating a duplicate account.
- **Idempotent replay & crash recovery**: Uses SQLite (`var/state.sqlite3`) with atomic locks (`BEGIN IMMEDIATE`) plus live Moodle state verification before retrying any interrupted step.

---

## 2. Installation

Requires **Python 3.11+** (tested on Python 3.14; uses only the Python standard library—no internet or external packages required).

```powershell
git clone https://github.com/Farazhaghgoo/automatic-checker-L4ALL.git
cd automatic-checker-L4ALL
python -m pip install -e .
```

*(If `pip` is restricted on a corporate machine, every command below also works directly via `$env:PYTHONPATH="src"; python -m hr_moodle_import ...` on Windows or `PYTHONPATH=src python3 -m hr_moodle_import ...` on Linux.)*

Run the automated test suite:

```powershell
python -m unittest discover -s tests -v
```

### 1-Click Browser Upload Screen (For Non-Technical HR / Office Staff)

Non-technical staff do not need to use the command line. Double-click **`Start_Importer.bat`** (or run `hr-moodle-import ui --open-browser`) to open the local browser screen at `http://127.0.0.1:8765/`:
1. Choose the Moodle environment and select the Excel `.csv` file.
2. Click **1. Check & Preview File** (catches missing emails, domain typos, ambiguous users, and unknown courses without changing Moodle).
3. Click **2. Import Valid Learners to Moodle** and click **Download Excel Report (.csv)**.

---

## 3. Local Preview & Local Simulation (No Moodle Access Needed)

### Offline preview (file checks only; Moodle lookups marked `unverified_offline`)

```powershell
hr-moodle-import preview `
  --config config\local_demo.toml `
  --file samples\hr_learners_fictional.csv `
  --offline `
  --report var\reports\preview_offline.csv
```

### Verified preview against the local simulated L4ALL test environment

```powershell
hr-moodle-import preview `
  --config config\local_demo.toml `
  --file samples\hr_learners_fictional.csv `
  --report var\reports\preview_verified.csv
```

Pre-generated example reports for offline preview, verified preview, initial apply with a mid-run interruption, recovery + replay, and clean replay are saved in `samples/example_outputs/`.

---

## 4. Running Your First Live Test on the L4ALL Moodle Test Site

### Step 1: Ask IT / Moodle Admin to enable the External Service token on the L4ALL test site
1. In Moodle (**test site only**), enable **Web services** and **REST protocol** (*Site administration → Server → Web services → Overview*).
2. Create a dedicated service user and External Service with these 6 functions:
   `core_webservice_get_site_info`, `core_user_get_users_by_field`, `core_user_create_users`, `core_course_get_courses_by_field`, `core_enrol_get_users_courses`, `enrol_manual_enrol_users`.
3. Grant the service user role capabilities: `webservice/rest:use`, `moodle/user:create`, `moodle/user:viewdetails`, `moodle/user:viewalldetails`, `moodle/course:view`, `moodle/course:viewhiddencourses`, `enrol/manual:enrol`, `moodle/role:assign`.

### Step 2: Configure your local test-site settings and secret token
1. Copy `config\l4all_test.example.toml` to `config\l4all_test.toml` and set:
   - `allowed_test_site_url` and `site_url` to the exact L4ALL test Moodle HTTPS URL.
   - `allowed_recipient_domains` to your team-controlled test email domain(s).
2. Copy `.env.example` to `.env` and paste the Web Service token into `L4ALL_MOODLE_WS_TOKEN=...`.
3. Edit `samples\hr_single_learner_pilot.csv` so `email` is a team-controlled test inbox you can open and `course_code` matches an existing course shortname on the L4ALL test site.

### Step 3: Verify connection, preview, and import 1 fictional learner

```powershell
# 1. Verify test-site lock, Moodle version, and enabled functions
hr-moodle-import check-connection --config config\l4all_test.toml

# 2. Preview without changing Moodle or sending mail
hr-moodle-import preview --config config\l4all_test.toml --file samples\hr_single_learner_pilot.csv

# 3. Apply the 1-learner import on the L4ALL test site
hr-moodle-import apply --config config\l4all_test.toml --file samples\hr_single_learner_pilot.csv
```

---

## 5. Reading the HR Report in Excel

Reports are written as **UTF-8 with BOM (`utf-8-sig`)** so Microsoft Excel opens Italian accented names cleanly by double-clicking the `.csv` file.

| Column | What HR should look for |
|---|---|
| `source_row_number` | Exact Excel row number in the HR CSV (`2` = first learner row under headers). |
| `overall_outcome` | `imported`, `already_up_to_date`, `rejected_fix_row` (HR fixes CSV), or `review_required` (admin/HR check). |
| `verification_level` | `verified_moodle` or `unverified_offline` (when preview ran without Moodle access). |
| `account_outcome` | Separate account result (`account_created`, `existing_account_reused`, `existing_account_recovered`, `flagged_ambiguous_match`, `flagged_email_changed_review`, `held_until_course_verified`). |
| `enrolment_outcome` | Separate course result (`enrolled`, `already_enrolled_no_change`, `flagged_unknown_course`, `unknown_review_required`). |
| `email_welcome_trigger` | Whether Moodle queued a new-account welcome (`new_account_welcome_queued`) or skipped mail on replay (`none_replay_no_change`). |
| `email_delivery_status` | Reported as **`unknown`** whenever mail may be in flight unless verified delivery events are passed via `--delivery-evidence`. A learner can be `enrolled` while their email is still queued in Postfix/SMTP. |
| `reason` & `suggested_action` | Plain-English explanation and exact next step for HR or IT. |

---

## 6. Scheduling the Shared-Folder Job (`run-folder`)

`run-folder` atomically moves `*.csv` files from `inbox_dir` → `processing_dir`, runs the exact same `ImportEngine.process_file` logic as `apply`, archives completed files to `processed_dir`, and writes reports to `reports_dir`.

### Windows Task Scheduler (every 10 minutes on an office/automation host)

```powershell
schtasks /Create /SC MINUTE /MO 10 /TN "L4ALL_HR_Moodle_Import" `
  /TR "powershell.exe -NoProfile -WindowStyle Hidden -Command \"Set-Location 'C:\path\to\automatic-checker-L4ALL'; hr-moodle-import run-folder --config config\l4all_test.toml\""
```

### Linux `cron` (every 10 minutes on a Linux VM/server)

```cron
*/10 * * * * cd /opt/l4all/hr-moodle-import && /opt/l4all/hr-moodle-import/.venv/bin/hr-moodle-import run-folder --config config/l4all_test.toml >> /var/log/l4all-hr-import.log 2>&1
```

---

## 7. How to Verify in Moodle & Check the Test Inbox

1. **Check the user record in Moodle (Admin)**:
   - Open *Site administration → Users → Accounts → Browse list of users*.
   - Search the `moodle_username` from the CSV report. Confirm **one** account exists and its *ID number* (`idnumber`) matches `employee_id`.
2. **Check the course enrolment (Admin)**:
   - Open the target course → *Participants*. Confirm the learner is listed with role **Student** and status **Active** (and for returning learners, check their previous course still shows its original completion/certificate history).
3. **Check the test inbox & learner login**:
   - Wait 1–2 minutes for Moodle's scheduled cron task (`\core\task\send_new_user_passwords_task`) to hand the welcome email to Postfix/SMTP.
   - Open the team-controlled test inbox (check both **Inbox** and **Junk/Spam**; if using local mail capture such as Mailpit/MailHog on test, open its web view; if delayed on a Postfix host, IT can check `mailq`).
   - Follow the login link in the welcome email, sign in with the temporary password, complete the forced password change, open **Dashboard / My courses**, and launch the assigned course.
