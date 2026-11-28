# Dementia Knowledge Governance Operations

## Authority and release rule

The dementia knowledge catalogue is separate from person-specific care information. The Living Care Record remains the only authoritative record for an individual. General education must never be promoted into a person's LCR automatically.

A source being listed in the catalogue does not mean it has been downloaded, reviewed, or approved. A source revision must be ingested as immutable text, reviewed, and linked to exact supporting excerpts. A knowledge item must then be reviewed against those exact source revisions before Companion can retrieve it.

**Do not approve clinical or caregiver guidance using an AI-generated review, a developer's self-declared qualification, or an unverified reviewer identity.** Review must be performed by a suitably qualified human who has checked the source, the item wording, the intended audience, the jurisdiction, limitations, and safety boundaries.

## Reviewer authorization

Approvals are disabled unless the deployment has a privileged environment variable named `DEMENTIA_KNOWLEDGE_REVIEWER_REGISTRY_JSON`.

Its value is a JSON object with a `reviewers` array. Example structure only; replace every value with a real, independently verified reviewer record:

```json
{
  "reviewers": [
    {
      "reviewer_id": "stable-internal-reviewer-id",
      "qualification": "exact qualification label",
      "credential_reference": "internal credential verification reference",
      "credential_verified": true,
      "verified_at": "2026-11-01T00:00:00+00:00",
      "valid_until": "2027-11-01",
      "active": true
    }
  ]
}
```

The registry is deployment-controlled, not caregiver-controlled. Before setting `credential_verified` to true, the responsible organization must verify the credential with the issuing body and retain its verification evidence under its own governance process. Do not place credential documents, license numbers, personal data, or secrets in Git. `verified_at` must be timezone-aware. `valid_until` must be a future date at the time of review. Disable a reviewer by setting `active` to false or removing the entry.

If the registry is missing, invalid, expired, or does not exactly match the supplied reviewer ID and qualification, review operations fail closed. Do not work around this control by inserting review rows directly into PostgreSQL.

## Source lifecycle

1. Retrieve source material from the canonical publisher URL in the source catalogue.
2. Preserve the exact text used for review in a UTF-8 file. Keep the file in the organization's controlled working environment; it need not be committed to this repository.
3. Ingest the text as a new immutable source revision. Record retrieval time, source version when available, extraction method, and publisher dates only when the publisher explicitly supplies them.
4. A qualified reviewer inspects the full source revision and records an approval or rejection with rationale and a review-due date.
5. Draft knowledge items must be concise, attributable, jurisdiction-aware, and limited to what the source supports. Every item must include exact supporting excerpts, applicability, and limitations.
6. A qualified reviewer checks the exact item content and its linked source revisions. Any change to source content or item content requires a new revision and review.
7. Only current, hash-valid, approved items with current source reviews are available to Companion.

### Publisher URL ingestion

For a catalogue entry whose canonical URL is controlled by the publisher, operators can fetch and extract its current HTML, PDF, or plain-text content directly:

```powershell
python scripts/dementia_knowledge_ops.py ingest-source-url --source-id who_isupport
```

Use the exact `source_id` shown by the `catalog` command. The fetcher only accepts HTTPS catalogue URLs, rejects redirects to a different publisher host and private/local IP literals, limits downloads to 10 MiB, and records the response ETag or Last-Modified value as the publisher version when available. HTML navigation, scripts, and page chrome are excluded from extracted text; PDF text is extracted page by page. Extraction failures and unsupported content types fail closed. The resulting source revision is immutable and **unreviewed**. It is not a knowledge item and is not available to Companion until the separate human source-review and knowledge-item-review steps succeed.

For a source that cannot be fetched automatically, operators may continue to use `ingest-source --file` with an exact publisher-downloaded text file and a documented extraction method. Never substitute generated or paraphrased text for the publisher's source content.

## Safety and freshness

- An approval is not a clinical validation of the person's condition.
- General education is never a person-specific assertion.
- NICE NG97 is a UK guideline. Do not publish it as U.S.-specific clinical guidance; label jurisdiction and applicability accurately.
- Do not turn a source summary into a diagnosis, medication instruction, treatment plan, or prediction.
- Sudden or significant changes must not be attributed automatically to dementia or aging.
- A review due date is a governance reminder, not evidence that the content remains current.
- When a source is superseded, the prior linked item is excluded from retrieval until it is reviewed against the latest source revision.
- If there is no current approved item for a question, Companion must say what it cannot source rather than fill the gap from model memory.

## Current catalogue state

The migration seeds fourteen knowledge domains and a small authoritative-source catalogue. It deliberately does not seed approved educational items. The repository does not contain an identified clinical reviewer or a verified credential registry, so no one should claim that the catalogue currently provides a clinically reviewed knowledge corpus.

## Operational acceptance

Before enabling approved items in a pilot:

- Every published item has an exact source revision, source excerpt, domain, evidence class, jurisdiction, applicability, limitations, reviewer identity, reviewer qualification, review rationale, review timestamp, and review due date.
- The reviewer credential is present in the privileged deployment registry and was independently checked.
- Retrieval excludes drafts, rejected items, overdue reviews, altered hashes, superseded source revisions, missing excerpts, and jurisdiction mismatches.
- Companion exposes publisher citations and keeps education separate from LCR evidence.
- PostgreSQL integration tests prove ingestion, approval, retrieval, expiry, supersession, and history persistence.


## Reviewer assignment and approval

Review is a two-step, privileged operation. A reviewer must first be assigned to the exact immutable source revision or draft knowledge item, using an active credential-registry entry. The assigned reviewer then records the decision against the exact content hash. A different registered reviewer cannot approve an item they were not assigned; expired assignments cannot be used. Reassignment closes the previous assignment and preserves its history.

Operator sequence: run the privileged command assign-review with the target type, exact target ID, registered reviewer ID and qualification, governance operator ID, assignment rationale, and due date. Then run review-source or review-item using that same assigned reviewer. Source revision approval and knowledge item approval remain separate decisions. Assignment does not approve content, and approval never makes the content part of an individual's LCR.
