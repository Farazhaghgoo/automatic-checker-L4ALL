"""Local localhost web interface so non-technical HR/office staff can preview and import CSVs."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
from pathlib import Path
import secrets
import tempfile
from urllib.parse import parse_qs, urlparse
import webbrowser

from .config import ConfigError, load_config, redact_secrets
from .engine import ImportEngine
from .models import BatchRunSummary
from .moodle_client import MoodleError
from .state_store import ConcurrentFileLockError
from .validator import CsvFormatError


def _discover_configs(project_root: Path) -> list[Path]:
    cfg_dir = project_root / "config"
    if not cfg_dir.is_dir():
        return []
    live_configs = sorted(
        p for p in cfg_dir.glob("*.toml") if not p.name.endswith(".example.toml")
    )
    return live_configs


class _AppWebState:
    def __init__(self, project_root: Path, default_config: Path | None = None) -> None:
        self.project_root = project_root.resolve()
        self.default_config = default_config.resolve() if default_config else None
        self.csrf_token = secrets.token_hex(16)
        self.staged_files: dict[str, tuple[str, bytes]] = {}
        self.reports: dict[str, tuple[str, bytes]] = {}

    def available_configs(self) -> list[Path]:
        discovered = _discover_configs(self.project_root)
        if self.default_config and self.default_config not in discovered and self.default_config.is_file():
            discovered.insert(0, self.default_config)
        return discovered

    def resolve_selected_config(self, name: str) -> Path:
        for cfg in self.available_configs():
            if cfg.name == name:
                return cfg
        raise ConfigError(f"Unknown configuration selection '{name}'.")


def _badge_html(outcome: str) -> str:
    styles = {
        "imported": ("#e6f4ea", "#137333", "Imported"),
        "ready_to_import": ("#e6f4ea", "#137333", "Ready to import"),
        "ready_unverified_offline": ("#e8f0fe", "#1967d2", "Valid CSV (offline check)"),
        "already_up_to_date": ("#f1f3f4", "#3c4043", "Already enrolled"),
        "rejected_fix_row": ("#fce8e6", "#c5221f", "Fix row in Excel"),
        "review_required": ("#fef7e0", "#b06000", "Needs review"),
    }
    bg, fg, label = styles.get(outcome, ("#f1f3f4", "#3c4043", outcome))
    return (
        f'<span style="display:inline-block;padding:3px 9px;border-radius:999px;'
        f'background:{bg};color:{fg};font-weight:600;font-size:0.84rem;white-space:nowrap;">'
        f"{html.escape(label)}</span>"
    )


def render_page(
    state: _AppWebState,
    selected_config_name: str = "",
    summary: BatchRunSummary | None = None,
    staged_id: str = "",
    uploaded_filename: str = "",
    report_id: str = "",
    error_message: str = "",
) -> str:
    configs = state.available_configs()
    if not selected_config_name and configs:
        if state.default_config:
            selected_config_name = state.default_config.name
        else:
            selected_config_name = configs[0].name

    options_html = []
    for cfg_path in configs:
        sel = " selected" if cfg_path.name == selected_config_name else ""
        label = cfg_path.stem.replace("_", " ").title()
        options_html.append(
            f'<option value="{html.escape(cfg_path.name)}"{sel}>{html.escape(label)} ({html.escape(cfg_path.name)})</option>'
        )

    alert_block = ""
    if error_message:
        alert_block = (
            '<div style="background:#fce8e6;border-left:4px solid #c5221f;padding:12px 16px;'
            'border-radius:6px;margin-bottom:20px;color:#8c1d18;">'
            f"<strong>Action could not finish:</strong> {html.escape(error_message)}</div>"
        )

    results_block = ""
    if summary is not None:
        counts = summary.counts_by_outcome
        cards = []
        for key, label, color in (
            ("ready_to_import", "Ready to import", "#137333"),
            ("imported", "Imported to Moodle", "#137333"),
            ("already_up_to_date", "Already enrolled", "#5f6368"),
            ("rejected_fix_row", "Rows for HR to fix", "#c5221f"),
            ("review_required", "Flagged for review", "#b06000"),
            ("ready_unverified_offline", "Checked offline", "#1967d2"),
        ):
            if counts.get(key, 0) > 0:
                cards.append(
                    f'<div style="background:#fff;border:1px solid #dadce0;border-radius:8px;padding:12px 16px;min-width:140px;">'
                    f'<div style="font-size:1.6rem;font-weight:700;color:{color};">{counts[key]}</div>'
                    f'<div style="font-size:0.86rem;color:#5f6368;">{html.escape(label)}</div></div>'
                )

        is_preview = summary.mode.startswith("preview")
        apply_button_html = ""
        if is_preview and staged_id:
            ready_count = counts.get("ready_to_import", 0) + counts.get("ready_unverified_offline", 0)
            if ready_count > 0:
                apply_button_html = f"""
                <form method="POST" action="/apply" style="display:inline-block;margin-right:12px;">
                  <input type="hidden" name="csrf_token" value="{html.escape(state.csrf_token)}">
                  <input type="hidden" name="staged_id" value="{html.escape(staged_id)}">
                  <input type="hidden" name="config_name" value="{html.escape(selected_config_name)}">
                  <button type="submit" style="background:#185940;color:#fff;border:none;padding:10px 18px;border-radius:6px;font-weight:600;cursor:pointer;font-size:0.95rem;">
                    2. Import Valid Learners to Moodle ({ready_count})
                  </button>
                </form>
                """

        download_html = ""
        if report_id:
            download_html = (
                f'<a href="/download/{html.escape(report_id)}" '
                'style="display:inline-block;background:#fff;color:#185940;border:1px solid #185940;'
                'padding:9px 16px;border-radius:6px;text-decoration:none;font-weight:600;font-size:0.95rem;">'
                "Download Excel Report (.csv)</a>"
            )

        rows_html = []
        for r in summary.results:
            rows_html.append(
                "<tr>"
                f"<td style='padding:10px 8px;border-bottom:1px solid #e6ece8;'>{r.source_row_number}</td>"
                f"<td style='padding:10px 8px;border-bottom:1px solid #e6ece8;'><strong>{html.escape(r.learner_name or '—')}</strong><br>"
                f"<span style='color:#5f6368;font-size:0.85rem;'>ID: {html.escape(r.employee_id or '—')} · {html.escape(r.email or 'no email')}</span></td>"
                f"<td style='padding:10px 8px;border-bottom:1px solid #e6ece8;'><code>{html.escape(r.course_code or '—')}</code></td>"
                f"<td style='padding:10px 8px;border-bottom:1px solid #e6ece8;'>{_badge_html(r.overall_outcome)}</td>"
                f"<td style='padding:10px 8px;border-bottom:1px solid #e6ece8;font-size:0.88rem;'>"
                f"<div><strong>Account:</strong> {html.escape(r.account_outcome)}"
                f"{f' (<code>{html.escape(r.moodle_username)}</code>)' if r.moodle_username else ''}</div>"
                f"<div><strong>Course:</strong> {html.escape(r.enrolment_outcome)}</div>"
                f"<div><strong>Email delivery:</strong> {html.escape(r.email_delivery_status)}</div></td>"
                f"<td style='padding:10px 8px;border-bottom:1px solid #e6ece8;font-size:0.88rem;'>"
                f"<div>{html.escape(r.reason)}</div>"
                f"<div style='color:#185940;margin-top:3px;'><strong>Next step:</strong> {html.escape(r.suggested_action)}</div></td>"
                "</tr>"
            )

        mode_banner = (
            "Preview only — Moodle has NOT been changed and NO emails were sent."
            if is_preview
            else "Import finished — Moodle accounts and course enrolments have been updated."
        )

        results_block = f"""
        <section style="background:#fff;border:1px solid #cdd8cf;border-radius:10px;padding:22px;margin-top:24px;">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:14px;">
            <div>
              <h2 style="margin:0;font-size:1.25rem;color:#1d3029;">Results for {html.escape(uploaded_filename or 'uploaded file')}</h2>
              <p style="margin:4px 0 0;color:#506359;font-size:0.92rem;">{html.escape(mode_banner)} (Batch <code>{html.escape(summary.batch_id)}</code>)</p>
            </div>
            <div>{apply_button_html}{download_html}</div>
          </div>
          <div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:18px;">{''.join(cards)}</div>
          <div style="overflow-x:auto;">
            <table style="width:100%;border-collapse:collapse;text-align:left;font-size:0.93rem;">
              <thead>
                <tr style="background:#eaf1e7;color:#185940;">
                  <th style="padding:10px 8px;">Excel Row</th>
                  <th style="padding:10px 8px;">Learner</th>
                  <th style="padding:10px 8px;">Course</th>
                  <th style="padding:10px 8px;">Status</th>
                  <th style="padding:10px 8px;">Moodle &amp; Email Details</th>
                  <th style="padding:10px 8px;">Explanation &amp; Next Step</th>
                </tr>
              </thead>
              <tbody>{''.join(rows_html)}</tbody>
            </table>
          </div>
        </section>
        """

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>HR Learner Importer · Moodle</title>
</head>
<body style="margin:0;background:#f8f9f5;color:#1d3029;font-family:'Segoe UI',system-ui,sans-serif;line-height:1.5;">
  <header style="background:#fff;border-bottom:1px solid #cdd8cf;padding:14px 24px;">
    <div style="max-width:1120px;margin:auto;display:flex;justify-content:space-between;align-items:center;">
      <strong style="font-size:1.15rem;color:#185940;">HR-to-Moodle Learner Importer</strong>
      <span style="font-size:0.86rem;color:#506359;">Check Excel/CSV · Create or Reuse Account · Enrol Course</span>
    </div>
  </header>
  <main style="max-width:1120px;margin:28px auto;padding:0 20px 48px;">
    {alert_block}
    <section style="background:#fff;border:1px solid #cdd8cf;border-radius:10px;padding:22px;">
      <h1 style="margin:0 0 6px;font-size:1.35rem;">Upload Approved HR Learner File (.csv)</h1>
      <p style="margin:0 0 18px;color:#506359;font-size:0.94rem;">
        Step 1 checks every row (missing emails, typos like <code>gmial.com</code>, existing Moodle staff accounts, and course names) <strong>without changing Moodle</strong>. Step 2 imports the valid rows and gives you an Excel report.
      </p>
      <form method="POST" action="/preview" enctype="multipart/form-data" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px;align-items:end;">
        <input type="hidden" name="csrf_token" value="{html.escape(state.csrf_token)}">
        <div>
          <label for="config_name" style="display:block;font-weight:600;font-size:0.9rem;margin-bottom:6px;">Target Moodle Environment</label>
          <select id="config_name" name="config_name" style="width:100%;padding:9px 10px;border:1px solid #97aa9b;border-radius:6px;font-size:0.95rem;">
            {''.join(options_html)}
          </select>
        </div>
        <div>
          <label for="csv_file" style="display:block;font-weight:600;font-size:0.9rem;margin-bottom:6px;">HR CSV File (saved from Excel)</label>
          <input id="csv_file" type="file" name="csv_file" accept=".csv,text/csv" required style="width:100%;padding:7px;border:1px solid #97aa9b;border-radius:6px;background:#fff;">
        </div>
        <div>
          <button type="submit" style="background:#185940;color:#fff;border:none;padding:10px 18px;border-radius:6px;font-weight:600;cursor:pointer;font-size:0.95rem;width:100%;">
            1. Check &amp; Preview File
          </button>
        </div>
      </form>
    </section>
    {results_block}
  </main>
</body>
</html>"""


