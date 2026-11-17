# PDF Accessibility Checker and Remediator

Find accessibility issues in a PDF, apply supported automatic fixes, and download a checked copy with a before-and-after report.

The application helps you understand what improved and which issues remain. It is an accessibility screening and repair tool, not a certification of compliance.

## Try the app

**[Open the test app](https://app-ada-remediator-poc-33f3poc.azurewebsites.net)**

The hosted pilot uses **checker version 2.5.0**, verified on November 16, 2026. This is the application's version number, not a WCAG success criterion.

1. **Upload a PDF** using the file picker or drag and drop. The default limit is 20 MB.
2. **Review the accessibility report** to see detected issues and coverage limitations.
3. **Choose to apply supported fixes.** Optionally select the initially unchecked Azure AI consent box for eligible Figure descriptions. The app creates a separate copy rather than overwriting your original.
4. **Review the results and download the PDF.** The app checks the output again and reports verified changes and remaining issues.
5. Use **Home / New upload** to clear the active session and start another document.

## What it can do today

- Check document properties, navigation, forms, image descriptions, and aspects of headings, lists, tables, and PDF structure.
- Apply supported fixes to language settings, title display, form descriptions, and navigation settings when sufficient evidence already exists in the document.
- Repair an existing tagging declaration when the required supporting structure is already present; this does not create missing tags.
- Show before-and-after findings and a coverage summary for the 50 WCAG 2.1 Level A and AA success criteria.
- Identify remaining failures and areas that the current automated checks cannot fully assess.
- Validate basic image-description quality and recognize painted nested/inline images and existing decorative markings.
- Preserve the previous result if a replacement upload or remediation fails; publish changed PDFs only after verification, including unchanged extracted text.
- Optionally generate and apply missing alt text for safely associated existing raster Figures, using Azure AI. Cache responses for repeatability and explain each AI outcome with downloadable provenance.

Not every detected issue can be repaired automatically. If no supported fix is available, the downloaded copy remains unchanged.

## Testing the AI pilot

Use only documents approved for upload and Azure AI processing. For a positive AI test, choose a PDF with existing Figure tags, clearly associated upright raster images, and one to eight missing descriptions. Every informative image in the document must have a supported, unambiguous Figure association; one unsupported image can prevent AI edits throughout the document.

1. **Establish a baseline.** Upload the original PDF, leave the AI consent box unchecked, and select **Yes, apply remediation**. Download the result before clearing the session. This uses deterministic repairs only.
2. **Test AI on the same original.** Select **Home / New upload**, upload the original again, and select the **Allow Azure AI** checkbox before applying remediation. Descriptions are applied automatically after validation; there is no separate approval queue.
3. **Review the actual descriptions.** In **AI alt-text outcomes and provenance**, compare each applied description with its image and document context. Check chart values, labels, and important relationships, not just the accessibility score. Meaningful existing alternatives should remain unchanged.
4. **Save the evidence.** Download the remediated PDF and the [JSON report](https://app-ada-remediator-poc-33f3poc.azurewebsites.net/remediation.json) in the same active browser session, before selecting **Home / New upload**. Review the PDF's appearance and reading experience in your accessibility tools as well.

An untagged scan or an unsupported Figure is a useful negative test: it should remain unresolved, not receive invented tags or a misleading description. A successful request can still leave accessibility failures when some targets are unsupported or the model abstains.

When reporting a problem, include the checker version, browser, time and time zone, whether AI was selected, the displayed error or provenance run ID, and the expected versus actual result. Share source PDFs, output PDFs, and reports only through an approved channel.

## Understand the results

| Result | Meaning |
|--------|---------|
| Pass | The implemented automated checks passed. |
| Pass (partial coverage) | The implemented checks passed, but they do not fully assess the requirement. |
| Fail | An implemented check found an issue. |
| Not applicable | The relevant content or feature was not detected. |
| Out of scope | The app does not have a supported automated assessment for this area. |

**The accessibility score is not a compliance percentage.** A passing automated result does not establish that a PDF is fully accessible or conforms to WCAG, PDF/UA, Section 508, or ADA requirements.

AI alt text is a constrained pilot:

- **Document limit:** at most eight Figures needing generated descriptions. More than eight rejects the AI request before any model calls; it does not process the first eight. Use deterministic-only remediation or a smaller PDF.
- **Shared limits:** 100 uncached model attempts per UTC day and two simultaneous AI remediations per application process. Busy or exhausted-budget requests return HTTP 429; leave AI unchecked to continue with deterministic repairs. Cached responses do not consume new generation attempts.
- **Unsupported inputs:** untagged scans, missing Figure associations, grouped/vector/inline/Form images, and cropped, mirrored, rotated, layered, or other unsupported presentations remain unresolved. The app does not describe potentially different raw pixels.

The current release does not generate document titles, semantic tags, or searchable text for scanned pages. It also does not fully verify description accuracy, reading order, visual contrast, or assistive-technology usability. Qualified accessibility and assistive-technology review remains necessary for a complete evaluation.

## Privacy and file handling

The browser workflow processes uploads in temporary storage and active-session memory. Remediated copies remain on the server until session reset or expired-session cleanup. Inactive sessions are eligible for cleanup after one hour by default; cleanup runs on subsequent browser requests, not at a guaranteed deletion time.

Download your result before selecting **Home / New upload**, which clears the session and removes its app-managed output. Audits and remediation without AI consent make no model calls. With consent, eligible images, document title, limited page text, and language are sent to the configured regional Azure model.

Generated descriptions and provenance are stored privately for seven days; physical deletion is asynchronous. Session reset does **not** delete this AI cache. The app does not store input images, page context, or source PDFs in that cache. Azure model processing/monitoring follows separate service data-handling terms; seven days is the app's Blob policy, not a promise of zero provider retention. Use only documents approved for upload and the selected processing in this shared test environment.

Local command-line tools and the alternative Azure Functions workflow have different storage behavior. See the [developer guide](docs/developer-guide.md) for details.

## Latest follow-up checks

November 17, 2026 (UTC), against the hosted 2.5.0 pilot:

- **29 focused local tests passed**, covering AI provider failures, cache/budget handling, safe Figure eligibility, consent, and preservation of the previous download.
- **Live deterministic workflow passed:** upload, audit, remediation, download matching local output, failed-upload preservation, session reset, oversized-upload rejection, and unauthenticated API rejection.
- **Three synthetic live AI cases passed:** colored shapes, a chart with values, and an image with untrusted instructions in page context. Each generated and applied a description, then reused it from cache; page count and extracted text were preserved, and cached repeats produced byte-identical PDFs.

These follow-up AI checks used synthetic PDFs, not customer documents. They are functional checks, not independent accessibility certification. See the [developer guide](docs/developer-guide.md) for the broader release tests, corpus results, and remaining validation limits.

## What's next

Expand beyond the initial vision-alt-text pilot only with stronger rendering/association support and appropriate validation. Generated titles, semantic tagging, OCR, broader assessments, and independent whole-page render comparisons remain future work; they are not included in this release.

## More information

- [Release notes](CHANGELOG.md) - customer-visible improvements by release.
- [Developer guide](docs/developer-guide.md) - local setup, command-line tools, API, technical coverage, deployment evidence, and testing.

This tool supports accessibility work; it does not provide legal advice or certify standards conformance.
