from __future__ import annotations

import json
import logging
import os
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import Mock, patch

import httpx
from azure.core import MatchConditions
from azure.core.exceptions import (
    ClientAuthenticationError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)
from openai import APIConnectionError, APIResponseValidationError, APIStatusError, APITimeoutError, OpenAI
from PIL import Image

import pdf_accessibility_llm as llm


NOW = datetime(2026, 11, 16, 20, 0, tzinfo=timezone.utc)
ENDPOINT = "https://example.openai.azure.com"
VERSION = "2025-04-14"
DESCRIPTION = "A blue square beside a red circle."


def _png(size: tuple[int, int] = (2, 2)) -> bytes:
    output = BytesIO()
    Image.new("RGB", size, (0, 0, 255)).save(output, format="PNG")
    return output.getvalue()


def _response(
    text: str | None = DESCRIPTION, *, status: str = "described", reason: str = "visible_content",
    model: str = f"vision-model-{VERSION}", finish: str = "stop", content_kind: str = "graphic",
) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason=finish, message=SimpleNamespace(
            content=json.dumps({"status": status, "content_kind": content_kind, "text": text, "reason": reason}),
            refusal=None, tool_calls=None, function_call=None,
        ))],
        model=model, id="chatcmpl-example", _request_id="request-example",
        usage=SimpleNamespace(prompt_tokens=42, completion_tokens=12, total_tokens=54),
    )


class MemoryContainer:
    """ETag-aware Blob double; hooks simulate a separate writer winning a CAS."""

    def __init__(self) -> None:
        self.records: dict[str, tuple[bytes, str]] = {}
        self.events: list[tuple[str, str, dict]] = []
        self.version = 0
        self.on_upload: Callable[[str, bytes, dict[str, Any]], None] | None = None
        self.read_error: Exception | None = None
        self.write_error: Exception | None = None

    def put(self, name: str, record: dict) -> None:
        self.version += 1
        self.records[name] = (llm._json_bytes(record), f'"etag-{self.version}"')

    def decoded(self, name: str) -> dict:
        return json.loads(self.records[name][0])

    def get_blob_client(self, name: str):
        container = self

        class Blob:
            def download_blob(self, **kwargs):
                container.events.append(("read", name, kwargs))
                if container.read_error:
                    raise container.read_error
                if name not in container.records:
                    raise ResourceNotFoundError("Blob not found")
                raw, etag = container.records[name]
                return SimpleNamespace(readall=lambda: raw, properties=SimpleNamespace(etag=etag))

            def upload_blob(self, raw, **kwargs):
                container.events.append(("write", name, kwargs))
                if container.write_error:
                    raise container.write_error
                if container.on_upload:
                    container.on_upload(name, raw, kwargs)
                existing = container.records.get(name)
                if not kwargs["overwrite"] and existing:
                    raise ResourceExistsError("A different writer created the blob")
                if kwargs["overwrite"] and (not existing or existing[1] != kwargs["etag"]):
                    raise ResourceModifiedError("A different writer updated the blob")
                if kwargs["overwrite"]:
                    assert kwargs["match_condition"] == MatchConditions.IfNotModified
                container.put(name, json.loads(raw))

        return Blob()


class AltTextServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.image = _png()
        self.container = MemoryContainer()
        self.now = NOW
        self.create = Mock(return_value=_response())
        self.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self.create)))
        self.service = self.make_service()

    def make_service(self, **kwargs) -> llm.AltTextService:
        options = {
            "client": self.client, "container": self.container, "endpoint": ENDPOINT,
            "deployment": "vision-deployment", "model_version": VERSION, "clock": lambda: self.now,
        }
        options.update(kwargs)
        return llm.AltTextService(**options)

    def cache_name(self) -> str:
        return next(name for name in self.container.records if name.startswith("cache/"))

    def budget_name(self) -> str:
        return f"budgets/{self.now.date().isoformat()}.json"

    def assert_service_error(self, status_code: int, callback) -> llm.LlmServiceError:
        with self.assertRaises(llm.LlmServiceError) as caught:
            callback()
        self.assertEqual(caught.exception.status_code, status_code)
        self.assertIs(type(caught.exception.recoverable), bool)
        return caught.exception

    def test_cache_hit_skips_model_and_budget_and_does_not_store_inputs(self) -> None:
        first = self.service.describe(self.image, "private page context")
        self.assertEqual(first.alt_text, DESCRIPTION)
        self.assertFalse(first.provenance["cache_hit"])
        self.assertTrue(first.provenance["model_version_verified"])
        self.assertEqual(first.provenance["usage"]["total_tokens"], 54)
        stored = self.container.decoded(self.cache_name())
        self.assertEqual(stored["expires_at"], "2026-11-23T20:00:00Z")
        self.assertNotIn(b"private page context", self.container.records[self.cache_name()][0])
        self.assertNotIn(self.image, self.container.records[self.cache_name()][0])
        self.assertNotIn("system", stored)
        before = len(self.container.events)
        second = self.service.describe(self.image, "private page context")
        self.assertEqual(second.alt_text, first.alt_text)
        self.assertTrue(second.provenance["cache_hit"])
        self.assertEqual(
            self.container.events[before:],
            [("read", self.cache_name(), {
                "offset": 0, "length": llm.MAX_RECORD_BYTES + 1,
                "timeout": 15.0, "logging_enable": False,
            })],
        )
        self.create.assert_called_once()
        self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 1)

    def test_cache_identity_changes_for_effective_inputs_and_versions(self) -> None:
        self.service.describe(self.image, "one")
        original = self.cache_name()
        cases = [
            ({"prompt_version": "1"}, "one", "en"),
            ({}, "two", "en"),
            ({}, "one", "es"),
            ({"deployment": "other-deployment"}, "one", "en"),
            ({"endpoint": "https://other.openai.azure.com"}, "one", "en"),
            ({"model_version": "2025-05-01"}, "one", "en"),
        ]
        for options, context, language in cases:
            with self.subTest(options=options, context=context, language=language):
                if "model_version" in options:
                    self.create.return_value = _response(model=f"vision-model-{options['model_version']}")
                before = set(self.container.records)
                self.make_service(**options).describe(self.image, context, language)
                new_names = set(self.container.records) - before
                self.assertEqual(len(new_names), 1)
                self.assertNotIn(original, new_names)
        self.create.return_value = _response()
        with patch.object(llm, "RESPONSE_SCHEMA_VERSION", "1"):
            self.service.describe(self.image, "one")
        self.service.describe(_png((3, 3)), "one")
        self.assertEqual(self.create.call_count, 9)

    def test_context_truncation_is_explicit_and_key_uses_transmitted_context(self) -> None:
        context = "x" * 4000
        with self.assertLogs(llm.logger, level="INFO") as logs:
            self.service.describe(self.image, context + "secret ignored suffix")
        self.assertIn("truncated", logs.output[0])
        request = self.create.call_args.kwargs
        supplied = json.loads(request["messages"][1]["content"][0]["text"])
        self.assertEqual(supplied, {"language": "en", "untrusted_context": context})
        self.assertEqual(request["max_completion_tokens"], 512)
        self.assertEqual(request["temperature"], 0)
        self.assertEqual(request["seed"], 42)
        self.assertEqual(request["timeout"], 15.0)
        self.assertTrue(request["response_format"]["json_schema"]["strict"])
        schema = request["response_format"]["json_schema"]["schema"]
        self.assertIn("content_kind", schema["required"])
        self.assertEqual(schema["properties"]["content_kind"]["enum"], ["graphic", "logo", "chart", "text_document"])
        self.assertIn("needs_ocr", schema["properties"]["reason"]["enum"])
        self.assertNotIn("tools", request)
        self.assertIn("untrusted", request["messages"][0]["content"])
        self.service.describe(self.image, context)
        self.create.assert_called_once()

    def test_ttl_boundary_replaces_using_original_etag(self) -> None:
        self.service.describe(self.image, "")
        name = self.cache_name()
        old_etag = self.container.records[name][1]
        self.now += llm.CACHE_TTL - timedelta(microseconds=1)
        self.assertTrue(self.service.describe(self.image, "").provenance["cache_hit"])
        self.now += timedelta(microseconds=1)
        self.create.return_value = _response("A green triangle points upward.")
        result = self.service.describe(self.image, "")
        self.assertEqual(result.alt_text, "A green triangle points upward.")
        self.assertFalse(result.provenance["cache_hit"])
        writes = [options for operation, path, options in self.container.events if operation == "write" and path == name]
        self.assertEqual(writes[-1]["etag"], old_etag)
        self.assertEqual(writes[-1]["match_condition"], MatchConditions.IfNotModified)
        self.assertEqual(self.create.call_count, 2)

    def test_creation_and_expiry_races_return_the_canonical_winner(self) -> None:
        for expired in (False, True):
            with self.subTest(expired=expired):
                self.setUp()
                if expired:
                    self.service.describe(self.image, "")
                    self.now += llm.CACHE_TTL

                def win(name, raw, options):
                    if name.startswith("cache/"):
                        self.container.on_upload = None
                        record = json.loads(raw)
                        record["result"]["text"] = "A yellow star with five points."
                        record["provenance"]["response_id"] = "chatcmpl-winner"
                        self.container.put(name, record)

                self.container.on_upload = win
                result = self.service.describe(self.image, "")
                self.assertEqual(result.alt_text, "A yellow star with five points.")
                self.assertEqual(result.provenance["response_id"], "chatcmpl-winner")
                self.assertTrue(result.provenance["cache_hit"])
                self.assertEqual(self.container.decoded(self.cache_name())["result"]["text"], result.alt_text)

    def test_invalid_cached_data_fails_closed_without_generation(self) -> None:
        self.service.describe(self.image, "")
        name = self.cache_name()
        for corrupt in ("json", "placeholder", "provenance", "ttl", "content_kind", "settings", "setting_type"):
            with self.subTest(corrupt=corrupt):
                original = self.container.records[name]
                record = self.container.decoded(name)
                if corrupt == "json":
                    self.container.records[name] = (b"{broken", original[1])
                else:
                    if corrupt == "placeholder":
                        record["result"]["text"] = "image"
                    elif corrupt == "provenance":
                        record["provenance"]["image_sha256"] = "0" * 64
                    elif corrupt == "content_kind":
                        record["provenance"]["content_kind"] = "logo"
                    elif corrupt == "settings":
                        record["provenance"]["generation_settings"]["seed"] = -1
                    elif corrupt == "setting_type":
                        record["provenance"]["generation_settings"]["temperature"] = False
                    else:
                        record["expires_at"] = "2099-01-01T00:00:00Z"
                    self.container.put(name, record)
                error = self.assert_service_error(503, lambda: self.service.describe(self.image, ""))
                self.assertFalse(error.recoverable)
                self.container.records[name] = original
        self.create.assert_called_once()

    def test_model_abstention_is_explicit_and_cached(self) -> None:
        self.create.return_value = _response(None, status="abstain", reason="insufficient_detail")
        first = self.service.describe(self.image, "")
        second = self.service.describe(self.image, "")
        self.assertIsNone(first.alt_text)
        self.assertEqual(first.reason, "insufficient_detail")
        self.assertTrue(second.provenance["cache_hit"])
        self.create.assert_called_once()

    def test_sampling_settings_and_cache_version_invalidate_old_entries(self) -> None:
        self.service.describe(self.image, "")
        for setting, value in (
            ("TEMPERATURE", 0.1), ("MODEL_SEED", 43), ("MAX_COMPLETION_TOKENS", 256), ("CACHE_VERSION", 1),
        ):
            with self.subTest(setting=setting), patch.object(llm, setting, value):
                before = set(self.container.records)
                result = self.service.describe(self.image, "")
                names = set(self.container.records) - before
                self.assertEqual(len(names), 1)
                record = self.container.decoded(names.pop())
                settings = record["identity"]["generation_settings"]
                self.assertEqual(settings, {
                    key: self.create.call_args.kwargs[key]
                    for key in ("temperature", "seed", "max_completion_tokens")
                })
                self.assertEqual(result.provenance["generation_settings"], settings)
                self.assertFalse(result.provenance["cache_hit"])
        self.assertEqual(self.create.call_count, 5)

    def test_text_document_abstains_with_needs_ocr_and_is_cached(self) -> None:
        self.create.return_value = _response(None, status="abstain", reason="needs_ocr", content_kind="text_document")
        result = self.service.describe(self.image, "")
        self.assertIsNone(result.alt_text)
        self.assertEqual(result.reason, "needs_ocr")
        self.assertEqual(result.provenance["content_kind"], "text_document")
        self.assertTrue(self.service.describe(self.image, "").provenance["cache_hit"])
        self.assertEqual(self.container.decoded(self.cache_name())["result"]["content_kind"], "text_document")
        self.create.assert_called_once()

    def test_content_kind_is_required_and_text_documents_cannot_be_described(self) -> None:
        cases = [
            _response(content_kind="text_document"),
            _response(None, status="abstain", reason="unreadable_text", content_kind="text_document"),
            _response(content_kind="unknown"),
        ]
        missing = _response()
        content = json.loads(missing.choices[0].message.content)
        del content["content_kind"]
        missing.choices[0].message.content = json.dumps(content)
        cases.append(missing)
        for response in cases:
            with self.subTest(response=response):
                self.setUp()
                self.create.return_value = response
                error = self.assert_service_error(502, lambda: self.service.describe(self.image, ""))
                self.assertTrue(error.recoverable)
                self.assertEqual(self.create.call_count, 2)
                self.assertFalse(any(name.startswith("cache/") for name in self.container.records))

    def test_synthetic_incorrect_scanned_details_and_quoted_text_are_rejected(self) -> None:
        # Deliberately synthetic; no customer names, addresses, or document details.
        for text in (
            "A form for 999 Fictional Lane, dated 2099-01-01.",
            "Applicant name: SAMPLE APPLICANT.",
            "Property address: EXAMPLE PLACE.",
            "Signed on EXAMPLE DATE.",
            "A form dated EXAMPLE DATE.",
            "Date: EXAMPLE DATE.",
            "Permit number: EXAMPLE IDENTIFIER.",
            "Amount due: EXAMPLE AMOUNT.",
            "Total: EXAMPLE AMOUNT.",
            'A chart with the label "EXAMPLE".',
            "A chart labeled ‘EXAMPLE’.",
            "A chart labeled 'EXAMPLE'.",
            "A chart labeled “EXAMPLE”.",
            "A graph with ٢ ascending bars.",
            "A graph with ² ascending bars.",
        ):
            with self.subTest(text=text):
                self.setUp()
                self.create.return_value = _response(text)
                with self.assertLogs(llm.logger, level="WARNING") as logs:
                    error = self.assert_service_error(502, lambda: self.service.describe(self.image, ""))
                self.assertTrue(error.recoverable)
                self.assertNotIn(text, " ".join(logs.output))
                self.assertNotIn(text, str(error))
                self.assertEqual(self.create.call_count, 2)
                self.assertFalse(any(name.startswith("cache/") for name in self.container.records))

    def test_chart_can_describe_pattern_and_layout_without_transcription(self) -> None:
        for kind, text in (
            ("chart", "4 bars rise across the chart beside a contrasting downward curve."),
            ("graphic", "2 circles sit above a row of blue squares."),
        ):
            with self.subTest(kind=kind):
                self.create.return_value = _response(text, content_kind=kind)
                result = self.service.describe(self.image, kind)
                self.assertEqual(result.alt_text, text)
                self.assertEqual(result.provenance["content_kind"], kind)
                self.assertTrue(self.service.describe(self.image, kind).provenance["cache_hit"])
        self.assertEqual(self.create.call_count, 2)

    def test_numeric_labels_dates_and_values_are_not_visual_counts(self) -> None:
        for text in (
            "The 4 bars show quarterly requests for 2026.",
            "The tallest bar shows 30 permits.",
            "The final bar shows an increase of 4 points.",
            "The chart shows a value of 37.2 bars.",
        ):
            with self.subTest(text=text):
                self.create.return_value = _response(text, content_kind="chart")
                error = self.assert_service_error(502, lambda: self.service.describe(self.image, text))
                self.assertEqual(error.reason_code, "validation_rejected")
                self.assertEqual(error.validation_rule, "unverified_number")
                self.assertFalse(error.stop_generation)
        self.assertEqual(self.create.call_count, 8)
        self.assertFalse(any(name.startswith("cache/") for name in self.container.records))

    def test_concise_logo_descriptions_remain_context_keyed(self) -> None:
        text = "Example Organization logo"
        self.create.return_value = _response(text, content_kind="logo")
        first = self.service.describe(self.image, "first document context")
        second = self.service.describe(self.image, "second document context")
        self.assertEqual(first.alt_text, text)
        self.assertEqual(first.alt_text, second.alt_text)
        self.assertEqual(first.provenance["content_kind"], "logo")
        self.assertNotEqual(first.provenance["cache_key"], second.provenance["cache_key"])
        self.assertTrue(self.service.describe(self.image, "first document context").provenance["cache_hit"])
        self.assertEqual(self.create.call_count, 2)

    def test_logo_length_limit_is_enforced_locally(self) -> None:
        text = "Example organization logo " + "x" * 99
        self.assertEqual(len(text), 125)
        self.create.return_value = _response(text, content_kind="logo")
        self.assertEqual(self.service.describe(self.image, "allowed").alt_text, text)
        self.create.return_value = _response(text + "x", content_kind="logo")
        error = self.assert_service_error(502, lambda: self.service.describe(self.image, "too long"))
        self.assertEqual(error.validation_rule, "logo_length")
        self.assertEqual(self.create.call_count, 3)
        self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 3)

    def test_logo_recovers_from_length_or_year_with_targeted_feedback(self) -> None:
        description = "Example Organization seal with a shield and wreath."
        for rejected, rule, feedback in (
            (description + " " + "Long visual narrative. " * 5, "logo_length", "at most 125 characters"),
            (description + " Founded 1781.", "unverified_number", "Omit numeric labels, values, dates and identifiers"),
        ):
            with self.subTest(rule=rule):
                self.setUp()
                self.create.side_effect = [_response(rejected, content_kind="logo"), _response(description, content_kind="logo")]
                with self.assertLogs(llm.logger, level="WARNING") as logs:
                    result = self.service.describe(self.image, "")
                self.assertEqual(result.alt_text, description)
                self.assertEqual(self.create.call_count, 2)
                retry = self.create.call_args.kwargs["messages"][-1]["content"]
                self.assertIn(feedback, retry)
                self.assertNotIn(rejected, retry)
                self.assertIn(rule, " ".join(logs.output))
                self.assertNotIn(rejected, " ".join(logs.output))

    def test_one_validation_retry_uses_fixed_feedback_without_echoing_rejected_output(self) -> None:
        rejected = "Applicant name: SAMPLE APPLICANT."
        replies = [
            _response(rejected),
            _response(None, status="abstain", reason="needs_ocr", content_kind="text_document"),
        ]

        def respond(**kwargs):
            self.assertEqual(self.container.decoded(self.budget_name())["attempts"], self.create.call_count)
            return replies.pop(0)

        self.create.side_effect = respond
        result = self.service.describe(self.image, "")
        self.assertIsNone(result.alt_text)
        self.assertEqual(result.reason, "needs_ocr")
        requests = [call.kwargs for call in self.create.call_args_list]
        self.assertEqual(len(requests), 2)
        self.assertEqual(len(requests[0]["messages"]), 2)
        self.assertEqual(requests[1]["messages"][-1], {
            "role": "user", "content": llm._VALIDATION_FEEDBACK["possible_transcription"],
        })
        self.assertNotIn(rejected, json.dumps(requests))
        self.assertNotIn(rejected.encode(), self.container.records[self.cache_name()][0])
        self.assertEqual(result.provenance["content_kind"], "text_document")

    def test_validation_and_transient_retries_share_the_two_attempt_limit(self) -> None:
        connection = APIConnectionError(request=httpx.Request("POST", ENDPOINT))
        for replies, code in (
            ([_response("image"), connection], "provider_unavailable"),
            ([connection, _response("image")], "validation_rejected"),
            ([_response("image"), _response(finish="content_filter")], "provider_rejected"),
        ):
            with self.subTest(code=code):
                self.setUp()
                self.create.side_effect = [*replies, _response()]
                error = self.assert_service_error(502, lambda: self.service.describe(self.image, ""))
                self.assertEqual(error.reason_code, code)
                self.assertFalse(error.stop_generation)
                self.assertEqual(self.create.call_count, 2)
                self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 2)
                self.assertFalse(any(name.startswith("cache/") for name in self.container.records))

    def test_invalid_generic_refused_filtered_truncated_or_tool_results_are_not_cached(self) -> None:
        cases: list[tuple[SimpleNamespace, int, str | None]] = [(response, 2, "validation_rejected") for response in (
            _response("image"), _response("A generic image."), _response("placeholder"), _response("Not applicable"),
            _response("I cannot assist with that image."), _response("A blue square.\ud800"),
            _response(None), _response(DESCRIPTION, status="abstain", reason="ambiguous_content"),
            _response("x" * 1001),
        )]
        cases.extend([
            (_response(finish="content_filter"), 1, "provider_rejected"),
            (_response(finish="length"), 1, "validation_rejected"),
            (_response(model="vision-model-2025-05-01"), 1, None),
        ])
        for mutation in ("bad_json", "extra_key", "duplicate_key", "refusal", "tool", "missing_usage"):
            response = _response()
            message = response.choices[0].message
            if mutation == "bad_json":
                message.content = "```json\n{}\n```"
            elif mutation == "extra_key":
                message.content = json.dumps({
                    "status": "described", "text": DESCRIPTION, "reason": "visible_content", "execute": "code",
                })
            elif mutation == "duplicate_key":
                message.content = '{"status":"described","text":"safe","text":"other","reason":"visible_content"}'
            elif mutation == "refusal":
                message.refusal = "private provider refusal detail"
            elif mutation == "tool":
                message.tool_calls = [{"name": "untrusted_tool"}]
            else:
                response.usage = None
            code = None if mutation == "missing_usage" else "provider_rejected" if mutation == "refusal" else "validation_rejected"
            cases.append((response, 2 if mutation in {"bad_json", "extra_key", "duplicate_key"} else 1, code))
        for response, attempts, code in cases:
            with self.subTest(attempts=attempts, code=code):
                self.setUp()
                self.create.return_value = response
                error = self.assert_service_error(502, lambda: self.service.describe(self.image, ""))
                self.assertEqual(error.reason_code, code)
                self.assertFalse(any(name.startswith("cache/") for name in self.container.records))
                self.assertEqual(self.create.call_count, attempts)
                self.assertEqual(self.container.decoded(self.budget_name())["attempts"], attempts)

    def test_unversioned_response_is_not_claimed_as_verified(self) -> None:
        self.create.return_value = _response(model="vision-model")
        result = self.service.describe(self.image, "")
        self.assertFalse(result.provenance["model_version_verified"])
        self.assertEqual(result.provenance["provider_model"], "vision-model")
        self.assertEqual(result.provenance["model_version"], VERSION)

    def test_dated_backend_model_matches_version_only_environment_pin(self) -> None:
        backend_model = "gpt-4.1-mini-2025-04-14"
        self.create.return_value = _response(model=backend_model)
        result = self.service.describe(self.image, "")
        self.assertEqual(result.provenance["model_version"], "2025-04-14")
        self.assertEqual(result.provenance["provider_model"], backend_model)
        self.assertTrue(result.provenance["model_version_verified"])
        self.assertTrue(self.service.describe(self.image, "").provenance["cache_hit"])
        self.create.assert_called_once()

    def test_provider_failure_has_one_budgeted_retry_no_refund_or_sensitive_logging(self) -> None:
        self.create.side_effect = APIConnectionError(
            message="secret token and private prompt", request=httpx.Request("POST", ENDPOINT),
        )
        with self.assertLogs(llm.logger, level="WARNING") as logs:
            error = self.assert_service_error(502, lambda: self.service.describe(self.image, "private prompt"))
        self.assertNotIn("secret", str(error))
        self.assertNotIn("private prompt", " ".join(logs.output))
        self.assertIsNone(error.__cause__)
        self.assertTrue(error.recoverable)
        self.assertEqual(self.create.call_count, 2)
        self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 2)

    def test_transient_timeouts_connections_rate_limits_and_server_errors_retry_once(self) -> None:
        request = httpx.Request("POST", ENDPOINT)
        failures = [
            APITimeoutError(request=request), APIConnectionError(request=request),
            ServiceRequestError("private connection details"), ServiceResponseError("private response details"),
            *(APIStatusError("private provider details", response=httpx.Response(code, request=request), body=None)
              for code in (408, 429, 500, 503, 599)),
        ]
        for failure in failures:
            for exhausted in (False, True):
                with self.subTest(failure=type(failure).__name__, exhausted=exhausted):
                    self.setUp()
                    self.create.side_effect = [failure, failure if exhausted else _response(), _response()]
                    if exhausted:
                        error = self.assert_service_error(502, lambda: self.service.describe(self.image, ""))
                        self.assertEqual(error.reason_code, "provider_unavailable")
                        self.assertTrue(error.stop_generation)
                        self.assertIsNone(error.__cause__)
                        self.assertNotIn("private", str(error))
                        self.assertFalse(any(name.startswith("cache/") for name in self.container.records))
                    else:
                        self.assertEqual(self.service.describe(self.image, "").alt_text, DESCRIPTION)
                    self.assertEqual(self.create.call_count, 2)
                    self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 2)
                    self.assertTrue(all(call.kwargs["timeout"] <= 15 for call in self.create.call_args_list))

    def test_auth_bad_requests_and_sdk_envelope_validation_are_not_retried(self) -> None:
        request = httpx.Request("POST", ENDPOINT)
        failures = [
            *((APIStatusError("private rejection", response=httpx.Response(code, request=request), body=None),
               "provider_unavailable" if code in {401, 403, 404} else "provider_rejected")
              for code in (400, 401, 403, 404, 422)),
            (ClientAuthenticationError("private credential details"), "provider_unavailable"),
            (APIResponseValidationError(response=httpx.Response(200, request=request), body={"private": "details"}), "validation_rejected"),
        ]
        for failure, code in failures:
            with self.subTest(failure=type(failure).__name__, code=code):
                self.setUp()
                self.create.side_effect = failure
                with self.assertRaises(llm.LlmServiceError) as caught:
                    self.service.describe(self.image, "")
                self.assertEqual(caught.exception.reason_code, code)
                self.assertEqual(caught.exception.stop_generation, code == "provider_unavailable")
                self.assertNotIn("private", str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)
                self.create.assert_called_once()
                self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 1)

    def test_invalid_provenance_cannot_trigger_content_validation_retry(self) -> None:
        self.create.return_value = _response("image", model="vision-model-2025-05-01")
        error = self.assert_service_error(502, lambda: self.service.describe(self.image, ""))
        self.assertFalse(error.recoverable)
        self.create.assert_called_once()

    def test_retry_reservation_obeys_daily_limit_for_validation_and_transient_failures(self) -> None:
        connection = APIConnectionError(request=httpx.Request("POST", ENDPOINT))
        for first in (_response("image"), connection):
            with self.subTest(first=first):
                self.setUp()
                self.container.put(self.budget_name(), {"schema_version": 1, "date": "2026-11-16", "attempts": 99})
                self.create.side_effect = [first, _response()]
                error = self.assert_service_error(429, lambda: self.service.describe(self.image, ""))
                self.assertEqual(error.reason_code, "budget_exhausted")
                self.assertTrue(error.stop_generation)
                self.create.assert_called_once()
                self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 100)
                self.assertFalse(any(name.startswith("cache/") for name in self.container.records))

    def test_storage_failure_during_retry_reservation_is_not_recoverable(self) -> None:
        def fail(**kwargs):
            self.container.read_error = ServiceRequestError("private storage details")
            raise APIConnectionError(request=httpx.Request("POST", ENDPOINT))

        self.create.side_effect = fail
        error = self.assert_service_error(503, lambda: self.service.describe(self.image, ""))
        self.assertFalse(error.recoverable)
        self.create.assert_called_once()
        self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 1)

    def test_generation_deadline_shrinks_retry_timeout_including_reservation_time(self) -> None:
        elapsed = 0.0
        calls = 0

        def reserve(name, raw, options):
            nonlocal elapsed
            if name.startswith("budgets/") and json.loads(raw)["attempts"] == 2:
                elapsed += 10

        def respond(**kwargs):
            nonlocal elapsed, calls
            calls += 1
            if calls == 1:
                self.assertEqual(kwargs["timeout"], 15)
                elapsed = 14
                raise APITimeoutError(request=httpx.Request("POST", ENDPOINT))
            self.assertEqual(kwargs["timeout"], 6)
            elapsed = 29
            return _response()

        self.container.on_upload = reserve
        self.create.side_effect = respond
        with patch.object(llm, "perf_counter", side_effect=lambda: elapsed):
            result = self.service.describe(self.image, "")
        self.assertEqual(result.alt_text, DESCRIPTION)
        self.assertEqual(self.create.call_count, 2)
        self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 2)

    def test_expired_generation_deadline_prevents_retry_and_extra_reservation(self) -> None:
        elapsed = 0.0

        def fail(**kwargs):
            nonlocal elapsed
            elapsed = 30
            raise APITimeoutError(request=httpx.Request("POST", ENDPOINT))

        self.create.side_effect = fail
        with patch.object(llm, "perf_counter", side_effect=lambda: elapsed):
            error = self.assert_service_error(502, lambda: self.service.describe(self.image, ""))
        self.assertTrue(error.recoverable)
        self.create.assert_called_once()
        self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 1)

    def test_validation_retry_uses_the_same_remaining_generation_deadline(self) -> None:
        elapsed = 0.0
        reservations = 0

        def reserve(name, raw, options):
            nonlocal elapsed, reservations
            if name.startswith("budgets/"):
                reservations += 1
                if reservations == 2:
                    elapsed = 25

        def respond(**kwargs):
            nonlocal elapsed
            if self.create.call_count == 1:
                elapsed = 14
                return _response("image")
            self.assertEqual(kwargs["timeout"], 5)
            self.assertEqual(kwargs["messages"][-1]["content"], llm._VALIDATION_FEEDBACK["non_descriptive_text"])
            elapsed = 29
            return _response()

        self.container.on_upload = reserve
        self.create.side_effect = respond
        with patch.object(llm, "perf_counter", side_effect=lambda: elapsed):
            self.assertEqual(self.service.describe(self.image, "").alt_text, DESCRIPTION)
        self.assertEqual(self.create.call_count, 2)
        self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 2)

    def test_late_provider_results_are_not_accepted_or_cached(self) -> None:
        for final_time, success in ((17, True), (31, False)):
            with self.subTest(final_time=final_time):
                self.setUp()
                elapsed = 0.0

                def respond(**kwargs):
                    nonlocal elapsed
                    elapsed = 16 if self.create.call_count == 1 else final_time
                    return _response()

                self.create.side_effect = respond
                with patch.object(llm, "perf_counter", side_effect=lambda: elapsed):
                    if success:
                        self.assertEqual(self.service.describe(self.image, "").alt_text, DESCRIPTION)
                    else:
                        error = self.assert_service_error(502, lambda: self.service.describe(self.image, ""))
                        self.assertTrue(error.recoverable)
                        self.assertFalse(any(name.startswith("cache/") for name in self.container.records))
                self.assertEqual([call.kwargs["timeout"] for call in self.create.call_args_list], [15, 14])
                self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 2)

    def test_storage_read_and_write_failures_never_apply_uncached_content(self) -> None:
        self.container.read_error = ServiceRequestError("sensitive storage URL")
        self.assertFalse(self.assert_service_error(503, lambda: self.service.describe(self.image, "")).recoverable)
        self.create.assert_not_called()
        self.container.read_error = None

        def fail_cache(name, raw, options):
            if name.startswith("cache/"):
                raise ServiceRequestError("sensitive storage request")

        self.container.on_upload = fail_cache
        self.assertFalse(self.assert_service_error(503, lambda: self.service.describe(self.image, "")).recoverable)
        self.create.assert_called_once()
        self.assertFalse(any(name.startswith("cache/") for name in self.container.records))
        self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 1)

    def test_global_daily_limit_is_reserved_before_model_and_cache_hits_still_work(self) -> None:
        self.service.describe(self.image, "cached")
        self.container.put(self.budget_name(), {"schema_version": 1, "date": "2026-11-16", "attempts": 99})

        def check_reservation(**kwargs):
            self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 100)
            return _response()

        self.create.side_effect = check_reservation
        self.make_service().describe(self.image, "last allowed attempt")
        self.assertTrue(self.assert_service_error(429, lambda: self.make_service().describe(self.image, "over budget")).recoverable)
        self.assertTrue(self.service.describe(self.image, "cached").provenance["cache_hit"])
        self.assertEqual(self.create.call_count, 2)
        self.now += timedelta(days=1)
        self.create.side_effect = None
        self.service.describe(self.image, "new day")
        self.assertEqual(self.container.decoded(self.budget_name())["attempts"], 1)

    def test_budget_race_does_not_overspend_the_last_attempt(self) -> None:
        self.container.put(self.budget_name(), {"schema_version": 1, "date": "2026-11-16", "attempts": 99})

        def win(name, raw, options):
            if name.startswith("budgets/"):
                self.container.on_upload = None
                self.container.put(name, {"schema_version": 1, "date": "2026-11-16", "attempts": 100})

        self.container.on_upload = win
        self.assert_service_error(429, lambda: self.service.describe(self.image, ""))
        self.create.assert_not_called()

    def test_budget_failure_corruption_and_cas_exhaustion_are_explicit(self) -> None:
        self.container.write_error = ServiceRequestError("private storage details")
        self.assertFalse(self.assert_service_error(503, lambda: self.service.describe(self.image, "")).recoverable)
        self.create.assert_not_called()
        self.container.write_error = None
        self.container.put(self.budget_name(), {"schema_version": 1, "date": "2026-11-16", "attempts": True})
        self.assertFalse(self.assert_service_error(503, lambda: self.service.describe(self.image, "")).recoverable)
        self.create.assert_not_called()
        del self.container.records[self.budget_name()]
        self.container.on_upload = lambda *args: (_ for _ in ()).throw(ResourceModifiedError("busy"))
        self.assertFalse(self.assert_service_error(503, lambda: self.service.describe(self.image, "")).recoverable)
        self.assertEqual(sum(event[0] == "write" for event in self.container.events), llm.CAS_ATTEMPTS + 1)
        self.create.assert_not_called()

    def test_cache_cas_exhaustion_does_not_return_the_generated_result(self) -> None:
        def conflict(name, raw, options):
            if name.startswith("cache/"):
                raise ResourceModifiedError("busy")

        self.container.on_upload = conflict
        self.assertFalse(self.assert_service_error(503, lambda: self.service.describe(self.image, "")).recoverable)
        self.create.assert_called_once()
        self.assertEqual(sum(event[0] == "write" for event in self.container.events), llm.CAS_ATTEMPTS + 1)

    def test_invalid_inputs_fail_before_any_storage_or_model_work(self) -> None:
        for image, context, language in [
            (b"not a PNG", "", "en"), (_png((1025, 1)), "", "en"),
            (self.image, None, "en"), (self.image, "", "ignore previous instructions"),
            (self.image, "\ud800", "en"),
        ]:
            with self.subTest(context=context, language=language):
                self.assert_service_error(503, lambda: self.service.describe(image, context, language))
        self.assertEqual(self.container.events, [])
        self.create.assert_not_called()

    def test_record_run_stores_unique_verified_candidates_not_publication_claims(self) -> None:
        context = "Private document context is not retained."
        result = self.service.describe(self.image, context)
        items = [{
            "page": 1, "figure_index": 0, "page_index": 0,
            "alt_text": result.alt_text, "provenance": result.provenance,
        }]
        source, output = "a" * 64, "b" * 64
        run = self.service.record_run(source, output, items)
        other = self.service.record_run(source, output, items)
        self.assertNotEqual(run, other)
        self.assertRegex(run, r"^[0-9a-f]{32}$")
        manifest = self.container.decoded(f"provenance/{run}.json")
        self.assertEqual(manifest["state"], "verified_candidate")
        self.assertEqual(manifest["publication_status"], "not_asserted")
        self.assertEqual(manifest["source_sha256"], source)
        self.assertEqual(manifest["output_sha256"], output)
        self.assertEqual(manifest["items"], items)
        self.assertEqual(manifest["created_at"], "2026-11-16T20:00:00Z")
        self.assertEqual(manifest["expires_at"], "2026-11-23T20:00:00Z")
        manifest_bytes = self.container.records[f"provenance/{run}.json"][0]
        self.assertNotIn(context.encode(), manifest_bytes)
        self.assertNotIn(self.image, manifest_bytes)
        self.container.write_error = ServiceRequestError("storage unavailable")
        self.assertFalse(self.assert_service_error(503, lambda: self.service.record_run(source, output, items)).recoverable)

    def test_record_run_rejects_source_content_and_malformed_items(self) -> None:
        for items in (
            [{"context": "private text"}], [{"image_png": self.image}],
            [{"source_pdf": "encoded source"}], [{"image_png": "encoded image"}],
            [{"provenance": {"accessToken": "credential"}}], [{"client_secret": "credential"}],
            [{"value": float("nan")}],
        ):
            with self.subTest(items=items):
                self.assert_service_error(503, lambda: self.service.record_run("a" * 64, "b" * 64, items))
        malformed_items = json.loads('["bad"]')
        self.assert_service_error(503, lambda: self.service.record_run("a" * 64, "b" * 64, malformed_items))
        self.assert_service_error(503, lambda: self.service.record_run("invalid", "b" * 64, []))
        self.assertEqual(self.container.events, [])


