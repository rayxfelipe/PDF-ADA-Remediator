from io import BufferedIOBase, BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

import corpus_regression
import pdf_accessibility_remediator as remediator
import pdf_accessibility_workflow as workflow
from corpus_regression import run_corpus
from dataclasses import replace
import hashlib
import sys
from pdf_accessibility_audit import (
    ACROBAT_RULE_IDS,
    WEIGHTS,
    PdfInputError,
    Finding,
    _catalog,
    _detect_document_language,
    audit_pdf,
    is_meaningful_title,
    read_json,
    write_html,
    write_json,
)
from pdf_accessibility_policy import WCAG_21_AA_CRITERIA, build_wcag_results
from pdf_accessibility_remediator import remediate_pdf, write_remediation_html
from pdf_accessibility_workflow import (
    UPLOAD_PAGE,
    _attachment_header,
    _cleanup_expired_sessions,
    _parse_pdf_upload,
    _read_limited_body,
    _valid_api_key,
    remediate_api_payload,
    serve_workflow,
)


def _image_only_writer() -> PdfWriter:
    writer = PdfWriter()
    page = writer.add_blank_page(width=72, height=72)
    image = DecodedStreamObject()
    image.set_data(b"\x00")
    image.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(1),
        NameObject("/Height"): NumberObject(1),
        NameObject("/ColorSpace"): NameObject("/DeviceGray"),
        NameObject("/BitsPerComponent"): NumberObject(8),
    })
    image_ref = writer._add_object(image)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): image_ref}),
    })
    content = DecodedStreamObject()
    content.set_data(b"q 72 0 0 72 0 0 cm /Im0 Do Q")
    page[NameObject("/Contents")] = writer._add_object(content)
    return writer


def _mixed_content_writer() -> PdfWriter:
    writer = _image_only_writer()
    page = writer.pages[0]
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    resources = page["/Resources"]
    assert isinstance(resources, DictionaryObject)
    resources[NameObject("/Font")] = DictionaryObject({
        NameObject("/F1"): writer._add_object(font),
    })
    content = DecodedStreamObject()
    content.set_data(
        b"0 0 72 72 re S "
        b"BT /F1 12 Tf 8 56 Td (Accessible text) Tj ET "
        b"q 20 0 0 20 8 8 cm /Im0 Do Q"
    )
    page[NameObject("/Contents")] = writer._add_object(content)
    return writer


def _text_writer(text: str, language: str | None = None) -> PdfWriter:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    content = DecodedStreamObject()
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content.set_data(f"BT /F1 12 Tf 36 720 Td ({escaped}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    if language:
        writer._root_object[NameObject("/Lang")] = TextStringObject(language)
    return writer


def _form_writer(
    tooltip: str | None,
    inherited: bool = False,
    mapping_name: str | None = None,
    contents: str | None = None,
) -> PdfWriter:
    writer = _mixed_content_writer()
    page = writer.pages[0]
    widget = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/FT"): NameObject("/Tx"),
        NameObject("/T"): TextStringObject("account_number"),
        NameObject("/Rect"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(40), NumberObject(12)]),
    })
    widget_ref = writer._add_object(widget)
    field_ref = widget_ref
    if inherited:
        parent = DictionaryObject({
            NameObject("/FT"): NameObject("/Tx"),
            NameObject("/T"): TextStringObject("account_number"),
            NameObject("/Kids"): ArrayObject([widget_ref]),
        })
        if tooltip is not None:
            parent[NameObject("/TU")] = TextStringObject(tooltip)
        if mapping_name is not None:
            parent[NameObject("/TM")] = TextStringObject(mapping_name)
        parent_ref = writer._add_object(parent)
        widget[NameObject("/Parent")] = parent_ref
        field_ref = parent_ref
    elif tooltip is not None:
        widget[NameObject("/TU")] = TextStringObject(tooltip)
    if not inherited and mapping_name is not None:
        widget[NameObject("/TM")] = TextStringObject(mapping_name)
    if contents is not None:
        widget[NameObject("/Contents")] = TextStringObject(contents)
    page[NameObject("/Annots")] = ArrayObject([widget_ref])
    writer._root_object[NameObject("/AcroForm")] = DictionaryObject({
        NameObject("/Fields"): ArrayObject([field_ref]),
    })
    return writer


def _structured_writer(
    marked: bool,
    structure_language: str | None = None,
    focusable: bool = False,
    tagged_content: bool = True,
) -> PdfWriter:
    writer = _mixed_content_writer()
    if focusable:
        link = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Rect"): ArrayObject([
                NumberObject(0),
                NumberObject(0),
                NumberObject(40),
                NumberObject(12),
            ]),
            NameObject("/Contents"): TextStringObject("Permit instructions"),
        })
        writer.pages[0][NameObject("/Annots")] = ArrayObject([
            writer._add_object(link),
        ])
    element = DictionaryObject({
        NameObject("/Type"): NameObject("/StructElem"),
        NameObject("/S"): NameObject("/P"),
        NameObject("/Pg"): writer.pages[0].indirect_reference,
        NameObject("/K"): NumberObject(0),
    })
    if structure_language is not None:
        element[NameObject("/Lang")] = TextStringObject(structure_language)
    element_ref = writer._add_object(element)
    writer._root_object[NameObject("/MarkInfo")] = DictionaryObject({
        NameObject("/Marked"): BooleanObject(marked),
    })
    writer._root_object[NameObject("/StructTreeRoot")] = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/StructTreeRoot"),
        NameObject("/ParentTree"): writer._add_object(DictionaryObject()),
        NameObject("/K"): element_ref,
    }))
    if tagged_content:
        content = writer.pages[0].get_contents()
        assert content is not None
        content.set_data(b"/P <</MCID 0>> BDC\n" + content.get_data() + b"\nEMC")
        writer.pages[0].replace_contents(content)
    return writer


class _GeneratedSlowStream(BufferedIOBase):
    def __init__(self, size: int, chunk_size: int = 4096) -> None:
        self.size = size
        self.chunk_size = chunk_size
        self.position = 0
        self.max_requested = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> bytes:
        requested_size = -1 if size is None else size
        self.max_requested = max(self.max_requested, requested_size)
        if self.position >= self.size:
            return b""
        requested = self.size - self.position if requested_size < 0 else requested_size
        length = min(requested, self.chunk_size, self.size - self.position)
        self.position += length
        return b"x" * length


