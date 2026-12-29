from __future__ import annotations

from copy import deepcopy
from http.cookiejar import CookieJar
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import threading
from typing import Any
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, BooleanObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject

from pdf_accessibility_audit import audit_pdf
from pdf_accessibility_figures import figure_elements
from pdf_accessibility_llm import AltTextResult, AltTextService, LlmServiceError
from pdf_accessibility_remediator import remediate_pdf
import pdf_accessibility_workflow as workflow
from test_pdf_accessibility_remediator import _mixed_content_writer


def _figure_writer(count: int = 1, *, size: tuple[int, int] = (128, 128), uniform: bool = False) -> PdfWriter:
    writer = _mixed_content_writer()
    page = writer.pages[0]
    page.mediabox.upper_right = (max(72, count * 24), 72)
    root = writer._root_object
    structure = DictionaryObject({NameObject("/Type"): NameObject("/StructTreeRoot")})
    structure_ref = writer._add_object(structure)
    figures = []
    paints = []
    images = DictionaryObject()
    for index in range(count):
        image = DecodedStreamObject()
        image.set_data(bytes([index % 256]) * (size[0] * size[1]) if uniform else bytes([0, 255]) * ((size[0] * size[1] + 1) // 2))
        image.update({
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(size[0]),
            NameObject("/Height"): NumberObject(size[1]),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        })
        images[NameObject(f"/Im{index}")] = writer._add_object(image)
        element = DictionaryObject({
            NameObject("/Type"): NameObject("/StructElem"),
            NameObject("/S"): NameObject("/Figure"),
            NameObject("/P"): structure_ref,
            NameObject("/Pg"): page.indirect_reference,
            NameObject("/K"): NumberObject(index),
        })
        figures.append(writer._add_object(element))
        scale_x, scale_y = 20 * size[0] / max(size), 20 * size[1] / max(size)
        paints.append(f"/Figure <</MCID {index}>> BDC q {scale_x:g} 0 0 {scale_y:g} {index * 24} 8 cm /Im{index} Do Q EMC")
    paragraph = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/StructElem"),
        NameObject("/S"): NameObject("/P"),
        NameObject("/P"): structure_ref,
        NameObject("/Pg"): page.indirect_reference,
        NameObject("/K"): NumberObject(count),
    }))
    elements = ArrayObject([*figures, paragraph])
    structure[NameObject("/K")] = elements
    structure[NameObject("/ParentTree")] = writer._add_object(DictionaryObject({
        NameObject("/Nums"): ArrayObject([NumberObject(0), ArrayObject(elements)]),
    }))
    resources = page["/Resources"]
    assert isinstance(resources, DictionaryObject)
    resources[NameObject("/XObject")] = images
    page[NameObject("/StructParents")] = NumberObject(0)
    page[NameObject("/Tabs")] = NameObject("/S")
    content = DecodedStreamObject()
    content.set_data((
        f"/P <</MCID {count}>> BDC BT /F1 12 Tf 8 56 Td "
        "(The building entrance access map describes accessible routes for residents visiting the permit office.) Tj ET EMC\n"
        + "\n".join(paints)
    ).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    root[NameObject("/StructTreeRoot")] = structure_ref
    root[NameObject("/MarkInfo")] = DictionaryObject({NameObject("/Marked"): BooleanObject(True)})
    root[NameObject("/Lang")] = TextStringObject("en-US")
    root[NameObject("/ViewerPreferences")] = DictionaryObject({NameObject("/DisplayDocTitle"): BooleanObject(True)})
    writer.add_metadata({"/Title": "Building entrance access map"})
    return writer


class _FakeAltService(AltTextService):
    def __init__(self, descriptions: list[str | None] | None = None) -> None:
        self.descriptions = descriptions or ["A ramp leads to the accessible building entrance."]
        self.calls = 0
        self.fail_generation = False
        self.fail_provenance = False
        self.records: list[dict[str, Any]] = []

    def describe(self, image_png: bytes, context: str, language: str = "en") -> AltTextResult:
        if self.fail_generation:
            raise LlmServiceError("The AI service is temporarily unavailable.")
        value = self.descriptions[min(self.calls, len(self.descriptions) - 1)]
        self.calls += 1
        return AltTextResult(value, "Generated." if value else "The image cannot be described reliably.", {
            "model_version": "test-version", "prompt_version": "test-prompt", "cache_hit": False,
        })

    def record_run(self, source_sha256: str, output_sha256: str, items: list[dict[str, Any]]) -> str:
        if self.fail_provenance:
            raise LlmServiceError("AI provenance could not be stored.")
        self.records.append(deepcopy({"source": source_sha256, "output": output_sha256, "items": items}))
        return "synthetic-run"


class FigureAltRemediationTests(unittest.TestCase):
    def test_ai_rejects_cropped_or_transformed_rasters_before_generation(self) -> None:
        for case in ("cropped", "mirrored", "rotated", "distorted", "graphics-state", "layered-image", "layered-scope", "stencil", "translated-outside", "translated-inside"):
            with self.subTest(case=case), TemporaryDirectory() as folder:
                writer = _figure_writer()
                page = writer.pages[0]
                content = page.get_contents()
                assert content is not None
                data = content.get_data()
                if case == "cropped":
                    page.cropbox.lower_left = (10, 0)
                elif case == "rotated":
                    page.rotate(90)
                elif case == "mirrored":
                    data = data.replace(b"20 0 0 20 0 8 cm", b"-20 0 0 20 20 8 cm")
                elif case == "distorted":
                    data = data.replace(b"20 0 0 20 0 8 cm", b"20 0 0 10 0 8 cm")
                elif case == "graphics-state":
                    resources = page["/Resources"]
                    assert isinstance(resources, DictionaryObject)
                    resources[NameObject("/ExtGState")] = DictionaryObject({
                        NameObject("/Invisible"): DictionaryObject({NameObject("/ca"): NumberObject(0)}),
                    })
                    data = b"q /Invisible gs\n" + data + b"\nQ"
                elif case in {"layered-image", "layered-scope", "stencil"}:
                    resources = page["/Resources"]
                    assert isinstance(resources, DictionaryObject)
                    images = resources["/XObject"]
                    assert isinstance(images, DictionaryObject)
                    image = images["/Im0"]
                    assert isinstance(image, DictionaryObject)
                    if case == "stencil":
                        image[NameObject("/ImageMask")] = BooleanObject(True)
                        image[NameObject("/BitsPerComponent")] = NumberObject(1)
                        del image["/ColorSpace"]
                    else:
                        layer = writer._add_object(DictionaryObject({
                            NameObject("/Type"): NameObject("/OCG"),
                            NameObject("/Name"): TextStringObject("Hidden illustration"),
                        }))
                        writer._root_object[NameObject("/OCProperties")] = DictionaryObject({
                            NameObject("/OCGs"): ArrayObject([layer]),
                            NameObject("/D"): DictionaryObject({NameObject("/OFF"): ArrayObject([layer])}),
                        })
                        if case == "layered-image":
                            image[NameObject("/OC")] = layer
                        else:
                            resources[NameObject("/Properties")] = DictionaryObject({NameObject("/Hidden"): layer})
                            data = b"/OC /Hidden BDC\n" + data + b"\nEMC"
                else:
                    offset = 60 if case == "translated-outside" else 5
                    data = f"q 1 0 0 1 {offset} 0 cm\n".encode("ascii") + data + b"\nQ"
                content.set_data(data)
                page.replace_contents(content)
                source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
                writer.write(source)
                service = _FakeAltService()
                result = remediate_pdf(source, output, alt_text_service=service)
                if case == "translated-inside":
                    self.assertEqual(service.calls, 1)
                    self.assertEqual(result.ai_items[0]["status"], "applied")
                else:
                    self.assertEqual(service.calls, 0)
                    self.assertTrue(result.ai_items)
                    self.assertTrue(all(item["status"] == "unresolved" for item in result.ai_items))

    def test_ai_writes_only_bound_figure_alt_and_repeating_preserves_bytes(self) -> None:
        with TemporaryDirectory() as folder:
            source, output, second = [Path(folder) / name for name in ("source.pdf", "output.pdf", "second.pdf")]
            _figure_writer().write(source)
            source_bytes = source.read_bytes()
            service = _FakeAltService()
            first = remediate_pdf(source, output, alt_text_service=service)
            self.assertEqual(source.read_bytes(), source_bytes)
            self.assertEqual(figure_elements(PdfReader(output))[0]["/Alt"], service.descriptions[0])
            self.assertEqual(next(f.status for f in first.after_audit.findings if f.check_id == "ACR-ALT-001"), "pass")
            self.assertEqual(first.actions[-1].action_id, "generate-figure-alt-text")
            self.assertEqual(first.actions[-1].result, "applied_accuracy_unverified")
            self.assertEqual(next(w.completion for w in first.wcag_results if w.criterion == "1.1.1"), "generated_applied")
            self.assertEqual(first.ai_run_id, "synthetic-run")
            self.assertEqual(first.ai_items[0]["status"], "applied")
            self.assertEqual(service.records[0]["items"][0]["status"], "verified_candidate")
            self.assertEqual(first.after_audit.evidence["extracted_text_sha256"], audit_pdf(source).evidence["extracted_text_sha256"])
            again = remediate_pdf(output, second, alt_text_service=service)
            self.assertEqual(output.read_bytes(), second.read_bytes())
            self.assertEqual(service.calls, 1)
            self.assertFalse(again.actions)

    def test_ambiguous_missing_parent_tree_and_partially_tagged_images_are_unresolved(self) -> None:
        with TemporaryDirectory() as folder:
            for kind in ("missing_parent_tree", "duplicate_owner", "unmarked_image", "artifact", "already_described"):
                with self.subTest(kind=kind):
                    writer = _figure_writer()
                    root = writer._root_object
                    structure = root["/StructTreeRoot"]
                    assert isinstance(structure, DictionaryObject)
                    kids = structure["/K"]
                    assert isinstance(kids, ArrayObject)
                    figure = kids[0].get_object()
                    assert isinstance(figure, DictionaryObject)
                    if kind == "missing_parent_tree":
                        del structure["/ParentTree"]
                    elif kind == "duplicate_owner":
                        extra = DictionaryObject(figure)
                        kids.append(writer._add_object(extra))
                    elif kind == "already_described":
                        figure[NameObject("/Alt")] = TextStringObject("A marked accessible entrance beside the permit office.")
                    else:
                        content = writer.pages[0].get_contents()
                        assert content is not None
                        payload = content.get_data()
                        if kind == "unmarked_image":
                            payload += b"\nq 20 0 0 20 36 8 cm /Im0 Do Q"
                        else:
                            payload = payload.replace(b"/Im0 Do", b"/Artifact BMC /Im0 Do EMC")
                        content.set_data(payload)
                        writer.pages[0].replace_contents(content)
                    source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
                    writer.write(source)
                    service = _FakeAltService()
                    result = remediate_pdf(source, output, alt_text_service=service)
                    self.assertEqual(service.calls, int(kind == "unmarked_image"))
                    if kind == "unmarked_image":
                        self.assertEqual(next(w.status for w in result.after_audit.wcag_results if w.criterion == "1.1.1"), "fail")
                    else:
                        self.assertEqual(output.read_bytes(), source.read_bytes())
                        self.assertFalse(result.actions)
                    if kind != "already_described":
                        self.assertTrue(result.ai_items)

    def test_valid_mcr_reference_and_partial_model_abstention_are_reported_truthfully(self) -> None:
        with TemporaryDirectory() as folder:
            source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
            writer = _figure_writer(2)
            structure = writer._root_object["/StructTreeRoot"]
            assert isinstance(structure, DictionaryObject)
            kids = structure["/K"]
            assert isinstance(kids, ArrayObject)
            figure = kids[0].get_object()
            assert isinstance(figure, DictionaryObject)
            figure[NameObject("/K")] = DictionaryObject({
                NameObject("/Type"): NameObject("/MCR"),
                NameObject("/Pg"): writer.pages[0].indirect_reference,
                NameObject("/MCID"): NumberObject(0),
            })
            writer.write(source)
            service = _FakeAltService(["A ramp reaches the entrance.", None])
            report = remediate_pdf(source, output, alt_text_service=service)
            self.assertEqual(len(report.actions), 1)
            self.assertEqual(report.actions[0].result, "applied_accuracy_unverified")
            self.assertEqual(next(f.status for f in report.after_audit.findings if f.check_id == "ACR-ALT-001"), "fail")
            self.assertEqual(report.ai_items[1]["status"], "abstained")

    def test_limits_and_generation_or_provenance_failure_never_publish_output(self) -> None:
        with TemporaryDirectory() as folder:
            source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
            for kind in ("generation", "provenance"):
                with self.subTest(kind=kind):
                    _figure_writer().write(source)
                    output.write_bytes(b"previous verified output")
                    service = _FakeAltService()
                    service.fail_generation = kind == "generation"
                    service.fail_provenance = kind == "provenance"
                    with self.assertRaises((ValueError, LlmServiceError)):
                        remediate_pdf(source, output, alt_text_service=service)
                    self.assertEqual(output.read_bytes(), b"previous verified output")

    def test_image_guards_skip_generation_and_preserve_unresolved_results(self) -> None:
        for size in ((800, 8), (600, 600), (24, 24), (1, 1), (6, 400)):
            with self.subTest(size=size), TemporaryDirectory() as folder:
                source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
                _figure_writer(size=size, uniform=True).write(source)
                service = _FakeAltService()
                report = remediate_pdf(source, output, alt_text_service=service)
                self.assertEqual(service.calls, 0)
                self.assertEqual(output.read_bytes(), source.read_bytes())
                self.assertIn("visual content", report.ai_items[0]["reason"])
                self.assertEqual(next(w.after_status for w in report.wcag_results if w.criterion == "1.1.1"), "fail")

    def test_page_sized_scan_with_small_text_needs_ocr_and_is_not_described(self) -> None:
        with TemporaryDirectory() as folder:
            source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
            writer = _figure_writer(size=(1000, 1000))
            page = writer.pages[0]
            content = page.get_contents()
            assert content is not None
            content.set_data(content.get_data().replace(b"20 0 0 20 0 8 cm", b"70 0 0 70 0 0 cm"))
            page.replace_contents(content)
            writer.write(source)
            service = _FakeAltService()
            report = remediate_pdf(source, output, alt_text_service=service)
            self.assertEqual(service.calls, 0)
            self.assertIn("needs OCR", report.ai_items[0]["reason"])
            for criterion in ("1.1.1", "1.4.5"):
                self.assertEqual(next(w.after_status for w in report.wcag_results if w.criterion == criterion), "fail")

    def test_limit_applies_first_eight_and_leaves_ninth_failed(self) -> None:
        with TemporaryDirectory() as folder:
            source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
            _figure_writer(9).write(source)
            service = _FakeAltService()
            report = remediate_pdf(source, output, alt_text_service=service)
            self.assertEqual(service.calls, 8)
            self.assertEqual([i["status"] for i in report.ai_items], ["applied"] * 8 + ["unresolved"])
            self.assertEqual(next(w.after_status for w in report.wcag_results if w.criterion == "1.1.1"), "fail")
            self.assertFalse(figure_elements(PdfReader(output))[-1].get("/Alt"))

    def test_resolved_language_and_recoverable_provider_failure_keep_deterministic_repairs(self) -> None:
        for declaration in (None, "en-US", "es-MX"):
            with self.subTest(declaration=declaration), TemporaryDirectory() as folder:
                source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
                writer = _figure_writer()
                if declaration is None:
                    del writer._root_object["/Lang"]
                else:
                    writer._root_object[NameObject("/Lang")] = TextStringObject(declaration)
                page = writer.pages[0]
                content = page.get_contents()
                assert content is not None
                content.set_data(content.get_data().replace(
                    b"The building entrance access map describes accessible routes for residents visiting the permit office.",
                    b"Los residentes pueden solicitar permisos para construir viviendas y consultar los requisitos de accesibilidad del edificio. " * 4,
                ))
                page.replace_contents(content)
                writer.write(source)
                service = _FakeAltService()
                with patch.object(service, "describe", wraps=service.describe) as describe:
                    report = remediate_pdf(source, output, alt_text_service=service)
                self.assertEqual(describe.call_args.args[2], "es-MX" if declaration == "es-MX" else "es")
                with patch.object(service, "describe", side_effect=LlmServiceError(
                    "synthetic private detail", reason_code="provider_unavailable", stop_generation=True,
                )):
                    report = remediate_pdf(source, output, alt_text_service=service)
                self.assertEqual(report.ai_items[0]["status"], "failed")
                self.assertEqual(report.ai_items[0]["reason_code"], "provider_unavailable")
                self.assertNotIn("synthetic private detail", json.dumps(report.ai_items))
                self.assertEqual(next(w.after_status for w in report.wcag_results if w.criterion == "1.1.1"), "fail")
                self.assertEqual(next(w.after_status for w in report.wcag_results if w.criterion == "3.1.1"), "pass")

    def test_figure_local_rejection_does_not_depend_on_figure_order(self) -> None:
        with TemporaryDirectory() as folder:
            source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
            _figure_writer(2).write(source)
            for bad_index in (0, 1):
                with self.subTest(bad_index=bad_index):
                    service = _FakeAltService()
                    accepted = service.describe(b"", "")
                    rejected = LlmServiceError(
                        "Unpublished response detail", reason_code="validation_rejected",
                        validation_rule="unverified_number",
                    )
                    responses: list[AltTextResult | LlmServiceError] = [accepted, accepted]
                    responses[bad_index] = rejected
                    with patch.object(service, "describe", side_effect=responses) as describe:
                        report = remediate_pdf(source, output, alt_text_service=service)
                    self.assertEqual(describe.call_count, 2)
                    failed = report.ai_items[bad_index]
                    self.assertEqual(failed["reason_code"], "validation_rejected")
                    self.assertEqual(failed["validation_rule"], "unverified_number")
                    self.assertNotIn("Unpublished response detail", failed["reason"])
                    self.assertGreaterEqual(failed["elapsed_ms"], 0)
                    self.assertEqual(report.ai_items[1 - bad_index]["status"], "applied")
                    self.assertEqual(next(w.after_status for w in report.wcag_results if w.criterion == "1.1.1"), "fail")
                    figures = figure_elements(PdfReader(output))
                    self.assertFalse(figures[bad_index].get("/Alt"))
                    self.assertTrue(figures[1 - bad_index].get("/Alt"))

    def test_shared_budget_exhaustion_marks_later_figures_skipped(self) -> None:
        with TemporaryDirectory() as folder:
            source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
            _figure_writer(2).write(source)
            service = _FakeAltService()
            exception = LlmServiceError(
                "Budget exhausted", 429, reason_code="budget_exhausted", stop_generation=True,
            )
            with patch.object(service, "describe", side_effect=exception) as describe:
                report = remediate_pdf(source, output, alt_text_service=service)
            describe.assert_called_once()
            self.assertEqual(report.ai_items[0]["reason_code"], "budget_exhausted")
            self.assertEqual(report.ai_items[1]["status"], "unresolved")
            self.assertEqual(report.ai_items[1]["reason_code"], "skipped_after_failure")
            self.assertEqual(report.ai_items[1]["blocked_by"], "budget_exhausted")

    def test_browser_and_api_ai_require_opt_in_and_failures_preserve_download(self) -> None:
        service = _FakeAltService()
        ready = threading.Event()
        servers: list[ThreadingHTTPServer] = []

        def capture(address, handler):
            server = ThreadingHTTPServer(address, handler)
            servers.append(server)
            ready.set()
            return server

        with TemporaryDirectory() as folder, patch.dict(os.environ, {
            "WORKFLOW_HOST": "127.0.0.1", "PORT": "0", "REMEDIATOR_API_KEY": "synthetic-api-key",
        }), patch.object(
            workflow, "REMEDIATION_REPORTS_DIR", Path(folder)
        ), patch.object(workflow, "ThreadingHTTPServer", side_effect=capture), patch.object(
            workflow.AltTextService, "from_environment", return_value=service
        ):
            thread = threading.Thread(target=workflow.serve_workflow, args=(None, "en-US", False), daemon=True)
            thread.start()
            self.assertTrue(ready.wait(5))
            base = f"http://127.0.0.1:{servers[0].server_port}"
            client = build_opener(HTTPCookieProcessor(CookieJar()))
            try:
                stream = BytesIO()
                writer = _figure_writer()
                del writer._root_object["/Lang"]
                writer.write(stream)
                body = b'--figure-test\r\nContent-Disposition: form-data; name="pdf"; filename="synthetic.pdf"\r\nContent-Type: application/pdf\r\n\r\n' + stream.getvalue() + b"\r\n--figure-test--\r\n"
                with client.open(Request(base + "/upload-pdf", data=body, headers={"Content-Type": "multipart/form-data; boundary=figure-test"}), timeout=15) as response:
                    document = response.read().decode()
                token = re.search(r'name="token" value="([^"]+)"', document)
                assert token is not None
                self.assertIn('name="allow_ai"', document)
                for consent in (False, True):
                    form = {"token": token.group(1)}
                    if consent:
                        form["allow_ai"] = "true"
                    with client.open(Request(base + "/remediate", data=urlencode(form).encode()), timeout=20) as response:
                        response.read()
                    self.assertEqual(service.calls, int(consent))
                with client.open(base + "/remediation.json", timeout=10) as response:
                    report = json.load(response)
                self.assertTrue(report["ai_requested"])
                self.assertEqual(report["ai_run_id"], "synthetic-run")
                with client.open(base + "/remediation-report", timeout=10) as response:
                    html = response.read().decode()
                self.assertIn("Generated and applied; accuracy not verified", html)
                self.assertIn('/figure-preview?index=0', html)
                with client.open(base + "/figure-preview?index=0", timeout=10) as response:
                    self.assertEqual(response.headers["Content-Type"], "image/png")
                    self.assertTrue(response.read().startswith(b"\x89PNG"))
                other_session = build_opener(HTTPCookieProcessor(CookieJar()))
                with self.assertRaises(HTTPError) as private_preview:
                    other_session.open(base + "/figure-preview?index=0", timeout=10)
                self.assertEqual(private_preview.exception.code, 404)
                private_preview.exception.close()
                for consent in (False, True):
                    headers = {
                        "Content-Type": "multipart/form-data; boundary=figure-test",
                        "X-Remediator-Key": "synthetic-api-key",
                        "X-Remediator-Allow-AI": str(consent).lower(),
                    }
                    with client.open(Request(base + "/api/remediate", data=body, headers=headers), timeout=20) as response:
                        api_output = PdfReader(BytesIO(response.read()))
                    self.assertEqual(service.calls, 1 + int(consent))
                    self.assertEqual(bool(figure_elements(api_output)[0].get("/Alt")), consent)
                invalid_headers = {**headers, "X-Remediator-Allow-AI": "yes"}
                with self.assertRaises(HTTPError) as invalid:
                    client.open(Request(base + "/api/remediate", data=body, headers=invalid_headers), timeout=20)
                self.assertEqual(invalid.exception.code, 400)
                invalid.exception.close()
                self.assertEqual(service.calls, 2)
                with patch.object(workflow, "_AI_REQUEST_SLOTS") as slots:
                    slots.acquire.return_value = False
                    with self.assertRaises(HTTPError) as busy:
                        client.open(Request(base + "/remediate", data=urlencode({"token": token.group(1), "allow_ai": "true"}).encode()), timeout=20)
                    self.assertEqual(busy.exception.code, 429)
                    busy.exception.close()
                    with self.assertRaises(HTTPError) as api_busy:
                        client.open(Request(base + "/api/remediate", data=body, headers=headers), timeout=20)
                    self.assertEqual(api_busy.exception.code, 429)
                    api_busy.exception.close()
                    slots.release.assert_not_called()
                rejection = LlmServiceError("Private filter detail", reason_code="provider_rejected")
                with patch.object(service, "describe", side_effect=rejection):
                    with client.open(Request(base + "/remediate", data=urlencode({"token": token.group(1), "allow_ai": "true"}).encode()), timeout=20) as response:
                        self.assertEqual(response.status, 200)
                        recovery_html = response.read().decode()
                    self.assertIn("The AI provider declined this Figure", recovery_html)
                    self.assertNotIn("Private filter detail", recovery_html)
                    with client.open(base + "/remediation.json", timeout=10) as response:
                        recovered = json.load(response)
                    self.assertEqual(recovered["ai_items"][0]["reason_code"], "provider_rejected")
                    self.assertEqual([a["action_id"] for a in recovered["actions"]], ["set-document-language"])
                    with client.open(base + "/remediated.pdf", timeout=10) as response:
                        previous = response.read()
                    self.assertTrue(PdfReader(BytesIO(previous)).root_object.get("/Lang"))
                    with client.open(Request(base + "/api/remediate", data=body, headers=headers), timeout=20) as response:
                        self.assertEqual(response.read(), previous)
                service.fail_provenance = True
                with self.assertRaises(HTTPError) as failed:
                    client.open(Request(base + "/remediate", data=urlencode({"token": token.group(1), "allow_ai": "true"}).encode()), timeout=20)
                self.assertEqual(failed.exception.code, 502)
                failure_html = failed.exception.read().decode()
                self.assertIn("Reference:", failure_html)
                self.assertNotIn("temporarily unavailable", failure_html)
                failed.exception.close()
                with client.open(base + "/remediated.pdf", timeout=10) as response:
                    self.assertEqual(response.read(), previous)
            finally:
                with client.open(base + "/new", timeout=10) as response:
                    response.read()
                servers[0].shutdown()
                thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertFalse(list(Path(folder).glob("*.pdf")))


if __name__ == "__main__":
    unittest.main()
