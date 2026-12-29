# Release Notes

Customer-visible improvements to the PDF Accessibility Checker and Remediator. Version numbers below identify the application checker, not WCAG success criteria.

For current capabilities and limitations, see the [project overview](README.md). Implementation details and validation evidence are in the [developer guide](docs/developer-guide.md); earlier engineering notes remain in the [technical archive](docs/archive/technical-change-history.md).

## Checker version 2.5.2 - December 29, 2026 (UTC)

- Accept small counts of visible chart and graphic elements without enabling transcription of chart values, years, identifiers, or personal details. Keep logo descriptions short and use rule-specific retry feedback for invalid responses.
- Report local validation, provider rejection, provider unavailability and budget exhaustion separately. A rejected Figure no longer blocks later eligible Figures or discards verified deterministic repairs.
- Keep scan and text-document safeguards, language repair, verification, and the shared generation limits. Cache and provenance integrity errors still fail closed. The WCAG ruleset and audit schema are unchanged.

Deployed to the existing Azure pilot. Live checks verified deterministic downloads, a synthetic chart description, a repeat cache hit, and the scan guard. A rejected synthetic logo description did not block the next Figure or discard a verified language repair. Customer PDFs were not submitted for live AI testing.

## Checker version 2.5.1 - December 2, 2026

### AI safety and reliability

- Reject tiny, extremely thin, blank/near-uniform, and page-sized raster inputs before generation. Leave these unresolved rather than inventing descriptions or automatically declaring them decorative.
- Use the resolved document language when language repair is planned, while preserving explicit Figure language.
- Process safe Figures independently, up to eight per request. Keep unresolved image associations and OCR prerequisites failed; map image-only failures to 1.4.5 without claiming complete images-of-text coverage.
- Bound provider retries and validation feedback, record explicit generation settings, charge each attempt to the shared budget, and invalidate older cached descriptions through prompt/schema versions.
- Keep verified deterministic repairs when generation cannot complete; storage, cache, provenance, or verification errors remain transactional failures.
- Distinguish generated descriptions from verified accuracy, add session-isolated source thumbnails, disclose shared cache behavior, and avoid returning raw processing exceptions.
- Advance audit/remediation schema to 9 and ruleset to 2026.12.1.

This release does not add OCR, tag creation, title/bookmark generation, independent render comparison, or a semantic-correctness guarantee. General-image caching remains context-aware; context-independent logo reuse is not implemented.

Deployed and verified on December 2, 2026. All 94 local and 92 exact-image tests passed. The 173-input deterministic corpus retained 172 successes and the same known corrupt input, with zero invariant failures; 58 stricter 1.4.5 findings were the only criterion changes. Live deterministic checks and ten distinct synthetic AI cases passed.

## Checker version 2.5.0 - November 16, 2026

### Optional AI image descriptions

- Generate and automatically apply missing Figure alternatives after explicit opt-in, using a pinned regional Microsoft Foundry vision model. Audits and non-opted-in remediation remain deterministic.
- Restrict edits to safely associated existing raster Figures; preserve meaningful alternatives and report unsupported figures, missing tag trees, and model abstentions truthfully.
- Validate structured model responses and verify Figure associations, image hashes, page counts, and extracted text before publishing a changed PDF.
- Reuse private versioned responses and record action-level provenance, exposed through the browser's JSON report. Model/storage failures preserve the previous verified download.
- Add private managed-identity AI/storage infrastructure, seven-day derived-content lifecycle rules, an eight-image document limit, shared daily attempt budgeting, and bounded AI concurrency.
- Add browser consent, API `X-Remediator-Allow-AI`, CLI `--allow-ai`, and content-free operational telemetry.
- Advance the audit/remediation schema to 8 and ruleset to 2026.11.3.

This is a constrained alt-text pilot, not automatic tagging, OCR, title generation, or a semantic-correctness/conformance guarantee. The alternative Functions workflow remains deterministic-only.