def _parse_multipart_form(headers, body: bytes) -> tuple[dict[str, str], tuple[str, bytes] | None]:
    """Parse multipart/form-data using email.parser (Python 3.13+ / 3.14 safe without deprecated cgi)."""
    from email.parser import BytesParser
    from email.policy import default as default_policy

    content_type = headers.get("Content-Type", "")
    mime_blob = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + body
    msg = BytesParser(policy=default_policy).parsebytes(mime_blob)

    fields: dict[str, str] = {}
    uploaded_file: tuple[str, bytes] | None = None

    if msg.is_multipart():
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if not name:
                continue
            if filename is not None:
                uploaded_file = (Path(filename).name, payload)
            else:
                fields[str(name)] = payload.decode("utf-8", errors="replace")
    return fields, uploaded_file


def create_http_server(
    project_root: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    default_config: Path | None = None,
) -> ThreadingHTTPServer:
    app_state = _AppWebState(project_root=project_root, default_config=default_config)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A003
            return

        def _send_html(self, content: str, status: int = HTTPStatus.OK) -> None:
            encoded = content.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/":
                self._send_html(render_page(app_state))
                return

            if parsed.path.startswith("/download/"):
                rep_id = parsed.path.removeprefix("/download/").strip()
                if rep_id not in app_state.reports:
                    self._send_html("Report not found.", status=HTTPStatus.NOT_FOUND)
                    return
                fname, raw_bytes = app_state.reports[rep_id]
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(raw_bytes)))
                self.end_headers()
                self.wfile.write(raw_bytes)
                return

            self._send_html("Not found.", status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            parsed = urlparse(self.path)

            if parsed.path == "/preview":
                fields, uploaded = _parse_multipart_form(self.headers, body)
                if fields.get("csrf_token") != app_state.csrf_token:
                    self._send_html("Invalid session token. Reload the page.", status=HTTPStatus.FORBIDDEN)
                    return
                cfg_name = fields.get("config_name", "")
                if not uploaded or not uploaded[1]:
                    self._send_html(
                        render_page(app_state, selected_config_name=cfg_name, error_message="Please choose a CSV file.")
                    )
                    return
                orig_name, file_bytes = uploaded
                staged_id = secrets.token_hex(12)
                app_state.staged_files[staged_id] = (orig_name, file_bytes)
                self._run_engine_and_render(
                    mode="preview",
                    cfg_name=cfg_name,
                    staged_id=staged_id,
                    orig_name=orig_name,
                    file_bytes=file_bytes,
                )
                return

            if parsed.path == "/apply":
                form_qs = parse_qs(body.decode("utf-8", errors="replace"))
                token = (form_qs.get("csrf_token") or [""])[0]
                if token != app_state.csrf_token:
                    self._send_html("Invalid session token. Reload the page.", status=HTTPStatus.FORBIDDEN)
                    return
                cfg_name = (form_qs.get("config_name") or [""])[0]
                staged_id = (form_qs.get("staged_id") or [""])[0]
                if staged_id not in app_state.staged_files:
                    self._send_html(
                        render_page(
                            app_state,
                            selected_config_name=cfg_name,
                            error_message="Preview session expired. Please upload and preview the file again.",
                        )
                    )
                    return
                orig_name, file_bytes = app_state.staged_files[staged_id]
                self._run_engine_and_render(
                    mode="apply",
                    cfg_name=cfg_name,
                    staged_id=staged_id,
                    orig_name=orig_name,
                    file_bytes=file_bytes,
                )
                return

            self._send_html("Not found.", status=HTTPStatus.NOT_FOUND)

        def _run_engine_and_render(
            self,
            mode: str,
            cfg_name: str,
            staged_id: str,
            orig_name: str,
            file_bytes: bytes,
        ) -> None:
            cfg = None
            try:
                cfg_path = app_state.resolve_selected_config(cfg_name)
                cfg = load_config(cfg_path)
                engine = ImportEngine(cfg)
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_csv = Path(tmp) / orig_name
                    tmp_csv.write_bytes(file_bytes)
                    summary = engine.process_file(csv_path=tmp_csv, mode=mode)
                    report_bytes = Path(summary.report_path).read_bytes()
                    rep_id = secrets.token_hex(10)
                    dl_name = Path(summary.report_path).name
                    app_state.reports[rep_id] = (dl_name, report_bytes)
                self._send_html(
                    render_page(
                        app_state,
                        selected_config_name=cfg_name,
                        summary=summary,
                        staged_id=staged_id,
                        uploaded_filename=orig_name,
                        report_id=rep_id,
                    )
                )
            except (ConfigError, CsvFormatError, MoodleError, ConcurrentFileLockError) as exc:
                secrets_tuple = (cfg.get_moodle_token(required=False),) if cfg else ()
                safe_err = redact_secrets(str(exc), secrets_tuple)
                self._send_html(
                    render_page(app_state, selected_config_name=cfg_name, error_message=safe_err)
                )

    return ThreadingHTTPServer((host, port), Handler)


def serve_web_ui(
    project_root: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    default_config: Path | None = None,
    open_browser: bool = False,
) -> None:
    server = create_http_server(project_root=project_root, host=host, port=port, default_config=default_config)
    url = f"http://{host}:{server.server_port}/"
    print(f"HR Learner Importer web screen running at: {url}")
    print("Keep this window open while using the tool. Press Ctrl+C to stop.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping web screen.")
    finally:
        server.server_close()
