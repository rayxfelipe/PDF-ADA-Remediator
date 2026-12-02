from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from io import BufferedIOBase, BytesIO
import json
import logging
import os
import secrets
import sys
import tempfile
import time
import webbrowser
from http.cookies import SimpleCookie
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore, RLock
from typing import Any
from urllib.parse import parse_qs, quote, urlparse
from PIL import Image
from pypdf import PdfReader

from pdf_accessibility_audit import PdfInputError, REMEDIATION_REPORTS_DIR, AuditReport, audit_pdf, write_html, write_json
from pdf_accessibility_remediator import RemediationReport, remediate_pdf, write_remediation_html
from pdf_accessibility_ui import APP_STYLES, app_footer, app_header
from pdf_accessibility_llm import AltTextService, LlmServiceError
from pdf_accessibility_figures import figure_image_png, figure_image_targets

MAX_PDF_BYTES = int(os.getenv("PDF_MAX_UPLOAD_BYTES", str(20 * 1024 * 1024)))
MULTIPART_OVERHEAD_BYTES = 64 * 1024
REQUEST_READ_CHUNK_BYTES = 64 * 1024
_AI_REQUEST_SLOTS = BoundedSemaphore(2)

UPLOAD_PAGE = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PDF Accessibility Checker and Remediator</title>
<style>{APP_STYLES}</style>
</head>
<body>{app_header("PDF Accessibility Checker and Remediator", "Deterministic PDF audits and safe accessibility remediation")}
<main id="main-content" class="container">
<section class="upload-card" aria-labelledby="upload-heading">
<h2 id="upload-heading">Upload a PDF document</h2>
<p class="hint">Screen a PDF against the supported accessibility requirements, review the findings, and apply safe automatic remediation. Maximum size: {MAX_PDF_BYTES // (1024 * 1024)} MB. Source bytes remain in active-session memory; temporary source files are removed after processing. Reset clears the session and its app-managed output. Inactive-session cleanup runs on later requests, after one hour by default.</p>
<p class="hint">Auditing makes no AI calls. When enabled, AI alt-text remediation is a separate opt-in that sends eligible images and limited document context to Azure. Generated descriptions and provenance are stored privately for seven days, with asynchronous deletion; session reset does not delete that cache. Use only documents approved for this processing.</p>
<form id="upload" method="post" action="/upload-pdf" enctype="multipart/form-data">
<div id="dropzone" class="dropzone" tabindex="0" role="button" aria-describedby="dropzone-hint">
<input id="pdf" name="pdf" type="file" accept="application/pdf,.pdf" aria-label="Choose a PDF file to audit" required>
<p id="dropzone-hint">Drag &amp; drop a PDF here, or <span class="link-text">browse files</span></p>
<p id="file-name" class="file-name" aria-live="polite"></p>
</div>
<button id="submit" type="submit" disabled>Run Accessibility Audit</button>
</form></section>
<section id="status" class="status-card" hidden role="status" aria-live="polite" aria-atomic="true">
<div class="spinner" aria-hidden="true"></div><div><strong>Auditing document...</strong><p>The findings will appear when the deterministic audit is complete.</p></div>
</section></main>{app_footer()}
<script>
const form=document.getElementById('upload'),dropzone=document.getElementById('dropzone'),input=document.getElementById('pdf'),button=document.getElementById('submit'),fileName=document.getElementById('file-name'),status=document.getElementById('status');
function selectFile(file){{if(!file)return;if(file.size>{MAX_PDF_BYTES}){{fileName.textContent='File exceeds the {MAX_PDF_BYTES // (1024 * 1024)} MB size limit.';button.disabled=true;input.value='';return;}}fileName.textContent='Selected: '+file.name;button.disabled=false;}}
input.addEventListener('change',event=>selectFile(event.target.files[0]));
dropzone.addEventListener('keydown',event=>{{if(event.key==='Enter'||event.key===' '){{event.preventDefault();input.click();}}}});
['dragenter','dragover'].forEach(name=>dropzone.addEventListener(name,event=>{{event.preventDefault();dropzone.classList.add('dragover');}}));
['dragleave','drop'].forEach(name=>dropzone.addEventListener(name,event=>{{event.preventDefault();dropzone.classList.remove('dragover');}}));
dropzone.addEventListener('drop',event=>{{const file=event.dataTransfer.files[0];if(!file)return;const transfer=new DataTransfer();transfer.items.add(file);input.files=transfer.files;selectFile(file);}});
form.addEventListener('submit',()=>{{button.disabled=true;status.hidden=false;}});
</script></body></html>"""


def _safe_upload_name(value: str) -> str:
    return value.replace("\\", "/").rsplit("/", 1)[-1].lstrip(".")


def _parse_pdf_upload(content_type: str, body: bytes) -> tuple[str, bytes]:
    if not content_type.lower().startswith("multipart/form-data;"):
        raise PdfInputError("Upload must use multipart/form-data.", 400)
    message = BytesParser(policy=email_policy).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + body
    )
    filename = ""
    payload = b""
    for part in message.iter_parts():
        if part.get_param("name", header="content-disposition") == "pdf":
            filename = _safe_upload_name(part.get_filename() or "")
            decoded = part.get_payload(decode=True)
            payload = decoded if isinstance(decoded, bytes) else b""
    if not filename.lower().endswith(".pdf"):
        raise PdfInputError("Select a PDF file.", 400)
    if not payload:
        raise PdfInputError("The uploaded PDF is empty.", 400)
    if len(payload) > MAX_PDF_BYTES:
        raise PdfInputError(f"The uploaded PDF exceeds the {MAX_PDF_BYTES}-byte limit.", 413)
    if not payload.startswith(b"%PDF-"):
        raise PdfInputError("The uploaded file is not a valid PDF.", 400)
    return filename, payload


def _read_limited_body(stream: BufferedIOBase, content_length: int, limit: int) -> bytes:
    if content_length <= 0:
        raise PdfInputError("A request body is required.", 400)

    total = 0
    with tempfile.SpooledTemporaryFile(max_size=min(limit, 2 * 1024 * 1024)) as body:
        remaining = content_length
        while remaining:
            chunk = stream.read(min(REQUEST_READ_CHUNK_BYTES, remaining))
            if not chunk:
                raise PdfInputError("The request body ended before Content-Length bytes were received.", 400)
            remaining -= len(chunk)
            available = max(0, limit - total)
            if available:
                body.write(chunk[:available])
            total += len(chunk)

        if total > limit:
            raise PdfInputError(f"The request body exceeds the {limit}-byte limit.", 413)
        body.seek(0)
        return body.read()


def prepare_audit(
    pdf_path: str | Path,
    audit_json_path: str | Path,
    audit_html_path: str | Path,
    remediation_url: str = "/remediate",
    csrf_token: str = "",
    home_url: str | None = None,
    *,
    ai_available: bool = False,
) -> AuditReport:
    """Create the audit reports without modifying the source PDF."""
    audit_report = audit_pdf(pdf_path)
    write_json(audit_report, audit_json_path)
    write_html(audit_report, audit_html_path, remediation_url, csrf_token, home_url, ai_available=ai_available)
    return audit_report


def apply_remediation(
    source_pdf: str | Path,
    remediated_pdf_path: str | Path,
    remediation_html_path: str | Path,
    default_language: str = "en-US",
    download_url: str | None = None,
    home_url: str | None = None,
    *,
    alt_text_service: AltTextService | None = None,
    json_url: str | None = None,
    preview_url: str | None = None,
) -> RemediationReport:
    """Run remediation only after an explicit caller action."""
    with _ai_request_slot(alt_text_service):
        report = remediate_pdf(source_pdf, remediated_pdf_path, default_language, alt_text_service=alt_text_service)
        write_remediation_html(report, remediation_html_path, download_url, home_url, json_url=json_url, preview_url=preview_url)
    return report


def remediate_api_payload(
    pdf_name: str,
    pdf_bytes: bytes,
    default_language: str = "en-US",
    *,
    allow_ai: bool = False,
) -> tuple[str, bytes]:
    service = AltTextService.from_environment() if allow_ai else None
    if allow_ai and service is None:
        raise ValueError("AI alt-text remediation is not enabled on this host.")
    with tempfile.TemporaryDirectory() as directory:
        work_dir = Path(directory)
        source = work_dir / pdf_name
        output_name = f"{Path(pdf_name).stem}_remediated.pdf"
        output = work_dir / output_name
        source.write_bytes(pdf_bytes)
        with _ai_request_slot(service):
            remediate_pdf(source, output, default_language, alt_text_service=service)
        return output_name, output.read_bytes()


@contextmanager
def _ai_request_slot(service: AltTextService | None) -> Iterator[None]:
    if service is not None and not _AI_REQUEST_SLOTS.acquire(blocking=False):
        raise LlmServiceError("The pilot is already processing two AI requests. Retry later or use deterministic-only remediation.", 429)
    try:
        yield
    finally:
        if service is not None:
            _AI_REQUEST_SLOTS.release()


def _parse_ai_consent(value: str | None) -> bool:
    if value in {None, "", "false"}:
        return False
    if value == "true":
        return True
    raise ValueError("AI consent must be explicitly true or false.")


def _valid_api_key(configured_key: str, supplied_key: str) -> bool:
    return not configured_key or secrets.compare_digest(configured_key, supplied_key)


def _attachment_header(filename: str) -> str:
    return f"attachment; filename*=UTF-8''{quote(filename, safe='')}"


def _delete_owned_output(state: dict[str, Any]) -> None:
    path = state.get("remediated_path")
    if state.get("owns_remediated_path") and isinstance(path, Path):
        path.unlink(missing_ok=True)


def _cleanup_expired_sessions(
    session_states: dict[str, dict[str, Any]],
    now: float,
    ttl_seconds: int,
) -> int:
    expired = [
        session_id
        for session_id, state in session_states.items()
        if not state.get("busy") and now - float(state.get("last_access", 0)) >= ttl_seconds
    ]
    for session_id in expired:
        _delete_owned_output(session_states[session_id])
        del session_states[session_id]
    return len(expired)


def serve_workflow(remediated_pdf_path: Path | None, default_language: str, open_browser: bool) -> None:
    """Accept a browser upload and retain only its remediated output."""
    host = os.getenv("WORKFLOW_HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "0"))
    secure_cookie = bool(os.getenv("WEBSITE_HOSTNAME"))
    session_ttl_seconds = max(60, int(os.getenv("WORKFLOW_SESSION_TTL_SECONDS", "3600")))
    session_states: dict[str, dict[str, Any]] = {}
    sessions_lock = RLock()
    llm_logger = logging.getLogger("pdf_accessibility_llm")
    llm_logger.setLevel(logging.INFO)
    if not llm_logger.hasHandlers():
        llm_logger.addHandler(logging.StreamHandler(sys.stdout))
    alt_text_service = AltTextService.from_environment()

    def new_state() -> dict[str, Any]:
        return {
            "token": secrets.token_urlsafe(32),
            "source_name": None,
            "source_bytes": None,
            "audit_html": None,
            "remediation": None,
            "remediation_html": None,
            "remediated_path": None,
            "owns_remediated_path": False,
            "last_access": time.monotonic(),
            "operation_lock": RLock(),
            "busy": False,
        }

    class WorkflowHandler(BaseHTTPRequestHandler):
        session_id = ""
        session_cookie = ""

        def _state(self) -> dict[str, Any]:
            if self.session_id:
                return session_states[self.session_id]
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            candidate = cookie.get("pdf_workflow")
            requested_id = candidate.value if candidate else ""
            with sessions_lock:
                now = time.monotonic()
                _cleanup_expired_sessions(session_states, now, session_ttl_seconds)
                if requested_id in session_states:
                    self.session_id = requested_id
                else:
                    self.session_id = secrets.token_hex(24)
                    session_states[self.session_id] = new_state()
                    attributes = [f"pdf_workflow={self.session_id}", "Path=/", "HttpOnly", "SameSite=Lax"]
                    if secure_cookie:
                        attributes.append("Secure")
                    self.session_cookie = "; ".join(attributes)
                session_states[self.session_id]["last_access"] = now
                return session_states[self.session_id]

        def end_headers(self) -> None:
            if self.session_cookie:
                self.send_header("Set-Cookie", self.session_cookie)
            super().end_headers()

        def _send_bytes(self, data: bytes, content_type: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _processing_error(self, status_code: int, exc: Exception) -> None:
            error_id = secrets.token_hex(6)
            logging.getLogger(__name__).error(
                "Workflow processing failed: id=%s status=%s exception_type=%s",
                error_id, status_code, type(exc).__name__,
            )
            document = (
                f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Request could not be completed</title><style>{APP_STYLES}</style></head>'
                f'<body>{app_header("PDF Accessibility Checker and Remediator", "Request could not be completed")}'
                '<main id="main-content" class="container"><h2>Request could not be completed</h2>'
                '<p>Check the PDF and request settings, or retry later. Any previous verified download is unchanged.</p>'
                f'<p>Reference: {error_id}</p><a href="/report.html">Return to the report</a></main>{app_footer()}</body></html>'
            ).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(document)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(document)

        def _audit_upload(self, content_type: str, body: bytes) -> None:
            state = self._state()
            filename, pdf_bytes = _parse_pdf_upload(content_type, body)
            with tempfile.TemporaryDirectory() as directory:
                work_dir = Path(directory)
                source = work_dir / filename
                audit_json = work_dir / "audit.json"
                audit_html = work_dir / "audit.html"
                source.write_bytes(pdf_bytes)
                token = secrets.token_urlsafe(32)
                report = prepare_audit(
                    source, audit_json, audit_html, "/remediate", token, "/new",
                    ai_available=alt_text_service is not None,
                )
                document = audit_html.read_bytes()
                _delete_owned_output(state)
                state.update(
                    token=token,
                    source_name=filename,
                    source_bytes=pdf_bytes,
                    audit_html=document,
                    remediation=None,
                    remediation_html=None,
                    remediated_path=None,
                    owns_remediated_path=False,
                )
            print(f"Audit complete: score {report.score}/100")

        def _apply_remediation(self, allow_ai: bool = False) -> None:
            state = self._state()
            source_name = state["source_name"]
            source_bytes = state["source_bytes"]
            if not source_name or not source_bytes:
                raise ValueError("Upload a PDF before requesting remediation.")
            if allow_ai and alt_text_service is None:
                raise ValueError("AI alt-text remediation is not enabled on this host.")
            output = remediated_pdf_path or (
                REMEDIATION_REPORTS_DIR / f"{Path(source_name).stem}-{self.session_id[:8]}_remediated.pdf"
            ).resolve()
            output.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".workflow-", dir=output.parent) as directory:
                work_dir = Path(directory)
                source = work_dir / source_name
                candidate = work_dir / "output" / output.name
                remediation_html = work_dir / "remediation.html"
                source.write_bytes(source_bytes)
                report = apply_remediation(
                    source,
                    candidate,
                    remediation_html,
                    default_language,
                    "/remediated.pdf",
                    "/new",
                    alt_text_service=alt_text_service if allow_ai else None,
                    json_url="/remediation.json",
                    preview_url="/figure-preview",
                )
                document = remediation_html.read_bytes()
                candidate.replace(output)
            state["remediation_html"] = document
            state["remediation"] = report
            state["remediated_path"] = output
            state["owns_remediated_path"] = remediated_pdf_path is None

        def do_GET(self) -> None:
            route = urlparse(self.path).path
            try:
                if route == "/health":
                    self._send_bytes(b'{"status":"ok"}', "application/json; charset=utf-8")
                    return
                state = self._state()
                if route in {"/", "/report.html"}:
                    self._send_bytes(state["audit_html"] or UPLOAD_PAGE.encode("utf-8"), "text/html; charset=utf-8")
                elif route == "/new":
                    with state["operation_lock"]:
                        _delete_owned_output(state)
                        state.update(
                            token=secrets.token_urlsafe(32),
                            source_name=None,
                            source_bytes=None,
                            audit_html=None,
                            remediation=None,
                            remediation_html=None,
                            remediated_path=None,
                            owns_remediated_path=False,
                        )
                    self.send_response(303)
                    self.send_header("Location", "/")
                    self.end_headers()
                elif route == "/remediation-report" and state["remediation"] is not None:
                    self._send_bytes(state["remediation_html"], "text/html; charset=utf-8")
                elif route == "/remediation.json" and state["remediation"] is not None:
                    self._send_bytes(json.dumps(asdict(state["remediation"])).encode("utf-8"), "application/json; charset=utf-8")
                elif route == "/figure-preview" and state["remediation"] is not None and state["source_bytes"]:
                    index = int(parse_qs(urlparse(self.path).query).get("index", ["-1"])[0])
                    allowed = {item.get("figure_index") for item in state["remediation"].ai_items}
                    reader = PdfReader(BytesIO(state["source_bytes"]))
                    targets, _ = figure_image_targets(reader, include_described=True)
                    target = next((item for item in targets if item.figure_index == index and index in allowed), None)
                    if target is None:
                        self.send_error(404)
                        return
                    with Image.open(BytesIO(figure_image_png(reader, target))) as image:
                        image.thumbnail((240, 240))
                        preview = BytesIO()
                        image.save(preview, format="PNG")
                    self._send_bytes(preview.getvalue(), "image/png")
                elif route == "/remediated.pdf" and state["remediation"] is not None:
                    output = state["remediated_path"]
                    data = output.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Content-Disposition", _attachment_header(output.name))
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self.send_error(404)
            except OSError as exc:
                self._processing_error(500, exc)
            except ValueError as exc:
                self._processing_error(400, exc)

        def do_POST(self) -> None:
            route = urlparse(self.path).path
            if route not in {"/upload-pdf", "/remediate", "/api/remediate"}:
                self.send_error(404)
                return
            unauthorized = route == "/api/remediate" and not _valid_api_key(
                os.getenv("REMEDIATOR_API_KEY", ""),
                self.headers.get("X-Remediator-Key", ""),
            )
            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_error(400, "Invalid content length")
                return
            try:
                # A zero-byte retention limit drains unauthorized bodies without storing them.
                body = _read_limited_body(
                    self.rfile,
                    content_length,
                    0 if unauthorized else MAX_PDF_BYTES + MULTIPART_OVERHEAD_BYTES,
                )
            except PdfInputError as exc:
                if unauthorized:
                    self.send_error(401, "Invalid remediation API key")
                else:
                    self.send_error(exc.status_code, str(exc))
                return
            if route == "/api/remediate":
                try:
                    pdf_name, pdf_bytes = _parse_pdf_upload(self.headers.get("Content-Type", ""), body)
                    allow_ai = _parse_ai_consent(self.headers.get("X-Remediator-Allow-AI"))
                    output_name, output_bytes = remediate_api_payload(pdf_name, pdf_bytes, default_language, allow_ai=allow_ai)
                except PdfInputError as exc:
                    self.send_error(exc.status_code, str(exc))
                    return
                except LlmServiceError as exc:
                    self._processing_error(exc.status_code, exc)
                    return
                except ValueError as exc:
                    self._processing_error(400, exc)
                    return
                except Exception as exc:
                    self._processing_error(500, exc)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", _attachment_header(output_name))
                self.send_header("Content-Length", str(len(output_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(output_bytes)
                return
            try:
                state = self._state()
                if route == "/upload-pdf":
                    with state["operation_lock"]:
                        state["busy"] = True
                        try:
                            self._audit_upload(self.headers.get("Content-Type", ""), body)
                        finally:
                            state["busy"] = False
                            state["last_access"] = time.monotonic()
                    self.send_response(303)
                    self.send_header("Location", "/report.html")
                    self.end_headers()
                    return
                if state["source_bytes"] is None:
                    raise ValueError("Upload a PDF before requesting remediation.")
                form = parse_qs(body.decode("utf-8", errors="replace"))
                submitted = form.get("token", [""])[0]
                allow_ai = _parse_ai_consent(form.get("allow_ai", [None])[0])
            except PdfInputError as exc:
                self.send_error(exc.status_code, str(exc))
                return
            except ValueError as exc:
                self.send_error(400, str(exc))
                return
            except OSError as exc:
                self._processing_error(500, exc)
                return
            if not secrets.compare_digest(submitted, state["token"]):
                self.send_error(403, "Invalid remediation request")
                return
            try:
                with state["operation_lock"]:
                    if not secrets.compare_digest(submitted, state["token"]):
                        self.send_error(403, "Invalid remediation request")
                        return
                    state["busy"] = True
                    try:
                        self._apply_remediation(allow_ai)
                    finally:
                        state["busy"] = False
                        state["last_access"] = time.monotonic()
            except LlmServiceError as exc:
                self._processing_error(exc.status_code, exc)
                return
            except ValueError as exc:
                self._processing_error(400, exc)
                return
            except Exception as exc:
                self._processing_error(500, exc)
                return
            self.send_response(303)
            self.send_header("Location", "/remediation-report")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            print(f"Workflow server: {format % args}")

    server = ThreadingHTTPServer((host, port), WorkflowHandler)
    browser_host = "127.0.0.1" if host == "0.0.0.0" else host
    url = f"http://{browser_host}:{server.server_port}/"
    print(f"PDF upload: {url}")
    print("Source bytes remain in active-session memory. Temporary source files are removed after processing.")
    print("Keep this terminal running while using the report. Press Ctrl+C to stop.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nWorkflow server stopped.")
    finally:
        server.server_close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Open a browser to upload, audit, and remediate a PDF.")
    parser.add_argument("--remediated-output", help="Remediated PDF output path; defaults under reports/remediated")
    parser.add_argument("--language", default="en-US", help="Default language used when the audit reports none")
    parser.add_argument("--no-open", action="store_true", help="Do not open the upload page in a browser")
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    remediated_output = (
        Path(args.remediated_output).expanduser().resolve()
        if args.remediated_output
        else None
    )
    try:
        serve_workflow(remediated_output, args.language, not args.no_open)
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"Unable to complete PDF workflow: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