Deployed and verified on November 16, 2026. Real AI/cache checks used synthetic inputs only; all available customer/local corpus regression checks remained deterministic-only.

### Documentation

- Simplify the project overview around trying the app, understanding results, current limitations, and file handling.
- Separate developer guidance and historical records from the customer-facing introduction.
- Organize release notes around changes that matter to users.

## Checker version 2.4.2 - November 16, 2026

### Stabilization before LLM integration

- Inspect painted images inside nested PDF Forms and inline content, exclude unused image resources, and respect existing Artifact markings for figure-alt applicability.
- Reject generic, filename-like, empty, and oversized figure descriptions. This checks basic description quality, not semantic accuracy.
- Publish output files only after verification succeeds, including extracted-text preservation. Failed replacement uploads or report generation preserve the previous verified download.
- Fail the corpus command when repeatability or hash invariants fail, not only when processing raises an error.
- Replace prohibited/manual-only repair classifications with deterministic, LLM, not-yet-implemented, and out-of-scope capabilities. No LLM repair is available yet.
- Clarify active-session source retention, resolve test-fixture type errors, and document a Python 3.12 release environment with the validated PDF dependency pinned.
- Advance the audit/remediation schema to 7 and ruleset to 2026.11.2. Older audit JSON schemas are rejected explicitly.

Pixel comparisons, broader structural validation, OCR, and LLM integration are not added by this release.

Deployed to the pilot on November 16, 2026. Live upload, remediation, verified download, failed-replacement preservation, session reset, and oversized-request handling passed.

## Checker version 2.4.1 - November 9, 2026

### Safer automatic fixes

- Require stronger evidence before treating an existing PDF structure as tagged or enabling structure-based navigation.
- Stop turning internal form mapping names into field descriptions; only use validated descriptive content.
- Reject language-detection results that conflict with the document's Chinese, Japanese, or Korean script.

### More accurate results

- Detect scanned or image-only pages even when other pages contain readable text.
- Recognize bookmarks when checking prerequisites for bypass navigation in multi-page documents.
- Reject more generic or technical-identifier titles, while allowing meaningful titles to match descriptive filenames. Renaming a PDF no longer changes its title result.
- Label partial-coverage passes explicitly and improve the accessibility of report tables.

### More reliable uploads

- Return an explicit unauthorized response for oversized API requests with missing or incorrect keys instead of a gateway error.

This build was deployed to the pilot on November 9, 2026. The upload-to-download workflow and oversized unauthorized requests were verified through the live site. These changes do not add LLM remediation, OCR, full structural validation, or semantic reading-order verification.

## Checker version 2.4.0 - October 28, 2026

### Clearer remediation reports

- Explain which detected issues have supported fixes, which need existing document evidence, and which remain outside the available automation.
- Verify that applied fixes succeed, existing automated passes do not regress, and repeating remediation adds no further changes.
- Preserve the original file bytes when no supported fix is available.

### Additional evidence-based repairs

- Add repairs for existing tagging declarations and unambiguous language-tag formatting. Version 2.4.1 subsequently tightened the tagging safeguards.

## Earlier updates

These highlights summarize earlier development; they are not new capabilities in the latest release.

- Establish a standalone PDF workflow that performs its own checks, applies supported fixes, and checks the output again, without requiring another tool's report.
- Add coverage reporting for all 50 WCAG 2.1 Level A and AA success criteria, with explicit limitations and separate not-applicable and out-of-scope results.
- Improve language, title, form-description, and PDF-structure checks, and stop treating missing content as an automatic pass.
- Add clearer errors for oversized, empty, corrupt, and unsupported PDFs, along with session expiration and cleanup.
- Improve navigation between upload, audit, and remediation reports.
- Remove speculative automatic tagging rather than claim that inferred structure was verified.

The [historical technical notes](docs/archive/technical-change-history.md) retain the original implementation-level change record.
