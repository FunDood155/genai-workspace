# GenAI Workspace local setup

GenAI Workspace is the Module 06 capstone foundation for a private, project-aware productivity workspace. Track tasks and deadlines, keep notes and document knowledge, and use a Groq assistant that can remember durable preferences, help plan work, or propose changes for approval. Projects, tasks, notes, document import and keyword search work with AI disabled.

## Run locally on Windows with Git Bash

Install Git for Windows, Python 3.12, Node.js 22 or later, and Docker Desktop with its WSL 2 engine. Start Docker Desktop. Run the commands in Git Bash from the directory where you keep your projects.

```bash
git clone https://github.com/FunDood155/genai-workspace.git
cd genai-workspace
```

If you are setting up the foundation before it is merged, switch to `feature/module-06-foundation` with `git switch --track origin/feature/module-06-foundation` on a fresh clone. Run the remaining commands from the checkout containing `app.py`.

```bash
py -3.12 -m venv .venv
source .venv/Scripts/activate
python -m pip install -r requirements-dev.txt
python -m pip check

npx --yes supabase@3.5.0 start
npx --yes supabase@3.5.0 status
python scripts/provision_backend.py --local
cp .env.example .env
python -c "import secrets; print(secrets.token_hex(32))"
```

Use this Docker-backed stack for local development and disposable tests. The committed local configuration uses ports **55421** for the API, **55422** for PostgreSQL, **55423** for Studio, and **55424** for the local mail inbox. Startup applies the migration and empty seed. For a brand-new disposable test database, `npx --yes supabase@3.5.0 db reset --local` reapplies migrations and clears that local database. Preserve its contents if you have started making personal records.

Open `.env` in VS Code. Fill these values locally and leave AI off for the first run.

| Setting | Local value |
|---|---|
| `SUPABASE_URL` | The API URL from Supabase status, normally `http://127.0.0.1:55421` |
| `SUPABASE_PUBLISHABLE_KEY` | The Publishable key (or legacy anon JWT) reported by the local CLI |
| `DATABASE_URL` | `postgresql://workspace_backend:YOUR_DB_PASSWORD@127.0.0.1:55422/postgres` |
| `FLASK_SECRET_KEY` | The random hex string generated above |
| `COOKIE_SECURE` | `false` for local HTTP |
| `AI_ENABLED` | `false` for the initial manual smoke test |