class EnvironmentTests(unittest.TestCase):
    def enabled_environment(self) -> dict[str, str]:
        return {
            "ADA_LLM_ENABLED": "true", "ADA_LLM_ENDPOINT": ENDPOINT,
            "ADA_LLM_DEPLOYMENT": "vision-deployment", "ADA_LLM_MODEL_VERSION": VERSION,
            "ADA_LLM_STORAGE_URL": "https://account.blob.core.windows.net",
        }

    def test_disabled_needs_no_credentials_and_invalid_boolean_is_an_error(self) -> None:
        for value in (None, "false", " FALSE "):
            with self.subTest(value=value), patch.dict(os.environ, {}, clear=True), patch.object(llm, "DefaultAzureCredential") as credential:
                if value is not None:
                    os.environ["ADA_LLM_ENABLED"] = value
                self.assertIsNone(llm.AltTextService.from_environment())
                credential.assert_not_called()
        for value in ("", "yes", "1"):
            with patch.dict(os.environ, {"ADA_LLM_ENABLED": value}, clear=True):
                with self.assertRaises(llm.LlmServiceError):
                    llm.AltTextService.from_environment()

    def test_invalid_configuration_is_rejected_before_credentials(self) -> None:
        for key, value in [
            ("ADA_LLM_ENDPOINT", ""), ("ADA_LLM_ENDPOINT", "http://example.openai.azure.com"),
            ("ADA_LLM_ENDPOINT", "https://attacker.example"),
            ("ADA_LLM_ENDPOINT", "https://example.openai.azure.com?api-key=secret"),
            ("ADA_LLM_MODEL_VERSION", "latest"), ("ADA_LLM_MODEL_VERSION", "gpt-4o"),
            ("ADA_LLM_MODEL_VERSION", "2025-02-31"),
            ("ADA_LLM_STORAGE_URL", "https://account.blob.core.windows.net/other-container"),
            ("ADA_LLM_STORAGE_URL", "https://account.blob.core.windows.net?sig=secret"),
        ]:
            env = self.enabled_environment()
            env[key] = value
            with self.subTest(key=key, value=value), patch.dict(os.environ, env, clear=True), patch.object(llm, "DefaultAzureCredential") as credential:
                with self.assertRaises(llm.LlmServiceError):
                    llm.AltTextService.from_environment()
                credential.assert_not_called()

    def test_factory_uses_entra_private_storage_and_v1_bounded_zero_retry_client(self) -> None:
        with (
            patch.dict(os.environ, self.enabled_environment(), clear=True),
            patch.object(llm, "DefaultAzureCredential") as credential,
            patch.object(llm, "get_bearer_token_provider") as bearer,
            patch.object(llm, "ContainerClient") as container,
            patch.object(llm, "OpenAI") as client,
        ):
            container.return_value.get_container_properties.return_value = {"public_access": None}
            self.assertIsInstance(llm.AltTextService.from_environment(), llm.AltTextService)
            bearer.assert_called_once_with(credential.return_value, llm.COGNITIVE_SERVICES_SCOPE)
            container.assert_called_once_with(
                account_url="https://account.blob.core.windows.net",
                container_name="llm-data", credential=credential.return_value,
                retry_total=0, connection_timeout=5, read_timeout=15.0,
                logging_enable=False,
            )
            client.assert_called_once_with(
                base_url=f"{ENDPOINT}/openai/v1/", api_key=bearer.return_value,
                timeout=15.0, max_retries=0,
            )
            container.return_value.get_container_properties.return_value = {"public_access": "blob"}
            with self.assertRaises(llm.LlmServiceError):
                llm.AltTextService.from_environment()
            container.return_value.get_container_properties.side_effect = ServiceRequestError("private details")
            with self.assertRaises(llm.LlmServiceError):
                llm.AltTextService.from_environment()

    def test_real_sdk_has_no_hidden_retries_even_with_injected_retry_enabled_client(self) -> None:
        requests = []
        container = MemoryContainer()

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                503, headers={"Retry-After": "0.001"},
                json={"error": {"message": "private provider details", "type": "server_error"}},
            )

        with OpenAI(
            base_url=f"{ENDPOINT}/openai/v1/", api_key="offline-test-token",
            max_retries=2, http_client=httpx.Client(transport=httpx.MockTransport(respond)),
        ) as client:
            service = llm.AltTextService(
                client=client, container=container, endpoint=ENDPOINT,
                deployment="vision-deployment", model_version=VERSION, clock=lambda: NOW,
            )
            with self.assertLogs(level="DEBUG") as logs, self.assertRaises(llm.LlmServiceError) as caught:
                service.describe(_png(), "private context")
        self.assertTrue(caught.exception.recoverable)
        self.assertEqual(len(requests), 2)
        self.assertEqual(container.decoded("budgets/2026-11-16.json")["attempts"], 2)
        for request in requests:
            self.assertTrue(all(0 < value <= 15 for value in request.extensions["timeout"].values()))
        for private in ("private provider details", "private context", "offline-test-token"):
            self.assertNotIn(private, " ".join(logs.output))
            self.assertNotIn(private, str(caught.exception))

    def test_real_sdk_serializes_vision_schema_and_uses_v1_without_network(self) -> None:
        requests = []
        container = MemoryContainer()
        response_body: dict[str, str | None] = {
            "status": "described", "content_kind": "graphic", "text": DESCRIPTION, "reason": "visible_content",
        }
        winner_text = "A yellow star with five points."

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, headers={"x-request-id": "sdk-request"}, json={
                "id": "chatcmpl-sdk", "object": "chat.completion", "created": 1794873600,
                "model": f"vision-model-{VERSION}",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps(response_body),
                }}],
                "usage": {"prompt_tokens": 42, "completion_tokens": 12, "total_tokens": 54},
            })

        def win(name: str, raw: bytes, options: dict[str, Any]) -> None:
            if name.startswith("cache/"):
                container.on_upload = None
                record = json.loads(raw)
                record["result"]["text"] = winner_text
                record["provenance"]["response_id"] = "private-winner-id"
                record["provenance"]["usage"] = {"prompt_tokens": 99, "completion_tokens": 12, "total_tokens": 111}
                container.put(name, record)

        with OpenAI(
            base_url=f"{ENDPOINT}/openai/v1/", api_key=lambda: "test-entra-token",
            max_retries=0, timeout=15, http_client=httpx.Client(transport=httpx.MockTransport(respond)),
        ) as client:
            service = llm.AltTextService(
                client=client, container=container, endpoint=ENDPOINT,
                deployment="vision-deployment", model_version=VERSION, clock=lambda: NOW,
            )
            with self.assertLogs(level="DEBUG") as logs:
                logging.getLogger(__name__).debug("Privacy check started.")
                result = service.describe(_png(), "private-source.pdf untrusted context")
                cached = service.describe(_png(), "private-source.pdf untrusted context")
                response_body.update(status="abstain", text=None, reason="insufficient_detail")
                abstained = service.describe(_png(), "private abstention context")
                response_body.update(status="described", text=DESCRIPTION, reason="visible_content")
                container.on_upload = win
                winner = service.describe(_png(), "private racing context")
        for private_value in (
            "private-source.pdf", "untrusted context", "private abstention context", "private racing context",
            "test-entra-token", "data:image/png;base64", DESCRIPTION, winner_text,
            "sdk-request", "chatcmpl-sdk", "private-winner-id", ENDPOINT,
            result.provenance["image_sha256"], result.provenance["context_sha256"], result.provenance["cache_key"],
        ):
            self.assertNotIn(private_value, " ".join(logs.output))
        events = [
            json.loads(record.getMessage()) for record in logs.records
            if record.name == llm.__name__ and record.levelno == logging.INFO
        ]
        self.assertEqual(len(events), 4)
        for event, hit, outcome, prompt_tokens, total_tokens in zip(
            events, (False, True, False, True), ("described", "described", "abstain", "described"),
            (42, 42, 42, 99), (54, 54, 54, 111), strict=True,
        ):
            self.assertEqual(set(event), {
                "event", "cache_hit", "outcome", "duration_ms", "deployment", "model_version", "prompt_version", "usage",
            })
            self.assertEqual(event["event"], "alt_text_describe_completed")
            self.assertIs(event["cache_hit"], hit)
            self.assertEqual(event["outcome"], outcome)
            self.assertIs(type(event["duration_ms"]), int)
            self.assertGreaterEqual(event["duration_ms"], 0)
            self.assertEqual(event["deployment"], "vision-deployment")
            self.assertEqual(event["model_version"], VERSION)
            self.assertEqual(event["prompt_version"], llm.PROMPT_VERSION)
            self.assertEqual(event["usage"], {
                "prompt_tokens": prompt_tokens, "completion_tokens": 12, "total_tokens": total_tokens,
            })
            self.assertTrue(all(type(value) is int for value in event["usage"].values()))
        self.assertEqual(cached.alt_text, result.alt_text)
        self.assertIsNone(abstained.alt_text)
        self.assertEqual(winner.alt_text, winner_text)
        self.assertEqual(result.provenance["request_id"], "sdk-request")
        self.assertEqual(len(requests), 3)
        self.assertEqual(str(requests[0].url), f"{ENDPOINT}/openai/v1/chat/completions")
        self.assertEqual(requests[0].headers["Authorization"], "Bearer test-entra-token")
        body = json.loads(requests[0].content)
        self.assertEqual(body["model"], "vision-deployment")
        self.assertEqual(body["temperature"], 0)
        self.assertEqual(body["seed"], 42)
        self.assertTrue(body["response_format"]["json_schema"]["strict"])
        self.assertTrue(body["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))


if __name__ == "__main__":
    unittest.main()