class AccessibilityRemediationTests(unittest.TestCase):
    def test_painted_image_inventory_handles_forms_inline_artifacts_and_unused_resources(self) -> None:
        with TemporaryDirectory() as folder:
            for kind in ("nested", "repeated", "nested_artifact", "inline", "artifact", "unused"):
                with self.subTest(kind=kind):
                    writer = _image_only_writer()
                    page = writer.pages[0]
                    original_content = page.get_contents()
                    assert original_content is not None
                    content = DecodedStreamObject()
                    if kind in {"nested", "repeated", "nested_artifact"}:
                        form = DecodedStreamObject()
                        form.set_data(original_content.get_data())
                        form.update({
                            NameObject("/Type"): NameObject("/XObject"),
                            NameObject("/Subtype"): NameObject("/Form"),
                            NameObject("/BBox"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(72), NumberObject(72)]),
                            NameObject("/Resources"): page["/Resources"],
                        })
                        page[NameObject("/Resources")] = DictionaryObject({
                            NameObject("/XObject"): DictionaryObject({NameObject("/Fm0"): writer._add_object(form)}),
                        })
                        content.set_data(
                            b"/Fm0 Do /Fm0 Do" if kind == "repeated" else
                            b"/Artifact BMC /Fm0 Do EMC" if kind == "nested_artifact" else
                            b"/Fm0 Do"
                        )
                    elif kind == "inline":
                        content.set_data(b"q 72 0 0 72 0 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI Q")
                    elif kind == "artifact":
                        content.set_data(b"/Artifact BMC " + original_content.get_data() + b" EMC")
                    else:
                        content.set_data(b"")
                    page[NameObject("/Contents")] = writer._add_object(content)
                    source = Path(folder) / f"{kind}.pdf"
                    writer.write(source)
                    report = audit_pdf(source)
                    statuses = {item.check_id: item.status for item in report.findings}
                    self.assertEqual(report.evidence["images"], 0 if kind == "unused" else 2 if kind == "repeated" else 1)
                    self.assertEqual(report.evidence["artifact_images"], int(kind in {"artifact", "nested_artifact"}))
                    self.assertEqual(statuses["ACR-ALT-001"], "fail" if kind in {"nested", "repeated", "inline"} else "not_applicable")
                    self.assertEqual(statuses["ACR-DOC-002"], "not_applicable" if kind == "unused" else "fail")

    def test_figure_alternatives_reject_placeholders_and_preserve_meaningful_text(self) -> None:
        with TemporaryDirectory() as folder:
            for alt, expected in (
                ("image", "fail"), ("photo.jpg", "fail"), ("Figure showing an image", "fail"),
                ("x" * 1001, "fail"), ("Ramp location beside the north entrance.", "pass"),
            ):
                with self.subTest(alt=alt[:40]):
                    writer = _structured_writer(True)
                    structure = writer._root_object["/StructTreeRoot"]
                    assert isinstance(structure, DictionaryObject)
                    element = structure["/K"]
                    assert isinstance(element, DictionaryObject)
                    element[NameObject("/S")] = NameObject("/Figure")
                    element[NameObject("/Alt")] = TextStringObject(alt)
                    content = writer.pages[0].get_contents()
                    assert content is not None
                    content.set_data(content.get_data().replace(b"q 20 0 0 20 8 8 cm /Im0 Do Q", b""))
                    writer.pages[0].replace_contents(content)
                    source = Path(folder) / "figure.pdf"
                    writer.write(source)
                    report = audit_pdf(source)
                    self.assertEqual(next(item.status for item in report.findings if item.check_id == "ACR-ALT-001"), expected)

    def test_rejected_remediation_never_publishes_or_overwrites_output(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source, output = root / "source.pdf", root / "output.pdf"
            _text_writer("This permit application explains how residents can submit documents and request a building inspection.").write(source)
            for existing in (False, True):
                with self.subTest(existing=existing):
                    if existing:
                        output.write_bytes(b"previous verified output")
                    with patch.object(remediator, "_verify_remediation", side_effect=ValueError("Rejected candidate")):
                        with self.assertRaisesRegex(ValueError, "Rejected candidate"):
                            remediate_pdf(source, output)
                    if existing:
                        self.assertEqual(output.read_bytes(), b"previous verified output")
                    else:
                        self.assertFalse(output.exists())

    def test_text_changing_repair_is_rejected(self) -> None:
        apply_plan = remediator._apply_plan
        def change_text(writer, plan):
            apply_plan(writer, plan)
            content = writer.pages[0].get_contents()
            assert content is not None
            content.set_data(content.get_data().replace(b"residents", b"engineers"))
            writer.pages[0].replace_contents(content)
        with TemporaryDirectory() as folder:
            source, output = Path(folder) / "source.pdf", Path(folder) / "output.pdf"
            _text_writer("This permit application explains how residents can submit documents and request a building inspection.").write(source)
            with patch.object(remediator, "_apply_plan", side_effect=change_text):
                with self.assertRaisesRegex(ValueError, "changed extracted text"):
                    remediate_pdf(source, output)
            self.assertFalse(output.exists())

    def test_failed_browser_operations_preserve_previous_download(self) -> None:
        with patch.object(workflow, "ThreadingHTTPServer") as server_factory:
            server_factory.return_value.server_port = 8080
            serve_workflow(None, "en-US", False)
        handler_type = server_factory.call_args.args[1]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            previous = root / "source-session_remediated.pdf"
            previous.write_bytes(b"previous verified output")
            source = BytesIO()
            _mixed_content_writer().write(source)
            state = {
                "source_name": "source.pdf", "source_bytes": source.getvalue(),
                "remediated_path": previous, "owns_remediated_path": True,
                "remediation_html": b"previous report", "remediation": object(),
                "token": "token",
            }
            original = state.copy()
            handler = object.__new__(handler_type)
            handler.session_id = "session"
            handler._state = lambda: state
            with self.assertRaises(PdfInputError):
                handler._audit_upload("text/plain", b"invalid")
            corrupt = b'--b\r\nContent-Disposition: form-data; name="pdf"; filename="bad.pdf"\r\n\r\n%PDF-1.7\nbad\r\n--b--\r\n'
            with self.assertRaises(PdfInputError):
                handler._audit_upload("multipart/form-data; boundary=b", corrupt)
            with patch.object(workflow, "REMEDIATION_REPORTS_DIR", root), patch.object(workflow, "write_remediation_html", side_effect=OSError("Report failed")):
                with self.assertRaisesRegex(OSError, "Report failed"):
                    handler._apply_remediation()
            self.assertEqual(state, original)
            self.assertEqual(previous.read_bytes(), b"previous verified output")
            handler.path = "/remediated.pdf"
            previous.unlink()
            with patch.object(handler, "send_response") as response, patch.object(handler, "_processing_error") as error:
                handler.do_GET()
            response.assert_not_called()
            self.assertEqual(error.call_args.args[0], 500)

    def test_corpus_cli_fails_when_repeatability_fails_without_processing_errors(self) -> None:
        calls = 0
        def nonrepeatable(source, output):
            nonlocal calls
            calls += 1
            report = remediate_pdf(source, output)
            if calls % 2 == 0:
                output.write_bytes(output.read_bytes() + b"\n% injected second-run difference\n")
                report = replace(report, output_sha256=hashlib.sha256(output.read_bytes()).hexdigest())
            return report
        with TemporaryDirectory() as folder:
            root = Path(folder)
            inputs, outputs = root / "inputs", root / "outputs"
            inputs.mkdir()
            _image_only_writer().write(inputs / "sample.pdf")
            with patch.object(sys, "argv", ["corpus_regression.py", "--input-dir", str(inputs), "--out", str(outputs)]), patch.object(corpus_regression, "remediate_pdf", side_effect=nonrepeatable):
                self.assertEqual(corpus_regression.main(), 1)
            saved = json.loads((outputs / "corpus-summary.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["error_count"], 0)
            self.assertEqual(saved["invariant_failure_count"], 1)
            self.assertEqual(saved["rows"][0]["invariant_failures"], ["output_sha_equal"])

    def test_audit_is_versioned_hash_bound_and_repeatable(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.pdf"
            with source.open("wb") as stream:
                _mixed_content_writer().write(stream)

            first = audit_pdf(source)
            second = audit_pdf(source)

        self.assertEqual(first.schema_version, 9)
        self.assertEqual(first.checker_version, "2.5.1")
        self.assertEqual(first.ruleset_version, "2026.12.1")
        self.assertEqual(first.file, "source.pdf")
        self.assertEqual(first.source_sha256, second.source_sha256)
        self.assertEqual(first.summary, second.summary)
        self.assertEqual(first.findings, second.findings)
        self.assertEqual(tuple(item.check_id for item in first.findings), ACROBAT_RULE_IDS)
        self.assertEqual(len(first.wcag_results), len(WCAG_21_AA_CRITERIA))
        self.assertEqual(len(first.wcag_results), 50)
        self.assertIn("Incomplete", first.wcag_determination)

    def test_audit_json_only_loads_local_structured_contract(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.pdf"
            with source.open("wb") as stream:
                _mixed_content_writer().write(stream)
            original = audit_pdf(source)
            report_path = write_json(original, root / "audit.json")
            loaded = read_json(report_path)
            incompatible = root / "incompatible.json"
            incompatible.write_text(json.dumps({
                "fileName": "source.pdf",
                "remediationReport": "AI-generated report",
            }), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "Invalid audit JSON report"):
                read_json(incompatible)
            old_schema = root / "old-schema.json"
            payload = json.loads(report_path.read_text(encoding="utf-8"))
            payload["schema_version"] = 5
            old_schema.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unsupported schema version: 5"):
                read_json(old_schema)

        self.assertEqual(loaded.source_sha256, original.source_sha256)

    def test_remediation_uses_local_audit_and_verifies_language(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.pdf"
            output = root / "output.pdf"
            with source.open("wb") as stream:
                _text_writer(
                    "This permit application contains clear instructions for residents "
                    "who need to submit documents and request a city inspection."
                ).write(stream)

            result = remediate_pdf(source, output)
            remediated = PdfReader(output)

        self.assertEqual(_catalog(remediated)["/Lang"], "en-US")
        self.assertNotEqual(result.source_sha256, result.output_sha256)
        self.assertEqual(result.source_file, "source.pdf")
        self.assertEqual(result.remediated_file, "output.pdf")
        action = next(item for item in result.actions if item.action_id == "set-document-language")
        self.assertEqual(action.result, "verified")
        language = next(item for item in result.items if item.check_id == "ACR-DOC-005")
        self.assertEqual(language.status, "success")
        wcag_language = next(item for item in result.wcag_results if item.criterion == "3.1.1")
        self.assertEqual(wcag_language.before_status, "fail")
        self.assertEqual(wcag_language.after_status, "pass")
        self.assertEqual(wcag_language.completion, "automatically_remediated")

    def test_language_match_mismatch_and_insufficient_evidence(self) -> None:
        english = (
            "This public notice explains how residents can submit an application, "
            "request assistance, and receive information about the review process."
        )
        with TemporaryDirectory() as folder:
            root = Path(folder)
            matching = root / "matching.pdf"
            mismatching = root / "mismatching.pdf"
            short = root / "short.pdf"
            with matching.open("wb") as stream:
                _text_writer(english, "en-US").write(stream)
            with mismatching.open("wb") as stream:
                _text_writer(english, "fr").write(stream)
            with short.open("wb") as stream:
                _text_writer("Short text", "en-US").write(stream)

            matching_status = next(item for item in audit_pdf(matching).findings if item.check_id == "ACR-DOC-005")
            mismatching_status = next(item for item in audit_pdf(mismatching).findings if item.check_id == "ACR-DOC-005")
            short_status = next(item for item in audit_pdf(short).findings if item.check_id == "ACR-DOC-005")

        self.assertEqual(matching_status.status, "pass")
        self.assertEqual(mismatching_status.status, "fail")
        self.assertEqual(short_status.status, "out_of_scope")

    def test_missing_or_invalid_language_fails_without_detection_evidence(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            missing = root / "missing.pdf"
            invalid = root / "invalid.pdf"
            with missing.open("wb") as stream:
                _text_writer("Short text").write(stream)
            with invalid.open("wb") as stream:
                _text_writer("Short text", "not_a_language").write(stream)

            missing_finding = next(
                item for item in audit_pdf(missing).findings
                if item.check_id == "ACR-DOC-005"
            )
            invalid_finding = next(
                item for item in audit_pdf(invalid).findings
                if item.check_id == "ACR-DOC-005"
            )

        self.assertEqual(missing_finding.status, "fail")
        self.assertIn("No default language", missing_finding.details)
        self.assertEqual(invalid_finding.status, "fail")
        self.assertIn("not a valid", invalid_finding.details)

    def test_mapped_wcag_outcome_is_not_erased_by_review_coverage(self) -> None:
        findings = [
            Finding(check_id, "", "", status, "low", "", "")
            for check_id, status in (
                ("ACR-DOC-003", "pass"), ("ACR-PAGE-001", "pass"),
                ("ACR-PAGE-002", "not_applicable"), ("ACR-FORM-001", "not_applicable"),
                ("ACR-TABLE-001", "pass"), ("ACR-TABLE-002", "pass"),
                ("ACR-TABLE-003", "pass"), ("ACR-TABLE-004", "out_of_scope"),
                ("ACR-LIST-001", "not_applicable"), ("ACR-LIST-002", "not_applicable"),
                ("ACR-HEAD-001", "not_applicable"),
            )
        ]

        result = next(
            item for item in build_wcag_results(findings, {"tables": 1})
            if item.criterion == "1.3.1"
        )

        self.assertEqual(result.status, "pass")
        self.assertEqual(result.coverage, "additional_review")

    def test_pdf_validity_has_a_machine_result_and_review_coverage(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder) / "valid.pdf"
            with source.open("wb") as stream:
                _mixed_content_writer().write(stream)

            report = audit_pdf(source)

        finding = next(item for item in report.findings if item.check_id == "ACR-DOC-009")
        criterion = next(item for item in report.wcag_results if item.criterion == "4.1.1")
        self.assertEqual(finding.status, "pass")
        self.assertEqual(criterion.status, "pass")
        self.assertEqual(criterion.coverage, "additional_review")
        self.assertGreater(report.wcag_summary["additional_review"], 0)

    def test_preserves_meaningful_title_and_enables_title_display(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "permit.pdf"
            output = root / "output.pdf"
            writer = _mixed_content_writer()
            writer.add_metadata({"/Title": "Permit Instructions"})
            with source.open("wb") as stream:
                writer.write(stream)

            result = remediate_pdf(source, output)
            remediated = PdfReader(output)

        metadata = remediated.metadata
        assert metadata is not None
        self.assertEqual(metadata.title, "Permit Instructions")
        preferences = _catalog(remediated)["/ViewerPreferences"]
        assert isinstance(preferences, DictionaryObject)
        self.assertTrue(preferences["/DisplayDocTitle"])
        action = next(item for item in result.actions if item.action_id == "enable-document-title-display")
        self.assertEqual(action.result, "verified")

    def test_generic_title_is_not_accepted_or_enabled(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "slides.pdf"
            output = root / "output.pdf"
            writer = _mixed_content_writer()
            writer.add_metadata({"/Title": "PowerPoint Presentation"})
            with source.open("wb") as stream:
                writer.write(stream)

            before = audit_pdf(source)
            result = remediate_pdf(source, output)
            remediated = PdfReader(output)

        title = next(item for item in before.findings if item.check_id == "ACR-DOC-006")
        self.assertEqual(title.status, "fail")
        self.assertNotIn("/ViewerPreferences", _catalog(remediated))
        self.assertFalse(any(item.action_id == "enable-document-title-display" for item in result.actions))

    def test_title_heuristic_rejects_placeholders_and_filenames(self) -> None:
        rejected = (
            "Scanned Document",
            "Document1",
            "Slide 1",
            "scan-42",
            "permit.pdf",
            "Microsoft Word - permit",
            "abc",
            "Microsoft Excel - Book1.xlsx",
            "Untitled Document",
            "New Document",
            "Book1",
            "Sheet1",
            "Title",
            "Adobe Acrobat Document",
            "Scan",
            "Image",
            "Word Document",
            "Untitled-1",
            "Presentation1",
            "Test Document",
            "Form",
        )
        for title in rejected:
            with self.subTest(title=title):
                self.assertFalse(is_meaningful_title(title, "permit.pdf"))
        self.assertFalse(is_meaningful_title("CI0_114452", "CI0_114452.pdf"))
        self.assertFalse(is_meaningful_title("CI0_114452", "renamed.pdf"))
        self.assertTrue(is_meaningful_title("Permit Instructions", "Permit Instructions.pdf"))
        self.assertTrue(is_meaningful_title("Residential Permit Instructions", "permit.pdf"))

    def test_title_result_does_not_change_when_pdf_is_renamed(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for title in ("Permit Instructions", "CI0_114452"):
                with self.subTest(title=title):
                    source = root / f"{title}.pdf"
                    output = root / "renamed.pdf"
                    writer = _mixed_content_writer()
                    writer.add_metadata({"/Title": title})
                    writer._root_object[NameObject("/ViewerPreferences")] = DictionaryObject({
                        NameObject("/DisplayDocTitle"): BooleanObject(True),
                    })
                    with source.open("wb") as stream:
                        writer.write(stream)
                    report = remediate_pdf(source, output)
                    criterion = next(item for item in report.wcag_results if item.criterion == "2.4.2")
                    expected = "pass" if title == "Permit Instructions" else "fail"
                    self.assertEqual(criterion.before_status, expected)
                    self.assertEqual(criterion.after_status, expected)
                    self.assertEqual(source.read_bytes(), output.read_bytes())
                    self.assertFalse(report.actions)

    def test_form_description_requires_tu_and_supports_inheritance(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            name_only = root / "name-only.pdf"
            inherited_tooltip = root / "inherited-tooltip.pdf"
            with name_only.open("wb") as stream:
                _form_writer(None).write(stream)
            with inherited_tooltip.open("wb") as stream:
                _form_writer("Account number", inherited=True).write(stream)

            missing = next(
                item for item in audit_pdf(name_only).findings
                if item.check_id == "ACR-FORM-002"
            )
            described = next(
                item for item in audit_pdf(inherited_tooltip).findings
                if item.check_id == "ACR-FORM-002"
            )

        self.assertEqual(missing.status, "fail")
        self.assertEqual(described.status, "pass")

    def test_remediation_propagates_validated_form_contents(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "form.pdf"
            output = root / "form-remediated.pdf"
            with source.open("wb") as stream:
                _form_writer(None, contents="Account number").write(stream)

            report = remediate_pdf(source, output)
            fields = PdfReader(output).get_fields() or {}

        self.assertEqual(next(iter(fields.values()))["/TU"], "Account number")
        action = next(
            item for item in report.actions
            if item.action_id == "propagate-form-tooltips"
        )
        self.assertEqual(action.result, "verified")
        finding = next(
            item for item in report.after_audit.findings
            if item.check_id == "ACR-FORM-002"
        )
        self.assertEqual(finding.status, "pass")

    def test_remediation_rejects_mapping_names_and_placeholder_tooltips(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for value in ("txt_fld_3", "f1", "Text1", "image", "field", "label", "form.pdf"):
                for source_key in ("mapping_name", "contents"):
                    with self.subTest(value=value, source_key=source_key):
                        source = root / "form.pdf"
                        output = root / "output.pdf"
                        writer = _form_writer(
                            None,
                            mapping_name=value if source_key == "mapping_name" else None,
                            contents=value if source_key == "contents" else None,
                        )
                        with source.open("wb") as stream:
                            writer.write(stream)
                        report = remediate_pdf(source, output)
                        self.assertFalse(any(action.action_id == "propagate-form-tooltips" for action in report.actions))
                        finding = next(item for item in report.after_audit.findings if item.check_id == "ACR-FORM-002")
                        self.assertEqual(finding.status, "fail")
                        self.assertNotIn("/TU", next(iter((PdfReader(output).get_fields() or {}).values())))
            source = root / "existing-placeholder.pdf"
            with source.open("wb") as stream:
                _form_writer("Text1").write(stream)
            finding = next(item for item in audit_pdf(source).findings if item.check_id == "ACR-FORM-002")
            self.assertEqual(finding.status, "fail")

    def test_remediation_does_not_declare_or_trust_unmarked_page_content(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for marked in (False, True):
                with self.subTest(marked=marked):
                    source = root / "unmarked.pdf"
                    output = root / "output.pdf"
                    with source.open("wb") as stream:
                        _structured_writer(marked, focusable=True, tagged_content=False).write(stream)
                    report = remediate_pdf(source, output)
                    actions = {action.action_id for action in report.actions}
                    self.assertNotIn("declare-existing-structure", actions)
                    self.assertNotIn("set-structure-tab-order", actions)
                    self.assertEqual(
                        next(item.status for item in report.after_audit.findings if item.check_id == "ACR-PAGE-001"),
                        "fail",
                    )

    def test_cjk_language_detection_is_script_consistent(self) -> None:
        samples = {
            "zh-Hans": "\u6d1b\u6749\u77f6\u5e02\u901a\u8fc7\u8bb8\u591a\u90e8\u95e8\u548c\u529e\u4e8b\u5904\u4e3a\u5c45\u6c11\u63d0\u4f9b\u516c\u5171\u670d\u52a1\u3002\u672c\u901a\u77e5\u8bf4\u660e\u5982\u4f55\u5728\u7ebf\u7533\u8bf7\u8bb8\u53ef\u8bc1\u3001\u7f34\u7eb3\u8d39\u7528\u4ee5\u53ca\u7533\u8bf7\u68c0\u67e5\u3002",
            "zh-Hant": "\u6d1b\u6749\u78ef\u5e02\u900f\u904e\u8a31\u591a\u90e8\u9580\u548c\u8fa6\u4e8b\u8655\u70ba\u5c45\u6c11\u63d0\u4f9b\u516c\u5171\u670d\u52d9\u3002\u672c\u901a\u77e5\u8aaa\u660e\u5982\u4f55\u5728\u7dda\u7533\u8acb\u8a31\u53ef\u8b49\u3001\u7e73\u7d0d\u8cbb\u7528\u4ee5\u53ca\u7533\u8acb\u6aa2\u67e5\u3002",
            "ja": "\u6771\u4eac\u90fd\u306f\u65e5\u672c\u306e\u9996\u90fd\u3067\u3042\u308a\u3001\u591a\u304f\u306e\u4eba\u3005\u304c\u4f4f\u3093\u3067\u3044\u307e\u3059\u3002\u516c\u5171\u30b5\u30fc\u30d3\u30b9\u306b\u3064\u3044\u3066\u306e\u304a\u77e5\u3089\u305b\u3067\u3059\u3002",
            "ko": "\uc774 \ubb38\uc11c\ub294 \uc2dc\ubbfc\uc744 \uc704\ud55c \uacf5\uacf5 \uc11c\ube44\uc2a4\uc640 \uac74\ucd95 \ud5c8\uac00 \uc2e0\uccad \ubc29\ubc95\uc744 \uc548\ub0b4\ud569\ub2c8\ub2e4. \uc790\uc138\ud55c \uc815\ubcf4\ub97c \ud655\uc778\ud558\uc138\uc694.",
        }
        for language, text in samples.items():
            with self.subTest(language=language):
                result = _detect_document_language(text * 4)
                self.assertTrue(result is None or result[0] == language.split("-")[0])
                self.assertEqual(result, _detect_document_language(text * 4))
                if language in {"ja", "ko"}:
                    self.assertIsNotNone(result)
        with patch("pdf_accessibility_audit.detect_langs", return_value=[SimpleNamespace(lang="zh-cn", prob=1.0)]):
            self.assertEqual(_detect_document_language(samples["zh-Hans"] * 4), ("zh", 1.0))
        with patch("pdf_accessibility_audit.detect_langs", return_value=[SimpleNamespace(lang="ko", prob=1.0)]):
            self.assertIsNone(_detect_document_language(samples["zh-Hant"] * 4))
            with TemporaryDirectory() as folder:
                source = Path(folder) / "chinese.pdf"
                output = Path(folder) / "output.pdf"
                with source.open("wb") as stream:
                    _mixed_content_writer().write(stream)
                with patch("pypdf._page.PageObject.extract_text", return_value=samples["zh-Hant"] * 4):
                    report = remediate_pdf(source, output)
                catalog = PdfReader(output).trailer["/Root"].get_object()
                assert isinstance(catalog, DictionaryObject)
                self.assertNotIn("/Lang", catalog)
                self.assertEqual(
                    next(item.status for item in report.after_audit.findings if item.check_id == "ACR-DOC-005"),
                    "fail",
                )

    def test_bookmarks_satisfy_bypass_navigation(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder) / "bookmarked.pdf"
            writer = _mixed_content_writer()
            writer.add_blank_page(72, 72)
            writer.add_outline_item("Permit instructions", 0)
            with source.open("wb") as stream:
                writer.write(stream)
            report = audit_pdf(source)
        criterion = next(item for item in report.wcag_results if item.criterion == "2.4.1")
        self.assertEqual(criterion.status, "pass")
        self.assertEqual(criterion.coverage, "additional_review")
        self.assertIn("PDF2", criterion.techniques)

    def test_mixed_document_fails_image_only_check(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder) / "mixed.pdf"
            writer = _mixed_content_writer()
            writer.add_page(_image_only_writer().pages[0])
            with source.open("wb") as stream:
                writer.write(stream)
            report = audit_pdf(source)
        finding = next(item for item in report.findings if item.check_id == "ACR-DOC-002")
        self.assertEqual(finding.status, "fail")
        self.assertEqual(finding.pages, [2])

    def test_remediation_declares_existing_structure_and_normalizes_languages(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "structured.pdf"
            output = root / "structured-remediated.pdf"
            with source.open("wb") as stream:
                _structured_writer(False, "en_US").write(stream)

            report = remediate_pdf(source, output)
            remediated = PdfReader(output)
            catalog = remediated.trailer["/Root"].get_object()
            assert isinstance(catalog, DictionaryObject)
            structure_root = catalog["/StructTreeRoot"].get_object()
            mark_info = catalog["/MarkInfo"].get_object()
            assert isinstance(structure_root, DictionaryObject)
            assert isinstance(mark_info, DictionaryObject)
            structure_element = structure_root["/K"].get_object()
            marked_value = mark_info["/Marked"].get_object()
            assert isinstance(structure_element, DictionaryObject)
            assert isinstance(marked_value, BooleanObject)
            marked = bool(marked_value.value)
            language = str(structure_element["/Lang"])

        self.assertTrue(marked)
        self.assertEqual(language, "en-US")
        actions = {item.action_id: item for item in report.actions}
        self.assertEqual(actions["declare-existing-structure"].result, "verified")
        self.assertEqual(actions["normalize-structure-languages"].result, "verified")
        after = {item.check_id: item.status for item in report.after_audit.findings}
        self.assertEqual(after["ACR-DOC-003"], "pass")
        self.assertEqual(after["ACR-DOC-010"], "pass")

    def test_remediation_sets_tab_order_only_for_existing_structure(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "focusable.pdf"
            output = root / "focusable-remediated.pdf"
            repeated_output = root / "focusable-repeated.pdf"
            with source.open("wb") as stream:
                _structured_writer(True, focusable=True).write(stream)

            report = remediate_pdf(source, output)
            repeated = remediate_pdf(output, repeated_output)
            page = PdfReader(output).pages[0]
            output_bytes = output.read_bytes()
            repeated_bytes = repeated_output.read_bytes()

        self.assertEqual(page["/Tabs"], "/S")
        action = next(
            item for item in report.actions
            if item.action_id == "set-structure-tab-order"
        )
        self.assertEqual(action.result, "verified")
        self.assertFalse(repeated.actions)
        self.assertEqual(output_bytes, repeated_bytes)

    def test_remediation_is_deterministic_idempotent_and_preserves_passes(self) -> None:
        text = (
            "This public permit notice explains how residents can submit documents, "
            "request assistance, and receive information about the review process."
        )
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.pdf"
            first_output = root / "first.pdf"
            second_output = root / "second.pdf"
            repeated_output = root / "repeated.pdf"
            with source.open("wb") as stream:
                _text_writer(text).write(stream)

            before = audit_pdf(source)
            first = remediate_pdf(source, first_output)
            remediate_pdf(source, second_output)
            repeated = remediate_pdf(first_output, repeated_output)
            first_bytes = first_output.read_bytes()
            second_bytes = second_output.read_bytes()
            repeated_bytes = repeated_output.read_bytes()

        self.assertEqual(first_bytes, second_bytes)
        self.assertEqual(first_bytes, repeated_bytes)
        self.assertFalse(repeated.actions)
        before_statuses = {item.check_id: item.status for item in before.findings}
        after_statuses = {item.check_id: item.status for item in first.after_audit.findings}
        self.assertFalse([
            check_id
            for check_id, status in before_statuses.items()
            if status == "pass" and after_statuses[check_id] != "pass"
        ])
        checkpoints = {item["stage"]: item["status"] for item in first.checkpoints}
        self.assertEqual(checkpoints["No-regression verification"], "Passed")
        self.assertEqual(checkpoints["Idempotence verification"], "Passed")

    def test_no_action_remediation_preserves_source_bytes(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.pdf"
            output = root / "output.pdf"
            with source.open("wb") as stream:
                _mixed_content_writer().write(stream)

            report = remediate_pdf(source, output)
            source_bytes = source.read_bytes()
            output_bytes = output.read_bytes()

        self.assertFalse(report.actions)
        self.assertEqual(source_bytes, output_bytes)

    def test_absent_content_is_not_reported_as_pass(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder) / "plain.pdf"
            with source.open("wb") as stream:
                _text_writer("Short text").write(stream)
            report = audit_pdf(source)

        statuses = {item.check_id: item.status for item in report.findings}
        for check_id in (
            "ACR-DOC-002",
            "ACR-PAGE-002",
            "ACR-PAGE-003",
            "ACR-PAGE-005",
            "ACR-PAGE-006",
            "ACR-PAGE-007",
            "ACR-PAGE-008",
            "ACR-PAGE-009",
            "ACR-FORM-001",
            "ACR-FORM-002",
        ):
            with self.subTest(check_id=check_id):
                self.assertEqual(statuses[check_id], "not_applicable")
        self.assertEqual(statuses["ACR-DOC-004"], "out_of_scope")
        self.assertEqual(statuses["ACR-DOC-008"], "out_of_scope")
        wcag_statuses = {item.status for item in report.wcag_results}
        self.assertEqual(wcag_statuses, {"pass", "fail", "not_applicable", "out_of_scope"})

    def test_score_excludes_not_applicable_and_out_of_scope_checks(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.pdf"
            with source.open("wb") as stream:
                _mixed_content_writer().write(stream)
            report = audit_pdf(source)

        applicable = [item for item in report.findings if item.status in {"pass", "fail"}]
        possible = sum(WEIGHTS[item.severity] for item in applicable)
        earned = sum(WEIGHTS[item.severity] for item in applicable if item.status == "pass")
        self.assertEqual(report.score, round(100 * earned / possible))

    def test_marked_false_is_not_treated_as_tagged(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder) / "marked-false.pdf"
            writer = _mixed_content_writer()
            element = DictionaryObject({
                NameObject("/Type"): NameObject("/StructElem"),
                NameObject("/S"): NameObject("/P"),
                NameObject("/K"): NumberObject(0),
            })
            writer._root_object[NameObject("/MarkInfo")] = DictionaryObject({
                NameObject("/Marked"): BooleanObject(False),
            })
            writer._root_object[NameObject("/StructTreeRoot")] = writer._add_object(DictionaryObject({
                NameObject("/Type"): NameObject("/StructTreeRoot"),
                NameObject("/ParentTree"): writer._add_object(DictionaryObject()),
                NameObject("/K"): writer._add_object(element),
            }))
            with source.open("wb") as stream:
                writer.write(stream)

            report = audit_pdf(source)

        tagged = next(item for item in report.findings if item.check_id == "ACR-DOC-003")
        self.assertEqual(tagged.status, "fail")

    def test_does_not_invent_title_or_structure(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.pdf"
            output = root / "output.pdf"
            with source.open("wb") as stream:
                _mixed_content_writer().write(stream)

            result = remediate_pdf(source, output)
            remediated = PdfReader(output)

        metadata = remediated.metadata
        assert metadata is not None
        self.assertFalse(metadata.title)
        self.assertNotIn("/StructTreeRoot", _catalog(remediated))
        statuses = {item.check_id: item.status for item in result.items}
        self.assertEqual(statuses["ACR-DOC-003"], "failed")
        self.assertEqual(statuses["ACR-DOC-006"], "failed")

    def test_invalid_pdf_inputs_return_typed_errors(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            empty = root / "empty.pdf"
            corrupt = root / "corrupt.pdf"
            truncated = root / "truncated.pdf"
            encrypted = root / "encrypted.pdf"
            zero_page = root / "zero-page.pdf"
            empty.write_bytes(b"")
            corrupt.write_bytes(b"%PDF-1.7\nnot a real PDF")
            writer = _mixed_content_writer()
            data = BytesIO()
            writer.write(data)
            truncated.write_bytes(data.getvalue()[:40])
            protected = _mixed_content_writer()
            protected.encrypt("secret")
            with encrypted.open("wb") as stream:
                protected.write(stream)
            with zero_page.open("wb") as stream:
                PdfWriter().write(stream)

            for path, expected_status in (
                (empty, 400),
                (corrupt, 422),
                (truncated, 422),
                (encrypted, 422),
                (zero_page, 422),
            ):
                with self.subTest(path=path.name):
                    with self.assertRaises(PdfInputError) as raised:
                        audit_pdf(path)
                    self.assertEqual(raised.exception.status_code, expected_status)

    def test_reports_only_deterministic_source_and_output_results(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.pdf"
            output = root / "output.pdf"
            with source.open("wb") as stream:
                _mixed_content_writer().write(stream)
            result = remediate_pdf(source, output)
            report_path = write_remediation_html(result, root / "result.html", home_url="/new")
            document = report_path.read_text(encoding="utf-8")

        self.assertIn("Deterministic remediation run complete", document)
        self.assertIn("Remediation dashboard", document)
        self.assertIn('class="report-nav"', document)
        self.assertIn("WCAG 2.1 Level AA remediation matrix", document)
        self.assertIn("Audit and remediation checkpoints", document)
        self.assertIn("Automated accessibility score", document)
        self.assertIn("Out of scope for automated testing", document)
        self.assertIn("Rationale / techniques", document)
        self.assertIn("PDF18", document)
        self.assertIn("Source SHA-256", document)
        self.assertIn("Verified actions", document)
        self.assertIn("Checker-to-remediator coverage", document)
        self.assertIn("Repair not yet implemented", document)
        self.assertNotIn("Automatic repair prohibited", document)
        self.assertNotIn("Human action", document)
        self.assertEqual(result.remediation_summary["automatic_llm"], 1)
        self.assertIn("Evidence needed", document)
        self.assertIn("Pass (partial coverage)", document)
        self.assertEqual(document.count("<table"), document.count("<caption>"))
        self.assertNotIn("<th>", document)
        self.assertEqual(len(result.capabilities), len(ACROBAT_RULE_IDS))
        self.assertEqual(
            {item.check_id for item in result.capabilities},
            set(ACROBAT_RULE_IDS),
        )
        self.assertEqual(
            sum(result.remediation_summary.values()),
            len(ACROBAT_RULE_IDS),
        )
        self.assertIn("Home / New upload", document)
        self.assertEqual(document.count('href="/new"'), 2)
        self.assertLess(document.index('href="/new"'), document.index('<nav class="report-nav"'))
        self.assertIn("Pass (partial coverage)", document)
        self.assertEqual(document.count("<table"), document.count("<caption>"))
        self.assertNotIn("<th>", document)
        self.assertNotIn("Not tested by this application", document)
        self.assertNotIn("Imported checker", document)
        self.assertNotIn("third-party", document.lower())

    def test_audit_page_has_no_external_report_upload(self) -> None:
        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.pdf"
            with source.open("wb") as stream:
                _image_only_writer().write(stream)
            report = audit_pdf(source)
            html_path = write_html(report, Path(folder) / "report.html", "/remediate", "token-value", "/new")
            document = html_path.read_text(encoding="utf-8")

        self.assertIn("Yes, apply remediation", document)
        self.assertIn("Audit dashboard", document)
        self.assertIn('class="report-nav"', document)
        self.assertIn("WCAG 2.1 Level AA coverage", document)
        self.assertIn("WCAG automated determination", document)
        self.assertIn("Automated accessibility score", document)
        self.assertIn("Document evidence inventory", document)
        self.assertIn("Rationale / techniques", document)
        self.assertNotIn("Upload remediation JSON file", document)
        self.assertNotIn("upload-remediation", document)
        self.assertIn("Home / New upload", document)
        self.assertIn('href="/new">Home</a>', document)
        self.assertEqual(document.count('href="/new"'), 2)
        self.assertLess(document.index('href="/new"'), document.index('<nav class="report-nav"'))

    def test_deployed_workflow_uses_shared_dashboard_ui(self) -> None:
        self.assertIn("PDF Accessibility Checker and Remediator", UPLOAD_PAGE)
        self.assertIn('class="dropzone"', UPLOAD_PAGE)
        self.assertIn("Run Accessibility Audit", UPLOAD_PAGE)
        self.assertIn("COPY pdf_accessibility_ui.py ./", Path("Dockerfile.azure").read_text(encoding="utf-8"))
        self.assertIn("!pdf_accessibility_ui.py", Path(".dockerignore").read_text(encoding="utf-8"))

    def test_workflow_and_api_accept_pdf_without_report(self) -> None:
        boundary = "pdf-boundary"
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"pdf\"; filename=\"../sample.pdf\"\r\n"
            "Content-Type: application/pdf\r\n\r\n"
        ).encode() + b"%PDF-1.7\ncontent\n" + f"\r\n--{boundary}--\r\n".encode()
        filename, payload = _parse_pdf_upload(f"multipart/form-data; boundary={boundary}", body)
        self.assertEqual(filename, "sample.pdf")
        self.assertEqual(payload, b"%PDF-1.7\ncontent\n")

        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.pdf"
            with source.open("wb") as stream:
                _image_only_writer().write(stream)
            output_name, output = remediate_api_payload(source.name, source.read_bytes())

        self.assertEqual(output_name, "source_remediated.pdf")
        self.assertTrue(output.startswith(b"%PDF-"))
        self.assertNotIn("/Lang", _catalog(PdfReader(BytesIO(output))))

    def test_upload_errors_and_session_cleanup_are_explicit(self) -> None:
        with self.assertRaises(PdfInputError) as raised:
            _parse_pdf_upload("application/pdf", b"%PDF-1.7")
        self.assertEqual(raised.exception.status_code, 400)

        oversized = BytesIO(b"x" * 12)
        with self.assertRaises(PdfInputError) as raised:
            _read_limited_body(oversized, content_length=12, limit=8)
        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(oversized.tell(), 12)
        self.assertEqual(_read_limited_body(BytesIO(b"12345678"), 8, 8), b"12345678")

        with TemporaryDirectory() as folder:
            owned = Path(folder) / "owned.pdf"
            preserved = Path(folder) / "preserved.pdf"
            owned.write_bytes(b"owned")
            preserved.write_bytes(b"preserved")
            states = {
                "expired-owned": {
                    "last_access": 1.0,
                    "remediated_path": owned,
                    "owns_remediated_path": True,
                },
                "expired-external": {
                    "last_access": 1.0,
                    "remediated_path": preserved,
                    "owns_remediated_path": False,
                },
                "current": {"last_access": 95.0},
            }

            removed = _cleanup_expired_sessions(states, now=100.0, ttl_seconds=10)

            self.assertEqual(removed, 2)
            self.assertFalse(owned.exists())
            self.assertTrue(preserved.exists())
            self.assertEqual(list(states), ["current"])

    def test_upload_reader_drains_large_slow_requests_before_rejecting(self) -> None:
        limit = 20 * 1024 * 1024
        for megabytes in (21, 25, 40, 50):
            with self.subTest(megabytes=megabytes):
                size = megabytes * 1024 * 1024
                stream = _GeneratedSlowStream(size)
                with self.assertRaises(PdfInputError) as raised:
                    _read_limited_body(stream, content_length=size, limit=limit)
                self.assertEqual(raised.exception.status_code, 413)
                self.assertEqual(stream.position, size)
                self.assertLessEqual(stream.max_requested, 64 * 1024)

    def test_api_drains_unauthorized_bodies_before_returning_401(self) -> None:
        with patch("pdf_accessibility_workflow.ThreadingHTTPServer") as server_factory:
            server_factory.return_value.server_port = 8080
            serve_workflow(None, "en-US", False)
        handler_type = server_factory.call_args.args[1]
        for key in ("", "wrong"):
            for megabytes in (0, 1, 25):
                with self.subTest(key=key, megabytes=megabytes):
                    size = megabytes * 1024 * 1024
                    body = _GeneratedSlowStream(size)
                    handler = object.__new__(handler_type)
                    handler.path = "/api/remediate"
                    handler.headers = {"Content-Length": str(size), "X-Remediator-Key": key}
                    handler.rfile = body
                    responses = []
                    handler.send_error = lambda status, _message: responses.append((status, body.position))
                    with patch.dict(os.environ, {"REMEDIATOR_API_KEY": "expected"}):
                        handler.do_POST()
                    self.assertEqual(responses, [(401, size)])
                    self.assertLessEqual(body.max_requested, 64 * 1024)

    def test_corpus_runner_writes_reproducible_json_and_csv(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            inputs = root / "inputs"
            outputs = root / "outputs"
            inputs.mkdir()
            with (inputs / "sample.pdf").open("wb") as stream:
                _mixed_content_writer().write(stream)

            result = run_corpus(inputs, outputs)
            saved = json.loads((outputs / "corpus-summary.json").read_text(encoding="utf-8"))

            self.assertEqual(result["file_count"], 1)
            self.assertEqual(result["error_count"], 0)
            self.assertEqual(result["checks"]["audit_repeatable"], "1/1")
            self.assertEqual(result["checks"]["output_sha_equal"], "1/1")
            self.assertTrue(result["git_commit"])
            self.assertIsInstance(result["git_worktree_dirty"], bool)
            self.assertRegex(result["application_sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(result["python_version"])
            self.assertTrue(result["pypdf_version"])
            self.assertEqual(result["langdetect_version"], "1.0.9")
            self.assertEqual(result["checker_version"], "2.5.1")
            self.assertEqual(saved["rows"][0]["file"], "sample.pdf")
            self.assertTrue((outputs / "sample.pdf.json").is_file())
            self.assertTrue((outputs / "corpus-summary.csv").is_file())

    def test_api_key_and_attachment_header(self) -> None:
        self.assertTrue(_valid_api_key("", ""))
        self.assertTrue(_valid_api_key("poc-secret", "poc-secret"))
        self.assertFalse(_valid_api_key("poc-secret", "wrong-secret"))
        header = _attachment_header('report"\r\nInjected.pdf')
        self.assertNotIn("\r", header)
        self.assertNotIn("\n", header)
        self.assertIn("%22%0D%0A", header)


if __name__ == "__main__":
    unittest.main()
