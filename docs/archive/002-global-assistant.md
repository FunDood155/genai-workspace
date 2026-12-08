# Handoff 002 · Global-first assistant

## Release order

1. Include Handoff 001 through commit `0530b0ed9e6ec4249e6dd66af2be250f50c8a292`, then include Handoff 002. The live Mindlo foundation already exists. Its Handoff 001 semantic-search fix was recorded by Supabase as `20261208033915`. Leave those objects and migration history in place.
2. Review `supabase/migrations/20261208043831_global_assistant.sql` before applying it separately to an existing hosted database. For a fresh disposable database, run the foundation, 001 search fix, and 002 migration in filename order.
3. Deploy the application after the 002 migration. Configure `GROQ_API_KEY` and `AI_ENABLED` in the intended environment privately. `GEMINI_API_KEY` is optional for embeddings. Account availability and provider limits need a live check. Qwen 3.8 27B is a Preview model.

The migration uses a private default when adding the project column so existing projects retain their isolation, then changes the insertion default to owner-global access. Existing conversations keep their titles and scope. The new application expects the added columns and usage table. The 001 application can run with the added schema if the release needs to roll back. Leave the additive migration installed on rollback to preserve privacy choices, title state, and usage history. The original search RPC signature and 768-dimensional embedding version remain valid.

## Behavior and authorization

- New assistant chats are global. Optional project-local chats are available from Projects. A unique owned name or verified prior project receipt can set the target. Unassigned writes are available when the user clearly intends a new record without a project. Ambiguous targets require clarification.
- A project privacy flag limits the owning assistant's access to saved memory, decisions, rules and workflows. Ordinary project tasks, notes and documents remain discoverable with saved-context consent. Project instructions apply only to their related project. Global history and trace retrieval recheck current memory visibility. Applying a privacy change is serialized with an in-flight assistant turn.
- The server derives the effective mode. The optional legacy `mode` field is accepted, and a legacy Plan request can restrict capabilities. Explicit business changes require exact approval except the pre-existing per-turn low-risk create opt-in. Text confirmation refers back to a pending card. Approval expiry is 15 minutes. The server locks and rechecks record and project revisions before mutation and returns authoritative receipts.
- Empty projects can be deleted by exact approval. A project with tasks, notes, documents, memories or conversation history must be archived or have eligible records removed individually. The workspace preserves linked conversation histories. Assistant document imports accept user-pasted text. File uploads still use the file picker. Replacing text creates fresh extracted passages transactionally, keeps keyword search available, and leaves indexing for the user's existing indexing control.
- Internal tool and record IDs stay available for lookup, approval and audit. The assistant renders readable record names, project labels and source locators. Search trace links point to the original document in Knowledge.
- Title generation follows TARVX's bounded fallback, response validation and stale-write protection. Mindlo uses a separate browser-triggered request after the primary response, a one-time database claim, a light Groq model, and a conditional title update. It uses the first substantive user prompt and no retrieved records, and it preserves manual names and archived chats.
- Default daily user/workspace and workspace minute limits are 80/150/12. These keep a bounded sandbox below the suggested 200/300/15 baseline while allowing more ordinary private testing and title requests. Existing `AI_*_CAP` values override defaults. Title generation, Groq assistant attempts, and optional Gemini embeddings each reserve quota and are attributed by model and purpose. The settings page uses the account timezone for the daily UTC reset. Provider limits are separate and provider remaining quota is unknown.

## Verification map

| ID | Verification focus |
| --- | --- |
| 01 | Server-derived mode, read-only/hypothetical/mixed intent, model continuity |
| 02 | Exact project, task, note, document and memory operations; archive guard |
| 03 | Enter sends, Shift+Enter inserts newline, IME remains editable |
| 04 | First substantive title, deterministic fallback, rename protection |
| 05 | Durable exact proposal, refresh, approval, expiry and replay |
| 06 | Readable approval, source and memory labels |
| 07 | Names resolve existing tasks and their deadlines |
| 08 | Rename/patch uses update tools, with per-request and proposal deduplication |
| 09 | Documented bounded defaults and existing environment overrides |
| 10 | Observed attempts by model and purpose |
| 11 | Used and remaining application requests |
| 12 | Separate provider 429 and application limit feedback |
| 13 | UTC daily reset displayed in account timezone |
| 14 | Natural and explicit evidence-based capture |
| 15 | Multiple independently validated items |
| 16 | Recall-only guard and mixed correction |
| 17 | Rejected call deduplication and bounded final response |
| 18 | One text-only recovery for invalid Groq tool payload |
| 19 | Global instructions and named project evidence |
| 20 | Stable topic lookup and reviewed revisions |
| 21 | Safe error text and authoritative mutation receipts |
| 22 | Sage arrow, loading, accessible keyboard and mobile controls |
| 23 | Global conversation list and project-local entry through Projects |
| 24 | Global-first data discovery and project-level private memory |

Run `python -m pytest -q` for offline checks and use the loopback integration setup in [Local setup](../LOCAL_SETUP.md) for PostgreSQL, Auth, PostgREST and Chromium. Run the same suite against a local PgBouncer transaction endpoint to exercise pooled identities. Use synthetic provider fixtures. Test legacy project privacy, fresh migrations and the absence of backend `auth` schema usage in isolated databases.

After deployment, rerun the handoff's phase 4/5 functional acceptance with synthetic records. Verify Groq account model availability, memory visibility before and after a privacy toggle, keyword and semantic retrieval, approval reload, title generation, and failure behavior. Hosted latency and free-tier capacity need live measurements.
