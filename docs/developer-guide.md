# Developer Guide

This guide covers setup, interfaces, implementation boundaries, and release-validation evidence. For an introduction and the browser walkthrough, start with the [project overview](../README.md). See the [changelog](../CHANGELOG.md) for customer-facing release notes.

This repository contains a standalone Python application that deterministically checks PDF files, applies a limited set of safe remediations, and verifies the resulting PDF with the same ruleset. The application, not the model, performs and verifies every PDF edit.

Deterministic auditing and remediation do not require an LLM, Microsoft Foundry, an external accessibility service, or an external audit report. AI requires an explicitly enabled backend and per-request consent; an audit never invokes the model.

## Architecture

```text
PDF intake
  -> deterministic PDF inspection
  -> structured findings
  -> local remediation plan
  -> deterministic remediation + optional validated AI Figure descriptions
  -> deterministic reinspection
  -> verified before/after report
```

The source PDF is the only remediation input. Audit JSON is an output artifact and is never accepted as executable remediation instructions.

Every audit report includes:

- Schema version
- Checker version
- Ruleset version
- Source filename
- Source SHA-256
- Page count
- Stable rule identifiers
- Structured findings
- A document evidence inventory
- Evidence and remediation guidance

Every remediation report includes:

- Source and output SHA-256 values
- Checker and ruleset versions
- Before and after summaries
- Planned and verified actions
- Rule-level outcomes
- A checker-to-remediator coverage inventory for all 34 deterministic checks
- Capability classifications: `automatic_deterministic`, `automatic_llm`, `not_yet_implemented`, and `out_of_scope`
- The evidence missing from each unfixed item; no mandatory human-review queue or sign-off workflow
- Explicit out-of-scope outcomes
- A complete WCAG 2.1 Level A/AA coverage matrix
- Explicit mappings from WCAG criteria to deterministic application checks
- Policy rationale and relevant W3C PDF technique identifiers
- Pre- and post-remediation checkpoints
- Four result states: pass, fail, not applicable, and out of scope
- Separate automated-result and coverage fields so an additional-review limitation cannot erase a deterministic pass or failure
- An automated determination that remains incomplete while deterministic failures remain and separately identifies out-of-scope coverage
- AI consent state, applied/unresolved/abstained Figure outcomes, per-item model/cache provenance, and a private verified-candidate manifest identifier when AI is requested

The numerical result is labeled an **automated accessibility score**. It measures the deterministic checks implemented by this application and must not be interpreted as a WCAG compliance percentage.

## Scope

The checker reports 34 Acrobat-aligned and deterministic validation rule areas covering:

- Document properties
- Page content and navigation
- Forms
- Alternate text
- Tables
- Lists
- Heading nesting
- Strict PDF structural parsing
- Declared language changes in structure elements

The rules are independently implemented with `pypdf`. They do not invoke or reproduce Adobe's proprietary checker, so results can differ where Adobe uses undocumented logic.

The remediator currently applies only these deterministic changes:

- Set or correct the default document language only when repeatable text-language evidence is sufficiently strong.
- Enable title display when a meaningful title already exists.
- Set structure-based page tab order when the existing structure tree passes local validation.
- Propagate an existing widget contents value (`/Contents`) into a missing or invalid tooltip (`/TU`) only when every affected tooltip has a validated descriptive source value. Mapping names (`/TM`) are never used as labels.
- Set `/MarkInfo /Marked` only when a structure tree, parent tree, existing structure elements, and marked-content coverage on every page already prove that the document is tagged.
- Normalize invalid structure-element language tags only when their language identity is unambiguous, such as `en_US` to `en-US`.

Every remediation run rejects an output if the page count changes, extracted text changes, an existing deterministic pass regresses, an applied action does not verify as passing, or a second remediation plan would make additional changes. When no safe action is available, the source bytes are copied unchanged. Candidates are verified in a temporary directory on the destination filesystem and atomically replace the destination only on success. Browser report generation also completes before replacing the previous output. A failed replacement upload leaves the previous session and download intact.

These are not whole-page pixel-preservation checks. AI changes additionally verify the exact Figure association, alternative, and normalized raster hash. Independent render comparisons remain future work. Capability counts describe implemented or planned repair areas, not applicable failures or applied actions; `automatic_llm` is one for `ACR-ALT-001`, not a claim that every image can be repaired.

The remediator does not:

- Invent document titles.
- Accept generic titles such as `PowerPoint Presentation` as meaningful.
- Accept placeholders such as `Scanned Document`, numbered scan names, or filename-like titles as meaningful.
- Generate semantic tags.
- Generate OCR text.
- Generate descriptions without opt-in or without a safe existing Figure/image association.
- Infer tables, lists, or headings from visual formatting.
- Alter visual contrast.
- Claim ADA, WCAG, PDF/UA, or Section 508 conformance.

Human and assistive-technology review remains necessary for semantic quality, reading order, usability, and complete conformance evaluation.

### Current validation behavior

The source checker is 2.5.2 (unchanged ruleset 2026.12.1 and schema 9). The deployment evidence below identifies verified hosted builds. Partial-coverage criterion passes are explicitly labeled **Pass (partial coverage)** in both reports. Bookmarks can satisfy multi-page bypass-navigation prerequisites, image-only/scan-suspect pages fail the OCR prerequisite even in a mixed document, and placeholder/filename titles and field labels are rejected more strictly.

