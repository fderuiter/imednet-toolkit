# Veeva Vault Clinical Operations connector

One-way sync of iMednet Subjects and Visits into Veeva Vault Clinical Operations
(CTMS), with dashboards and BI exports, driven from the `imednet` CLI and the
`imednet tui` terminal UI.

**Status: experimental.** It is built from Veeva's published API reference (v26.3) and
tested against a simulated Vault. It has not yet run against a real Vault.

## Decisions

| Topic | Decision | Why |
| --- | --- | --- |
| Direction | iMednet to Vault only | iMednet stays the source of truth; the connector never writes to iMednet. |
| Study, Study Site, Visit Definition | Linked, never created or changed | CTMS owns these. A Study Site needs a country and other data iMednet does not hold. |
| Subject, Subject Visit | Created and updated | This is the enrollment and visit data otherwise typed twice. |
| Matching key | `edc_id__v` = `imednet:<study>:<type>:<id>` | Veeva documents EDC ID as the unique identifier for EDC upserts. |
| Location | `imednet_workflows.veeva` | Reuses the workflows package; no sixth distribution to release. |
| Name | `veeva`, never `vault` | "Vault" already means the encrypted credential store in this repository. |

## Behavior

1. `imednet veeva setup STUDY` connects, finds the Vault Study, reads the Vault's own
   metadata, proposes the status map, and saves a mapping file with no credentials.
2. `imednet veeva check STUDY` verifies the mapping against live metadata, read-only.
3. `imednet veeva sync STUDY` previews every change. `--apply` is required to write.
4. `imednet veeva status STUDY` shows recent runs from the local history file.
5. `imednet veeva dashboard STUDY` saves one self-contained HTML file comparing both
   systems. It holds counts and Site names, never Subject identifiers.
6. `imednet veeva export STUDY --output-dir DIR` saves the Study's Vault records as CSV for
   BI tools. Text on Subject-level objects is masked by default. Objects a Vault does not
   offer are skipped and listed.
7. In the TUI, `v` opens the same preview for the selected Study, with a detail pane
   and a confirmation step before writing.

Each iMednet row gets one action:

- **create**: no matching Vault record.
- **link**: exactly one unlinked Vault record is the same Subject (same name and Site) or
  the same Visit (same Subject and Visit Definition, with no conflicting date). It is
  adopted by setting its EDC ID, instead of creating a duplicate.
- **update**: linked, with different mapped values. Only the changed fields are sent.
- **unchanged**: nothing to send.
- **blocked**: cannot be synced safely. The reason is shown and nothing is written.

Rows are blocked, not guessed, when a Site is not matched, a status has no mapping, a
match is ambiguous, a required value is missing, a value is too long, the Subject moved
Site (Vault has a separate transfer process), or the row was deleted in iMednet while it
is still live in Vault. An empty iMednet value never clears a Vault value.

## Safety

- Preview is the default. Applying asks for confirmation, or needs `--yes`.
- After login the session's Vault ID and DNS are checked against the mapping. Veeva warns
  that a login may silently land in another Vault.
- Creates are keyed upserts and updates address the record ID, so retries and re-runs
  cannot duplicate records.
- Batches hold at most 500 rows. Rows fail individually. Visits of a Subject that failed
  are skipped.
- Credentials come from the environment or a hidden prompt. They are never saved, and are
  redacted from errors.
- History stores record IDs and field names, never field values. Files are owner-only.
- A per-Study lock prevents two syncs running together.

## Out of scope

Veeva EDC (deferred by the product owner), Vault to iMednet, creating Studies or Sites,
eTMF documents, deletion in Vault, a web UI, and automatic scheduling (cron can run `sync --apply --yes`).

## Acceptance

- Preview sends no write request.
- Running `--apply` twice makes no change the second time.
- A failure in one row does not stop other rows, and the exit code is 1 if any row failed
  or was blocked.
- The full flow works offline with `--simulation`.
- Before "experimental" is removed: run setup, check, preview, apply and re-apply on a
  sandbox Vault, and confirm the default field names and status values there.

## Sources

Veeva Vault API v26.3 reference (authentication, create/upsert, update, object metadata,
picklists, VQL query, errors, rate limits) at <https://general.veevavault.dev/vault-api/>;
EDC ID and Subject fields at <https://clinical.veevavault.help/en/gr/48805/>; Subject Visit
fields in the 18R3 Clinical Operations data model release notes.