Open **Authentication → Users** in [local Studio](http://127.0.0.1:55423). Add a user with a test email and password and enable email confirmation or auto-confirm as offered by Studio. Create a second user for isolation checks. Registration is disabled. An administrator can create users or reset passwords using the Auth admin API on this local stack. For an eventual hosted instance, configure your own Auth mail delivery and recovery redirects before enabling self-service recovery. The foundation uses one-hour access sessions. Sign in again when the session expires.

From the repository root with the virtual environment active, start the local server.

```bash
python app.py
```

Open [GenAI Workspace](http://127.0.0.1:5000). The local server binds to loopback with debug mode off. Sign in, create a project and two tasks, complete one task, and check that Overview reports **1 of 2 tasks complete**. Add a note and import a synthetic TXT file. Keyword search works immediately.

To start the same app with the Flask CLI, use this command instead.

```bash
python -m flask --app app run --host 127.0.0.1 --port 5000
```

### Enable the assistant and optional embeddings

Set `AI_ENABLED=true` and `GROQ_API_KEY` privately in `.env`. In Workspace Settings, enable AI processing and choose whether to share saved context, use memory or enable automatic capture. The legacy `GEMINI_MODEL` setting is no longer read.

GroqCloud model access is specific to the project and organization. Check the three IDs against the response from `GET https://api.groq.com/openai/v1/models` using your private key locally. In Git Bash, load the key without echoing it and pass the header on standard input to curl.

```bash
read -rsp "Groq API key: " groq_test_key; echo
printf 'Authorization: Bearer %s\n' "$groq_test_key" |
  curl --fail-with-body --silent --show-error --header @- https://api.groq.com/openai/v1/models
unset groq_test_key
```

| Model ID | When selected |
| --- | --- |
| `openai/gpt-oss-120b` | Plan mode, complex or ambiguous requests |
| `openai/gpt-oss-20b` | Routine requests |
| `qwen/qwen3.8-27b` | Routine requests, Preview availability |

Routing runs locally once per turn. A definitive first-request rejection for an unavailable routine model can move the turn to the other routine model once, subject to the same limits. Every attempt counts. If a test request hits a provider limit, wait for the window to reset. Account access and quotas must be verified in GroqCloud.

To smoke-test locally, use synthetic prompts. In Discuss, try a greeting and ask for the current time over a few separate turns until you see both routine model IDs in **Execution details**. Repeat in Plan with a plain planning request and a request that needs the current-time tool. Check for GPT-OSS 120B and a tool entry where applicable. Confirm the attempted and responding models in the trace.

Retain `GEMINI_API_KEY` only if you want to index text or use semantic retrieval. The existing `gemini-embedding-001` 768-dimensional vector version is preserved. With only a Groq key, the assistant still runs and Knowledge falls back to keyword search. Google may use free-tier embedding submissions to improve its products.

1. In a global discussion, send `I like apples more than oranges.`. Check for a global personal preference receipt and ask about the preference in a new chat. Correct it with `I now prefer oranges instead of apples.`. Inspect the revision history and try Undo.
2. Select a project created for synthetic tests. Send `Confirmed: use PostgreSQL.`, then ask a new chat in that project about the decision. A conflicting decision should need review. Global conversations omit project records.
3. Import synthetic requirements in project Knowledge. Choose **Index with Gemini**, then continue indexing each batch as needed. Search semantically and ask the project assistant for evidence with source IDs and line or page ranges.
4. In **Plan**, ask for a project dashboard without specifying its audience or location. Look for specific clarification questions and check that the task count stays the same.
5. In **Act**, ask for tasks based on saved requirements. Inspect the exact proposed batch, approve it once, and verify the tasks. Reject a second proposal and verify no new task was added.
6. Enable **Temporary chat** and send a preference. Leaving temporary mode clears its browser working history. It sends messages to Groq and increments usage, while durable conversation, memory, action and trace writes are disabled.

## Architecture

```mermaid
flowchart TD
    Browser[Browser] --> Flask[Flask workspace]
    Flask --> Auth[Supabase Auth]
    Auth -->|Verified account| Flask
    Flask --> DB[PostgreSQL and pgvector]
    Flask -->|Conversational requests| Groq[GroqCloud]
    Groq -->|Native function requests| Flask
    Flask -->|Optional text embeddings| Gemini[Gemini Embeddings]
    Flask -->|Exact approval and scoped writes| DB
```

- Workspaces use a verified Supabase Auth identity and a dedicated `workspace_backend` PostgreSQL login. Flask verifies the Auth access token through `/auth/v1/user`, then supplies that verified subject as transaction-local claims. The backend role has table-specific privileges, is subject to RLS, and never contains admin or service-role credentials. Authenticated Data API callers use their own JWT and have owner-scoped reads. They cannot write through the Data API or access private runs, approval state, policies or quota tables. All cross-record ownership relationships use composite foreign keys. Vector search is a security-invoker RPC.
- Settings independently control AI processing, sharing stored context, using memory, and automatic capture. Automatic memory uses native Groq function calls in the same turn. The server validates verbatim evidence, category and project scope. It stores only the active revision in retrieval, dedupes normalized keys and preserves revision history. Manual indexing can add an embedding to the active revision. Unindexed memory uses structured and text lookup. Deleting a memory removes its revisions and embeddings. Existing chat messages and reviewed action history remain.
- Project rules and general instructions are loaded in predictable order. Model-written text cannot change executable policy. Project decisions and rules use typed memory records. Reviewed changes appear as proposals until accepted. Temporary chats require no conversation record and can read scoped data only with saved-context consent.
- Global document search covers global documents. Project document search covers the selected project. Project assistant memory may also include global preferences and instructions. Indexed chunks use the same 768-dimensional version for document and query vectors, normalized for cosine similarity. Retrieval is top four with a default 0.55 cutoff, and keyword fallback is labeled. Imports retain extracted text and locators, with no storage bucket or original file. PDF OCR is outside scope.
- Native Groq tool execution is explicit and bounded. Per turn, the server allows six model calls and eight tool requests, and reserves a final generation call when feasible. Quotas count each provider request including embeddings, and use UTC windows. Business mutations require Act mode and an exact approval by default. The optional per-turn low-risk switch requires a matching explicit create request, such as `Create task Review keyboard access`. Policy changes and deletion use the manual UI.
- Approvals are scoped to the run and user, expire after 15 minutes, and resolve atomically. A per-account database lock serializes AI runs and approval execution. Repeated request IDs return the original run. Successful tool writes and their receipts commit together. An interrupted turn is marked failed on resubmission of the same request ID or through its execution details. Review recorded writes before making a new request. Assistant tool call IDs link results during a turn. Saved execution details record attempted and responding models with short routing reasons. Provider reasoning is excluded from the conversation and trace.
- Source, session and quota state assume short-lived Flask instances. There is no durable filesystem dependency. See the hosted setup notes below for the Vercel and Supabase configuration.

## Hosted Supabase and Vercel

For a fresh hosted database, apply the [foundation migration](../supabase/migrations/20261206000100_foundation.sql) with an administrative account. Enable sign-in for administrator-created Supabase Auth users and keep public sign-ups disabled. Provision a password for the existing restricted `workspace_backend` role through your hosted database administration workflow. The included provisioning script targets only the isolated loopback stack. Set the application connection to the restricted role over TLS through a suitable Supabase connection or transaction pooler. Use the Supabase publishable key in the app and keep administrative credentials in your database administration environment.

For Vercel, use the Flask entry point and CDN assets under `public/`, set `COOKIE_SECURE=true`, provide a stable `FLASK_SECRET_KEY`, and keep AI off until quota and provider eligibility are checked. Keep deployment credentials in the hosting environment.

Before releasing the Groq migration, set the intended environment's `GROQ_API_KEY` privately. Keep the optional embedding key if semantic retrieval is in use. Groq routing itself requires no schema changes.

For hosted semantic search, review and apply the [search function migration](../supabase/migrations/20261207184221_bind_search_passages_identity.sql) with the existing function owner after the foundation is present. The migration binds `auth.uid()` at definition time and uses the caller's privileges and RLS at runtime. If the hosted foundation was installed outside migration tracking, apply this file by itself after review.

To roll back the Groq app release, restore the prior deployment or code and its previous Gemini generation settings (`GEMINI_API_KEY`, `GEMINI_MODEL`, `AI_ENABLED`). Keep the same database. Existing conversations and vectors can be read by the previous application.

The global assistant requires the [Handoff 002 migration and release order](archive/002-global-assistant.md). The assistant uses automatic intent, while project-local chats remain available for private project memory. Hosted migration and deployment are separate actions.

### Use local Ollama on Windows

Run the commands in Git Bash from your checkout.

```bash
git fetch origin feat/003-local-ai-integration
git switch --track origin/feat/003-local-ai-integration
py -3.12 -m venv .venv
source .venv/Scripts/activate
python -m pip install -r requirements.txt
if [ ! -f .env ]; then cp .env.example .env; fi
ollama list
```

Open the Ollama desktop app and confirm its background service is running.
`ollama list` should show `qwen3:4b-q4_K_M` and `nomic-embed-text:v1.5`.
The workspace uses these installed tags directly.

Use the local Supabase stack above for synthetic acceptance. With Docker Desktop running, start it and bring the local database up to the checked-out migrations.

```bash
npx --yes supabase@3.5.0 start
npx --yes supabase@3.5.0 migration up --local
npx --yes supabase@3.5.0 status
```

Use your existing restricted local backend connection or provision it using the local-only instructions above. Add a confirmed synthetic test user in local Studio. If you use a shared hosted database, have the database owner apply the reviewed Handoff 003 migration separately before enabling either Ollama provider. Retain the existing Supabase URL, publishable key, and restricted `workspace_backend` connection. Keep credentials private.

Set these values in the checkout's `.env` and start a single Flask process.

```dotenv
AI_ENABLED=true
AI_PROVIDER=ollama
EMBEDDING_PROVIDER=ollama
OLLAMA_BASE_URL=http://127.0.0.1:11434
OLLAMA_MODEL=qwen3:4b-q4_K_M
EMBEDDING_MODEL=nomic-embed-text:v1.5
OLLAMA_NUM_CTX=4096
OLLAMA_THINK=false
OLLAMA_TIMEOUT=120
OLLAMA_TURN_TIMEOUT=240
COOKIE_SECURE=false
```

```bash
python app.py
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000), sign in, and enable AI processing in Settings. Turn on saved context and the memory options you want to test. All-local inference works with empty `GROQ_API_KEY` and `GEMINI_API_KEY`. The application still needs Supabase Auth and its database to work. Keep Ollama and Flask on loopback.

In Knowledge, import a synthetic text document, choose **Index with Nomic**, then use **Continue indexing** until all passages are ready. Use **Index active memory** on an active revision to enable semantic retrieval for that memory. Try a paraphrase with **Semantic search** and inspect the source title and locator. Existing Gemini vectors have their own index state. Keyword search works with Ollama stopped or `EMBEDDING_PROVIDER=none`.

To return to cloud inference, set `AI_PROVIDER=groq` and `EMBEDDING_PROVIDER=gemini`, restore the necessary private keys in the local config, and restart Flask. The three Groq routes resume automatically. Index documents and active memory revisions added or changed while using Nomic if you want those records to appear in Gemini semantic results. See the [Handoff 003 implementation notes](archive/003-local-ai-integration.md) for limits, migration and the Windows acceptance checklist.

### Handoff 004 permissions and receipts

Apply the [permission and indexing settings migration](../supabase/migrations/20261208191907_persistent_agent_permissions.sql) after the Handoff 003 migration. Settings defaults to review for business writes. To enable **Allow explicit low-risk actions** or **Allow all**, select the mode and its matching confirmation before saving. **Always request approval** restores the review flow. Automatic indexing has its own switch and still uses the selected embedding provider and available quota. See the [Handoff 004 runbook](archive/004-agent-reliability-autonomy.md) for recovery and rollback.

### Run the test suite

The offline cases run with `python -m pytest -q`. Set these additional variables for the isolated integration and browser tests. Use loopback URLs and the keys from the **local** Supabase status output.

```bash
export M06_TEST_URL=http://127.0.0.1:55421
export M06_TEST_DB='postgresql://workspace_backend:YOUR_DB_PASSWORD@127.0.0.1:55422/postgres'
read -rsp "Local publishable key: " M06_TEST_PUBLISHABLE; echo
export M06_TEST_PUBLISHABLE
read -rsp "Local legacy service_role JWT: " M06_TEST_ADMIN_KEY; echo
export M06_TEST_ADMIN_KEY
python -m playwright install chromium
python -m pytest -q -s
```

The admin key is used only by the test harness to create and remove synthetic Auth users. The app uses the publishable key and restricted database login. Integration tests issue actual Auth and PostgREST requests. The assistant and retrieval tests feed deterministic fake provider responses and vectors through the application and real database. See [the evaluation matrix](../tests/EVALUATION.md) for the cases and test boundaries.

### Performance and connections

The app opens bounded PostgreSQL pools on demand. Defaults allow **four short work checkouts** and **two separate AI lease checkouts per Python process**. A checkout waits up to three seconds before returning a retryable 503; idle connections retire after 60 seconds and physical connections cycle after at most 600 seconds plus active checkout time. The pool starts with zero connections. See the `DB_POOL_*` and `DB_LEASE_POOL_SIZE` variables in [`.env.example`](../.env.example). Leave headroom for other database clients and any additional worker processes or warm Vercel instances. The per-process limits do not set a deployment-wide connection cap.

Each work transaction sets the verified account claims, UTC timezone, timeouts and search path in one statement. The separate lease uses a transaction advisory lock across the AI turn. On a transaction-mode proxy this intentionally pins one backend connection for the lifetime of each admitted turn. All ordinary work checkouts are available to those turns, and provider calls run outside their work transactions. Prepared statements remain disabled for pooler compatibility.

Supabase Auth, Groq and Gemini embeddings each reuse a separate HTTP client. Bearer tokens and API keys are request-specific, upstream cookies are discarded, and protected requests continue to verify with Supabase Auth. Saved execution details are fetched on demand in bounded batches. Approvals and running turns are refreshed when opened.

For the measured results, methodology, and same-region comparison steps, see [performance verification](../tests/PERFORMANCE.md).

Official integration references: [Groq local tool calling](https://console.groq.com/docs/tool-use/local-tool-calling), [Gemini embeddings](https://ai.google.dev/gemini-api/docs/embeddings), [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing), [Supabase Local Development](https://supabase.com/docs/guides/local-development), [Supabase RAG permissions](https://supabase.com/docs/guides/ai/rag-with-permissions), [Vercel Python runtime](https://vercel.com/docs/functions/runtimes/python).