Image inventory counts painted occurrences, including nested Form XObjects and inline images, rather than unused resource entries. `images`, `informative_images`, and `artifact_images` distinguish total painted occurrences from non-Artifact and explicitly decorative content. Existing Artifact markings exclude those images from the Figure-alt requirement, not from scanned-page detection. Figure alternatives must contain 4-1000 characters, include letters, and not be generic placeholders or filenames. These syntactic validators do not establish description accuracy. Malformed image-content inspection is reported as an input error, not silently counted as zero.

The audit records `extracted_text_sha256` over length-delimited, untrimmed page text, plus `text_extraction_errors`. Repairs compare those audit fingerprints rather than extracting text again. If extraction is incomplete, a changed candidate is rejected instead of claiming text preservation.

Title validation rejects technical filename identifiers even after a PDF is renamed. Unlike a blanket filename-stem rejection, a descriptive title may match a descriptive filename; this avoids filename-dependent results and follows PDF18's descriptive-title requirement.

Language detection normalizes regional detector codes and rejects script-inconsistent CJK results. Inconclusive Chinese detection does not invent a language: a missing `/Lang` remains a failure.

Semantic tagging, generated titles, OCR, broader machine checks, and stronger independent PDF validation remain unimplemented. A strict-parser pass is only partial structural-validation coverage; reading-order semantics and generated-description accuracy are not verified. See the [AI pilot boundaries](#optional-ai-alt-text-pilot-250) before enabling model use.

## Requirements

- Python 3.10 or newer
- Dependencies in [requirements.txt](../requirements.txt)

Run the following commands from the repository root.

Install dependencies:

```powershell
python -m pip install -r requirements.txt
```

For release validation, use stable Python 3.12, matching the production minor version, rather than a prerelease interpreter:

```powershell
py -3.12 -m venv .venv-release
.\.venv-release\Scripts\python.exe -m pip install -r requirements.txt
.\.venv-release\Scripts\python.exe -B -m unittest -v
.\.venv-release\Scripts\python.exe -m pip check
```

Workspace settings default to that environment for Python and the alternative Functions tasks. If VS Code has cached another selection, select the release interpreter explicitly. The ignored environment is local only. `pypdf==6.21.4`, `langdetect==1.0.9`, and `six==1.17.0` pin the PDF/detection baseline; `openai==2.54.0` and `Pillow==12.3.0` pin the AI client and image normalization. Other dependencies retain their existing bounded ranges, so this is not a full dependency lock. Record the actual runtime/dependency versions and deploy an immutable tested image.

## Run the browser workflow

```powershell
python pdf_accessibility_workflow.py
```

The workflow:

1. Starts a local HTTP server.
2. Accepts a PDF upload.
3. Runs the deterministic checker.
4. Displays the audit report.
5. Waits for explicit approval.
6. Builds a remediation plan from the same local audit; requests AI only if the optional consent checkbox is selected.
7. Writes a remediated copy without overwriting the source.
8. Rechecks the output and displays verified results.

The browser interface uses a shared dashboard across the upload, audit, and remediation steps. It includes drag-and-drop PDF selection, progress and error states, summary metrics, section navigation, detailed finding cards, verified before-and-after outcomes, and print or download actions. Audit and remediation reports provide **Home / New upload** at the top and **Home** at the bottom; both use the session-reset route so a new PDF can be selected immediately. The shared presentation layer is defined in [pdf_accessibility_ui.py](../pdf_accessibility_ui.py).

Use `--no-open` to prevent the browser from opening automatically:

```powershell
python pdf_accessibility_workflow.py --no-open
```

Uploads use temporary files during request parsing, audit, and remediation; source bytes and report content also remain in active-session memory. Application-owned remediated outputs are stored under `reports/remediated` until session reset, replacement by a new upload, or expired-session cleanup.

The default inactivity timeout is one hour. Cleanup is triggered by later browser requests, not a background timer, so the timeout does not guarantee deletion at exactly one hour. Set `WORKFLOW_SESSION_TTL_SECONDS` to change the timeout (minimum 60 seconds). A caller-specified `--remediated-output` is not deleted by session cleanup and must be managed by the caller.

## Run the checker

```powershell
python pdf_accessibility_audit.py "document.pdf" --no-open
```

Default outputs:

- `reports/audits/accessibility-report.html`
- `reports/audits/accessibility-report-<file_name>.json`

## Run remediation

Remediation accepts the source PDF directly:

```powershell
python pdf_accessibility_remediator.py "document.pdf" --no-open
```

Optional arguments:

```powershell
python pdf_accessibility_remediator.py "document.pdf" `
  --output "reports/remediated/document_remediated.pdf" `
  --report "reports/remediated/document-remediation.html" `
  --language "en-US" `
  --no-open
```

No audit JSON or third-party report is accepted as remediation input.

## PDF-only remediation API

The local workflow exposes `POST /api/remediate`. The request uses `multipart/form-data` with one field:

- `pdf`: source PDF, up to 20 MB

The endpoint audits, remediates, and verifies the PDF locally. It returns the remediated file as `application/pdf`.
The request body is read in bounded chunks. Oversized request bodies are consumed without being retained and return HTTP 413 consistently; the browser also rejects files above the configured limit before upload. Set `PDF_MAX_UPLOAD_BYTES` to change the default 20 MB limit.

Set `REMEDIATOR_API_KEY` to require the same value in the `X-Remediator-Key` request header. Leaving the setting empty is suitable only for local development.
The key is checked before body processing. Requests with a missing or wrong key are drained in bounded chunks without retaining their bodies before HTTP 401 is sent, including oversized requests. Live verification of the deployed build is recorded below.

The API key protects `/api/remediate`, not the browser upload workflow. It is not a substitute for deployment-level access controls. API source and output files use a temporary directory that is removed when request processing finishes.

For AI on an enabled deployment, send `X-Remediator-Allow-AI: true`. Omit it or send `false` for deterministic-only processing. Invalid values return HTTP 400; requesting AI without a configured backend returns HTTP 503. The API remains PDF-only; browser sessions can additionally download their action/provenance report at `/remediation.json`.

## Optional AI alt-text pilot (2.5.0)

### Supported edits and verification

The model describes pixels; it cannot edit PDFs or execute tools. Only existing Figures with an unambiguous page-level MCID and exact ParentTree ownership are eligible. Each Figure must paint exactly one complete, upright, non-Artifact raster XObject inside both MediaBox and CropBox, with approximately preserved aspect ratio. Cropping, reflection, skew/rotation, rotated pages, external graphics state, optional-content layers, stencil masks, missing/ambiguous associations, inline images, Form-scoped images, vector/grouped figures, and missing tag trees remain explicitly unresolved. These cases need a future renderer, not descriptions of potentially different raw pixels. Meaningful existing descriptions are preserved.

Safe Figures are processed independently. The checker now requires every informative raster occurrence to have a supported association before the document-wide Figure-alt check can pass; unsupported or unassociated images therefore cannot disappear behind partial AI progress. This conservative association check can leave existing grouped/transformed Figures failed even when their original descriptions are preserved.

Before any model call or budget reservation, reject normalized images with a side below 32 pixels, aspect ratio at least 20:1, or near-uniform color (each sampled color channel has at least 98% of pixels within eight levels of its modal value). Do not automatically mark them Artifact. Raster Figures covering at least 65% of the page require OCR and are never described by this service. The audit additionally flags those pages when fewer than 200 text characters were extracted; this conservative prerequisite can flag full-page photographs. An image-only/OCR-prerequisite failure feeds both 1.1.1 and 1.4.5; other images-of-text cases remain out of scope.

Inputs are normalized RGB PNGs of at most 1024 pixels per side, without copied image metadata; decoding rejects images above 20 megapixels. At most 4,000 characters of title/page-text context and the validated document/Figure language accompany each image. Document and image instructions are treated as untrusted content, not system instructions. This is a safeguard, not a guarantee against all prompt injection.

Strict structured responses undergo local description validation. Text-dominant content must abstain as `needs_ocr`; generated wording must not transcribe unverified image text/personal details, and digit-containing/quoted descriptions are rejected. Chart descriptions are qualitative in this no-OCR release; logo descriptions are limited to 125 characters. These syntactic/prompt guards cannot prove semantic accuracy. The effective language includes a planned document-language repair, unless the Figure declares its own language.

For accepted content, application code writes `/Alt`, re-audits, verifies unchanged page count and extracted text, checks each Figure's exact association/description/image hash, and persists provenance before atomically publishing the candidate. Exhausted recoverable generation attempts or daily budget produce explicit failed Figure outcomes while retaining verified deterministic work. Further generation stops after a recoverable failure. Cache/storage/provenance corruption, identity mismatch, and verification failures still preserve the previous output. A persisted **verified-candidate** manifest proves candidate verification, not that every later publication/download succeeded.

Browser previews are generated on demand from the active session's source bytes at `/figure-preview?index=N`; the Figure must appear in that session's AI results and have a safe binding. PNG responses are no-store and are not written into the JSON, Blob cache/provenance, or standalone HTML. Reset removes access to the source/previews. Generated actions and criterion completion are labeled `Generated and applied; accuracy not verified`.

Generated descriptions are applied automatically after opt-in; there is no mandatory review queue. Deterministic validation cannot establish semantic accuracy or complete accessibility. Qualified review remains necessary for conformance evaluation.

### Enabling and requesting AI

The standalone browser workflow, its PDF API, and the CLI support this feature. The alternative Azure Functions workflow remains deterministic-only.

The pilot App Service uses its existing managed identity with these nonsecret settings:

```text
ADA_LLM_ENABLED=true
ADA_LLM_ENDPOINT=https://aif-ada-poc-33f3poc.openai.azure.com/
ADA_LLM_DEPLOYMENT=alt-text-v1
ADA_LLM_MODEL_VERSION=2025-04-14
ADA_LLM_STORAGE_URL=https://stadaai33f3poc.blob.core.windows.net/
```

The storage setting is the service URL, not a container URL. The provider uses the private `llm-data` container. Omit `ADA_LLM_ENABLED` or set it to `false` to disable the backend. Invalid/incomplete enabled configuration fails explicitly rather than silently falling back. No model/API/storage keys are needed.

Users must separately select the initially unchecked consent box on the audit page, supply the API header above, or request CLI processing:

```powershell
python pdf_accessibility_remediator.py "document.pdf" --allow-ai --no-open
```

Without per-request consent, remediation stays deterministic even on an AI-enabled server. Local unit tests use test doubles and require no Azure access. Real private-endpoint testing must run inside the integrated VNet or an approved connected environment; do not enable public access for local testing.

### Limits, data handling, and observability

- At most eight eligible missing descriptions are selected per request, in Figure order; remaining Figures stay unresolved. Guarded images do not consume these slots. The document planning deadline is 90 seconds; an in-flight bounded provider request may complete after that deadline, but no later Figure generation starts.
- Two simultaneous AI remediations per application process, shared by browser and API. Excess requests return HTTP 429 before image decoding. This is not a distributed concurrency limit.
- A Blob ETag-controlled budget reserves at most 100 uncached model attempts per UTC day across instances sharing this container. Failed attempts are not refunded; cache hits remain available after exhaustion.
- Model generation has at most two attempts within a shared 30-second deadline, with retry on transient transport/408/429/5xx or targeted feedback on JSON/schema/content validation, not hidden SDK retries. Each attempt reserves budget; intervening budget-storage time consumes that deadline. Initial cache lookup and final persistence are outside it. Storage connection/read timeouts and retry counts remain bounded, but a synchronous transport that ignores its timeout cannot be forcibly cancelled.
- Figure outcomes expose a safe `reason_code` and `elapsed_ms` for attempted descriptions (including cache and retry time). Local validation failures also include a `validation_rule`. `validation_rejected` and `provider_rejected` allow later Figures to be processed. Repeated outages, service access failures, budget exhaustion or document limits stop later generation without discarding verified deterministic repairs. Cache, storage, model identity, provenance, and PDF verification failures remain fail-closed.
- Prompt v3 permits small visible-element counts for charts and graphics; it does not permit transcribing unverified values, years, quoted labels, or personal details. Logos remain limited to 125 characters and get length-specific feedback when rejected. The prompt change invalidates prior responses without changing the model-response schema.
- Private response caching lasts seven days. The key includes normalized image/context hashes, language, endpoint/deployment/model pin, prompt/schema versions, and explicit generation settings. Temperature zero and a fixed seed are recorded but do not guarantee identical generation after cache expiry. Prompt/schema contract changes must bump version constants. Conditional writes return the canonical winner on races. Context-independent logo alias reuse remains future work.
- Cache/provenance do not persist input images, page text/context, or source PDFs. They do persist generated text, hashes, language, model/prompt/schema identifiers, request/response identifiers, usage, and per-action outcomes.
- Private cache, provenance, and daily-budget blobs have seven-day lifecycle rules. Cache expiry is checked on reads; physical lifecycle deletion is asynchronous. Session reset deletes the browser output, not those blobs.
- Azure model processing/content filtering has its own [service data-handling terms](https://learn.microsoft.com/azure/ai-foundry/responsible-ai/openai/data-privacy); the app's seven-day Blob policy is not a promise of zero provider retention.
- The provider emits safe `alt_text_describe_completed` console events: outcome, duration, cache hit, deployment/model/prompt version, and numeric usage. No images, prompts, descriptions, source names, hashes, credentials, or raw provider errors are logged by this feature.
- Existing `send-to-log-analytics` diagnostics export `AppServiceConsoleLogs` into `log-ada-poc-33f3poc`. Usage describes the canonical returned response, including cache hits; do not sum it as new billed consumption. Use Azure model metrics for total token/cost monitoring, including failed/racing attempts.

### Azure resources and lifecycle

[infra/llm.bicep](../infra/llm.bicep) adds a private Foundry AI Services account/project/model deployment, private LRS Blob storage, two private endpoints, private DNS links, narrowly scoped app-identity roles, and storage lifecycle rules. It reuses the existing App Service, registry, VNet/subnets, identity, Key Vault, and monitoring. There is no Agent Service, AI Search, Cosmos DB, extra OCR service, or training pipeline.

The model is `gpt-4.1-mini`, snapshot `2025-04-14`, deployment `alt-text-v1`, regional **Standard in East US 2**, not a global deployment. Capacity is 100 (100,000 TPM / 100 RPM) within existing subscription quota, to accommodate bounded multi-image requests; this is pay-per-token rate quota, not reserved PTU billing. Burst throttling is still possible. Automatic upgrades are disabled and `Microsoft.DefaultV2` content filtering is enabled. The cache/provenance account `stadaai33f3poc` is in West US 2. Both services disable public networking and key authentication; the app has OpenAI User at AI-account scope and Blob Data Contributor at container scope.

The catalog labels this model **Legacy**, with inference retirement listed as **April 14, 2027**. Plan and evaluate a replacement before retirement; update the deployment and application model pin together, and rerun synthetic/live checks. Do not silently substitute a different model. Private endpoints/DNS, storage transactions, model tokens, and log ingestion add costs; daily attempt limits are workload controls, not a complete Azure spending cap.

To reproduce the infrastructure, review provider-level what-if before applying the group-scoped template. Existing VNet/subnet and identity parameters refer to the current pilot; they do not create replacement hosting:

```powershell
az deployment group create `
  --subscription 499bc654-f84c-46c2-952c-b30be508f78c `
  --resource-group rg-ada-remediation-poc-33f3poc `
  --name llm-pilot `
  --template-file .\infra\llm.bicep `
  --mode Incremental `
  --parameters `
    aiLocation=eastus2 networkLocation=westus2 `
    aiAccountName=aif-ada-poc-33f3poc projectName=ada-remediation `
    deploymentName=alt-text-v1 modelName=gpt-4.1-mini `
    modelVersion=2025-04-14 modelCapacity=100 `
    storageAccountName=stadaai33f3poc vnetName=vnet-ada-poc-33f3poc `
    privateEndpointSubnetName=snet-private-endpoints `
    appPrincipalId=99440b29-7a17-43f6-aaa6-e4a36ef98eb4
```

For application rollback, restore the previous verified image by exact digest. The 2.5.2 rollback target is the 2.5.1 digest below; 2.4.2 remains the non-AI baseline. To disable AI independently, set `ADA_LLM_ENABLED=false`. Neither action deletes private AI resources, their fixed networking costs, or retained derived content. Do not delete shared networking or existing hosting resources as part of application rollback.

## Local verification (2.5.2)

- 98 unit tests passed, including browser/API fallback and Figure-order regression tests. Pyright and dependency checks passed.
- All 173 available inputs were rechecked without AI against the retained 2.5.1 corpus: 172 succeeded, the same corrupt input failed, and every per-file result row matched. There were no repeatability or hash invariant failures and no criterion or repair-action changes.
- Offline replay used 17 synthetic cases and 15 bundled PDF copies from the December review. With mocked responses, 14 Figure alternatives applied to the seven letter copies after concise retries, and all eight scans remained guarded without a model call. The bundled copies are not byte-identical to the recorded live inputs; this does not establish live description quality or rerun the customer's exact 157-file set.

## Verified Azure deployment (2.5.2)

Deployed to the [existing pilot](https://app-ada-remediator-poc-33f3poc.azurewebsites.net) on December 29, 2026 (UTC):

- Application source commit: `41368d2d9ed6c123208144a1d6ec724b1269ce59`
- Image: `crpdfadastaging33f3.azurecr.io/pdf-ada-remediator:llm252-41368d2`
- Production digest: `sha256:cab3b086318dfe21d994beadfbeb48d44fc4f093858eed330ada5d2bdd4af19f`
- Application fingerprint: `225e7325e0ff4c2e128f2741c3239fe741fffb92b6b9416db81fe48a527666db`
- ACR production build `cc1a`; validation build `cc1b` passed all 96 production-compatible tests and matched all eight packaged source and requirements file hashes. The validation image was not deployed.
- The App Service runs the pinned digest with managed-identity image pull enabled. Existing registry, model, and cache roles were reconfirmed. No infrastructure, networking, credentials, or model configuration changed. The 2.5.1 digest remains available in ACR for rollback.

Live checks confirmed checker `2.5.2`, ruleset `2026.12.1`, and remediation schema `9`:

- The deterministic upload, audit, remediation and download flow produced identical bytes to the local result. Failed uploads preserved the previous download; reset and request guards behaved as expected.
- Synthetic shapes and a chart received descriptions. Repeating shapes used prompt version 3's cached description and produced identical bytes. A simpler chart was explicitly left undescribed.
- In a mixed synthetic PDF, the validator rejected a logo description for quoted text. The next Figure still received a description, the language repair was verified, and the unresolved logo kept WCAG criterion 1.1.1 failed.
- A page-sized raster was marked `needs_ocr` before generation. The AI checks preserved extracted text, image bytes, and page content streams; previews and remediated downloads were unavailable after session reset.

These are functional checks, not a measure of description accuracy. No customer PDF was sent to the model, and the customer's exact inputs have not been retested on Azure. The authenticated live API was not exercised; no API key was retrieved.

## Verified Azure deployment (2.5.1)

Deployed and verified December 2, 2026:

- Application source commit: `335b4614a94aa01add78372a26812cb30ad37ceb`
- Image: `crpdfadastaging33f3.azurecr.io/pdf-ada-remediator:llm251-20261202-b22d041`
- Production digest: `sha256:01b52f6cd14d14fa6fb093ead7ac6c5a1e076f8994fdae79edbbf1bb3cf7cac8`
- Application fingerprint: `b22d041f20517093eae9229ba31b7468ccf6ad575fb3891c40a29772c3ca2369`
- Checker `2.5.1`, ruleset `2026.12.1`, audit/remediation schema `9`
- Production ACR build `cc18`; exact-image validation build `cc19`
- Container Python `3.12.16`, pypdf `6.21.4`, OpenAI `2.54.0`, Pillow `12.3.0`, non-root UID `999`

All **94 local tests** and **92 production-compatible tests** passed, with zero Pyright errors/warnings and no broken package requirements. Only the two Git-dependent corpus-runner tests were excluded from the image suite. The validation child checked all eight packaged application/requirements hashes without replacing production modules; that child is not the deployment image.

The fresh deterministic corpus run used the same **173 available inputs and source hashes** as 2.5.0. **172 succeeded**, all five repeatability/hash/matrix invariants passed, and the same corrupt `pdf_files/sample_remediated.pdf` failed. The expected corrupt-input error makes the corpus command exit 1; there were no new processing errors. Evidence is in the ignored `reports/hardening-251-deterministic` directory.

Across **8,600 criterion outcomes**, the only changes were **58 results for 1.4.5 from out of scope to fail**, reflecting the newly mapped OCR prerequisite. All other criterion outcomes and every deterministic repair action were unchanged; both releases applied 57 language repairs. Sixteen document scores changed as a consequence of the stricter findings, not additional PDF edits.

The saved customer review contains 157 audit records, but none of their source hashes exactly matches the available 173-input manifest. This is **not a fresh rerun of the customer's exact 157 inputs**. Customer PDFs were not submitted for live AI testing.

Live checks against the exact deployed production digest passed:

- Health, checker/ruleset/schema, upload, audit, remediation, download matching local deterministic bytes, failed-upload preservation, reset-to-404, oversized browser upload (413), and oversized missing/wrong API-key requests (401).
- Ten distinct synthetic AI cases: shapes; Spanish with missing language; Spanish with incorrect language; solid image; page-sized raster; nine Figures; safe Figures plus an unassociated image; no consent; a smaller text-heavy form; and a chart containing numeric labels.
- Actual Spanish descriptions and their provenance used Spanish after language repair. The smaller form abstained with an OCR prerequisite; the chart received a qualitative description without numeric transcription. No semantic-accuracy guarantee is inferred from these examples.
- Nine eligible Figures produced eight applied descriptions plus one unresolved outcome, not HTTP 400. Mixed associations allowed two safe descriptions while keeping the document alt-text criterion failed.
- Shapes and eight-of-nine repeats used cached responses and produced byte-identical PDFs. Source thumbnails worked within the active session and returned 404 after reset. Every case preserved page count, extracted text and page content streams.
- Existing managed-identity roles, private AI/storage configuration and ACR pull remained unchanged. No infrastructure, networking, secrets, model deployment or role changes were made. The prior 2.5.0 digest is retained for rollback.

The authenticated live PDF API was not exercised because its existing key remains private; no key was retrieved. Its production-compatible tests and the live browser pipeline passed. Independent PDF rendering, semantic correctness and assistive-technology validation remain outside these functional checks.

Corpus metadata identifies the pre-commit HEAD (`bacc974`) and dirty worktree; the application fingerprint and packaged-file hashes identify the exact tested source. Later documentation-only commits do not change the running image.

## Historical verified Azure deployment (2.5.0)

Verified November 16, 2026 Pacific time (November 17 UTC):

<https://app-ada-remediator-poc-33f3poc.azurewebsites.net>

- Application source commit: `7b2773fcc6a08726757c970dbc59241df4e3bef2`
- Image: `crpdfadastaging33f3.azurecr.io/pdf-ada-remediator:llm250-20261116-22709a2`
- Deployed by exact digest: `sha256:b0e778d4006d78808a7988fc20ab27857360d288c91c297d311d51e51acc0a3f`
- Application fingerprint: `22709a201102d1ff8fb5549c723faaa89e5ec21a18504ab37a5764dcbb3a1a23`
- Checker `2.5.0`, ruleset `2026.11.3`, audit/remediation schema `8`
- Production ACR build `cc15`; exact-image validation build `cc17`
- Container Python `3.12.16`, pypdf `6.21.4`, OpenAI `2.54.0`, Pillow `12.3.0`, non-root UID `999`

The corpus metadata records the pre-commit HEAD and dirty worktree state; the application fingerprint identifies the exact validated source snapshot. Documentation-only commits after the source commit do not change the running image.

Validation evidence:

- All **71 local tests** passed on Python 3.12.10, including provider/cache/budget/privacy failures, Figure eligibility and preservation, browser/API consent, and concurrency errors. Pyright reported zero errors/warnings; syntax and dependency checks passed. Pylance MCP was unavailable, so no successful Pylance result is claimed.
- All **69 production-compatible tests** passed against the exact image above. Only the two Git-dependent corpus tests were excluded. Packaged application/requirements hashes matched the workspace; the validation child image did not overwrite application modules and was not deployed.
- All **173 available local corpus inputs** were rechecked without AI. **172 succeeded**, with zero repeatability/hash/matrix invariant failures and zero score, action, or criterion-outcome differences from 2.4.2 across **8,600 criterion outcomes**. The same corrupt `pdf_files/sample_remediated.pdf` failed in both releases; the corpus command therefore exits 1. This available-input set is not the customer's exact 157-file manifest. Final ignored evidence is in `reports/llm-250-final-deterministic`.
- Actual private-endpoint inference correctly described synthetic colored shapes, the chart's 2025/2026 values (30/50), and an image accompanied by an untrusted instruction. All three returned the verified model pin and produced byte-identical PDFs on a cached repeat.
- A separate eight-Figure synthetic document generated/applied eight descriptions, preserved text, passed the Figure-alt check, and produced identical bytes on an eight-cache-hit repeat. Nine eligible missing descriptions returned HTTP 400 before inference and preserved the preceding download.
- Real opt-out processing on an eligible document was byte-identical to the source. Missing tag trees and cropped images remained explicitly unresolved and unchanged. Browser accessibility inspection confirmed the consent checkbox is visible and initially unchecked.
- After worker warm-up, health/upload/remediation/download, failed-replacement preservation, reset-to-404, oversized browser uploads (413), and oversized missing/wrong API-key requests (401) passed. Download bytes matched local deterministic output.
- Existing Log Analytics received **22 safe completion events: 11 generations and 11 cache hits**, pinned to `2025-04-14`, from final live verification. All actual model inputs were synthetic; customer corpus files were never automatically forwarded to the model.

The positive authenticated API/AI transport is covered locally with a test double. Live inference used browser consent; the existing private API key was not retrieved. Auditing remains deterministic, and these checks do not certify description accuracy or accessibility conformance.

## Previous verified Azure deployment (2.4.2; rollback)

The preceding deterministic-only pilot was deployed and verified on November 16, 2026:

<https://app-ada-remediator-poc-33f3poc.azurewebsites.net>

- Application source commit: `256e75a481b115f285f87c753789c7ff181d6823`
- Image: `crpdfadastaging33f3.azurecr.io/pdf-ada-remediator:remed242-20261116-5285ad5`
- Digest: `sha256:8d5118408413d70f565da28025bbc4dd1dad3319cdba85b0824c85c6cae1d363`
- Application fingerprint: `5285ad59b560206163b1b99f2cf793b4d75e9a623dc6a00b03a407efcf7e29da`
- Checker version: `2.4.2`
- Ruleset version: `2026.11.2`
- Audit/remediation schema: `7`

Documentation-only commits after the application source commit do not change the running image.

Release validation:

- All 42 local tests passed on Python 3.12.10 with pypdf 6.21.4. Python syntax checks passed, and Pylance reported no errors in the changed production or test modules.
- ACR production build `cc11` succeeded. Exact-image validation `cc12` passed 40 production-compatible tests on Python 3.12.16 with pypdf 6.21.4 as non-root UID 999. The two Git-dependent corpus tests passed locally. Dependency checks and packaged-source hashes passed.
- The matched local corpus contained 173 unique inputs. Both 2.4.1 and 2.4.2 processed the same 172 readable PDFs and rejected the same pre-existing corrupt sample. Both CLI runs exited 1 for that known input error; the 2.4.2 run had zero invariant failures. Audit results, output bytes, source/output hashes, and criterion matrices were repeatable for all 172 successful inputs.
- Both releases applied 57 language repairs. No previously passing criterion regressed in the matched remediated-output comparison. Corrected image detection changed two criterion 1.1.1 results from not applicable to fail and three criterion 1.4.5 results from not applicable to out of scope. The source commit message contains all 50 per-criterion aggregates.
- This local corpus is not the customer's exact latest 157-file manifest. These counts describe automated checks, including partial coverage, not full WCAG conformance.
- Live health, upload, audit, approval, remediation report, download, and reset passed using a synthetic PDF. The report identified checker `2.4.2` and ruleset `2026.11.2`, with capability classifications and extracted-text-preservation verification.
- The live downloaded PDF's SHA-256 matched direct local remediation of the same input. Invalid and corrupt replacement uploads returned 400 and 422 while preserving that download; reset removed it and subsequent download returned 404.
- An oversized browser upload returned 413. Missing and wrong API keys with 25 MB bodies both returned 401 through the live Azure proxy.
- Authorized live API checks were not run because the existing API key is protected by private Key Vault access. No secrets, access rules, or networking were changed.

Only the existing App Service image configuration was updated and the app restarted. Managed-identity ACR pull access was retained; registry admin access remains disabled. The previous `remed241-6587756` image remains available for rollback. No infrastructure was provisioned, and no customer documents or generated corpus reports were committed.

## Previous Azure deployment (2.4.1)

The application source identified below was deployed and verified on November 9, 2026. Documentation-only commits after that source commit do not change the running image.

The staging/pilot App Service is available at:

<https://app-ada-remediator-poc-33f3poc.azurewebsites.net>

The 2.4.1 standalone browser workflow ran `pdf_accessibility_workflow.py` from the immutable container image:

- Image: `crpdfadastaging33f3.azurecr.io/pdf-ada-remediator:remed241-6587756`
- Digest: `sha256:31e15e4998fa3f988718211cd7e9d51119269f68bc514419f055f5826036b322`
- Application source commit: `6587756f70d015e9b152a821f542d0f8d5891394`
- Checker version: `2.4.1`
- Ruleset version: `2026.11.1`
- Audit schema: `6`

Release validation completed on November 9, 2026:

- All 36 local tests passed. The exact ACR-built production image additionally passed 35 production-compatible tests; only the Git-dependent development corpus-runner test was excluded from that container run.
- ACR build `ccx` succeeded using `Dockerfile.azure`. The pulled image ran as non-root `app` with Python 3.12.16 and pypdf 6.21.4; its dependency check passed.
- Live health, PDF upload, audit, approval, remediation report, download, and session reset succeeded using a synthetic PDF. The report exposed checker `2.4.1`, ruleset `2026.11.1`, and no-regression/idempotence checkpoints.
- The live downloaded PDF's SHA-256 matched direct remediation of the same input inside the exact production image.
- Missing and wrong API keys with 25 MB bodies both returned HTTP 401 through the live Azure proxy, not 502. A corrupt browser upload returned a readable HTTP 422.
- The local production-image API returned 413 for an authorized 25 MB body, 422 for a corrupt PDF, and 200 with the expected output hash for a valid PDF. Authorized live API checks were not run because the existing API key is protected by private Key Vault access; no secrets, access rules, or networking were changed.

The previous `remed24-984700f` image remains available for rollback. No infrastructure was provisioned or changed.

The deployment uses the existing App Service managed identity for ACR access. No customer corpus files or generated corpus reports are stored in this repository.

## Azure Functions

[function_app.py](../function_app.py) provides an alternative Azure Functions hosting surface:

1. Upload and deterministically audit a PDF.
2. Store the active job's source PDF in private blob storage.
3. Require the job token before remediation or download.
4. Re-audit the stored source immediately before remediation.
5. Return a verified remediated PDF.

The Azure Functions workflow does not call or depend on another checker application. The current pilot endpoint above uses the standalone App Service workflow rather than this Functions entry point.
Job blobs include an expiration timestamp. The [storage lifecycle policy](../.azure/storage-lifecycle-policy.json) is configured to delete job blobs more than one day after modification; actual deletion follows Azure lifecycle processing, not the metadata timestamp. Set `PDF_JOB_TTL_HOURS` to change that timestamp only, not the lifecycle policy. This storage behavior is separate from the standalone browser pilot's session handling.

## Previous release validation (2.4.1)

- Checker version: `2.4.1`
- Ruleset version: `2026.11.1`
- Audit schema: `6`
- Missing or invalid document `/Lang` values fail even when language detection is inconclusive.
- Mapped deterministic WCAG results are reported independently from additional-review coverage.
- Strict PDF structural parsing contributes a partial-coverage machine result for WCAG 4.1.1.
- Declared structure-element language tags contribute a partial-coverage machine result for WCAG 3.1.2.
- Remediation reports classify every deterministic check and state why automation is unavailable, what evidence is missing, and what a human should do.
- Existing structure metadata can be declared as tagged only when every page passes local marked-content coverage; this does not generate tags or establish full parent-tree integrity. Unambiguous structure-language tags can be normalized without guessing.
- Remediation verifies page-count preservation, no regression of existing passes, action success, and an empty second-pass plan.
- Visual and semantic criteria remain out of scope when the application lacks a reliable renderer, OCR comparison, passage detector, or visible-label association; they are not relabeled as passing.

Local validation completed on November 9, 2026:

- 36 automated tests passed; the modified production modules had no Pylance diagnostics.
- Of 174 unique available local PDFs, 173 readable files passed repeated audit/output, independent re-audit, idempotence, no-action byte-preservation, unchanged text/pages/content streams, and no-remediation-regression checks. One already-corrupt input was rejected before and after the changes.
- Source hashes were unchanged for all 173 readable inputs. Rendering/pixel comparisons were not performed.
- Local HTTP smoke tests returned 401 for 25 MB requests with missing or wrong API keys, 413 for an authorized 25 MB request, 200 for a valid PDF, and 422 with a readable error for a corrupt PDF. The valid response hash matched direct remediation.
- The available PDFs did not match the hashes in the latest 157-file customer manifest; these results are not a rerun of that exact corpus.
- Stricter checker rules can reduce pass counts compared with 2.4.0 by exposing prior false passes. This is separate from verifying that remediation itself does not regress a source pass under the same checker.
- These are historical 2.4.1 results, not a claim that the 2.4.2 corpus matches the customer's exact latest manifest.

## Deterministic behavior

For identical PDF bytes and the same checker and ruleset versions:

- Source SHA-256 remains identical.
- Findings and summaries remain identical.
- The same remediation plan is produced.
- Independent remediation runs produce byte-identical outputs.
- A second remediation pass produces no actions and preserves the first output byte for byte.
- A no-action remediation preserves the source byte for byte.

Generation timestamps differ, but repeated runs with the same runtime and dependency versions produce identical findings, WCAG matrices, remediation plans, and output hashes.

## Run an external corpus regression

Keep customer PDFs and manifests outside tracked repository content. A local ignored context folder is also acceptable. Point the generic runner at the corpus directory:

```powershell
python corpus_regression.py `
  --input-dir "C:\path\to\external-corpus" `
  --out "reports\corpus"
```

Use `--manifest "C:\path\to\manifest.json"` when only listed files should run. A manifest is a JSON list of relative paths, objects with a `file` property, or records whose first value is the relative path.

The runner audits and remediates every file twice and writes:

- One JSON record per source PDF
- `corpus-summary.json`
- `corpus-summary.csv`
- Git commit, dirty-worktree state, application-code fingerprint, Python, `pypdf`, `langdetect`, schema, checker, and ruleset versions
- Source hashes and audit, matrix, remediation-output, and reported-hash repeatability checks

The default `reports` directory is ignored by Git.

The CLI exits nonzero for processing errors or any failed repeatability/hash invariant. Each affected record lists `invariant_failures`, and the summary includes `invariant_failure_count`; a zero processing-error count alone is not a passing release gate.

## Tests

Run the complete test suite:

```powershell
python -m unittest -v
```

The tests cover:

- Stable 34-rule output
- Repeated deterministic audits
- Source hashing and contract versions
- Language match, mismatch, missing/invalid declaration precedence, insufficient-evidence, and remediation behavior
- Meaningful-title handling
- Placeholder and filename-like title rejection
- Correct not-applicable and out-of-scope classification
- Inherited form-field `/TU` validation
- Validated `/Contents` to `/TU` propagation with post-remediation verification, and rejection of `/TM` as a label source
- CJK script-consistency guards and regional detector-code normalization
- Marked-content coverage before structure declaration or tab-order repair
- Mixed text/image-only pages and bookmark-based bypass-navigation prerequisites
- Partial-coverage report labels and captioned tables
- Separation of automated WCAG outcomes from additional-review coverage
- Strict PDF structural-validation results
- Exact and oversized upload-body handling, including draining unauthorized API requests before HTTP 401
- Typed empty, corrupt, truncated, encrypted, and zero-page PDF errors
- Session expiration and application-owned output cleanup
- External corpus JSON/CSV and repeatability output
- Correct `/MarkInfo /Marked = false` handling
- Preservation of source structure and metadata
- PDF-only workflow and API behavior
- Verified remediation reporting

## Privacy

The [.gitignore](../.gitignore) excludes PDFs, generated reports, local settings, virtual environments, and machine-specific validation artifacts. The entire local `Evan Testing/` context folder is also excluded. Do not commit customer documents, correspondence, report outputs containing customer content, secrets, or credentials. Git exclusions are not a server-side data-retention policy; use the hosting-specific handling described above.

## Historical references

- [Technical change history](archive/technical-change-history.md): preserved engineering notes from before the customer-first documentation refresh; not a current capability specification.
- [September 2026 validation record](customer-validation/2026-09-21-accessibility-testing.md): the retired external-report integration only, not the current PDF-only workflow.

## Disclaimer

This tool performs automated accessibility screening and limited deterministic remediation. It does not certify legal or standards conformance and is not legal advice. Qualified human review and assistive-technology testing are required.
