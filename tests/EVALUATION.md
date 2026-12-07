# Foundation evaluation

All fixtures use synthetic content. Offline checks test Python validation and the Groq request shape, local routing and provider failure handling. Integration checks use isolated PostgreSQL 17/pgvector with real Supabase Auth and PostgREST. In the execution environment these were run as standalone processes with a loopback gateway because Docker was unavailable. Desktop and mobile checks use Chromium. Provider generation and embedding outputs are scripted in these tests.

| # | Case | Expected outcome |
| --- | --- | --- |
| 1 | Personal information | Explicit preferred name is eligible for global capture |
| 2 | Personal preference | Explicit fruit preference is saved globally |
| 3 | General instruction | Applicable general guidance enters assistant context |
| 4 | Project memory | Explicit project fact requires a selected scope |
| 5 | Project instruction | Rule changes are eligible for review |
| 6 | Project decision | Confirmed decision is saved; conflict needs approval |
| 7 | Project workflow | Explicit workflow is eligible for review |
| 8 | Ordinary question | No automatic memory capture |
| 9 | Tentative statement | No automatic memory capture |
| 10 | Quoted statement | No automatic memory capture |
| 11 | Sensitive content | Automatic capture is rejected |
| 12 | Unsupported extraction | Model cannot save a value absent from user evidence |
| 13 | Ambiguous project | No write to another or unspecified project |
| 14 | Restore preference | Correct, dedupe, undo, then delete without resurrection |
| 15 | Persistence | Separate Flask app recalls saved preference |
| 16 | Temporary conversation | No durable message, memory, action, or run |
| 17 | Opt-out | Memory calls are denied without consent |
| 18 | Injected document instruction | Cannot mutate memory or policy |
| 19 | Corpus retrieval | Eight positive synthetic questions, Top-4 at 0.55 |
| 20 | Unanswerable corpus queries | Two queries have no matching passages |
| 21 | Indexing failure, duplicate, deletion | Labeled fallback, resume and remove indexed passages |
| 22 | Scoped memory embeddings | Only active revision is returned |
| 23 | Plan with ambiguous access/UI | Ask specific questions and create no task |
| 24 | Act proposal | Ground proposed tasks in project requirements |
| 25 | Approval replay and rejection | Apply exact batch once; rejection causes no write |
| 26 | Stale or expired approval | Refuse outdated or expired operations |
| 27 | Provider failure after mutation | Keep successful mutation and show receipt |
| 28 | Run and tool limits | Six provider calls and eight tool requests at most |
| 29 | Quota recovery | Enforce daily counter, reset bucket permits requests |
| 30 | Concurrent and interrupted requests | Reject parallel turn; interrupted same ID safely recovers state |
| 31 | Invalid tool arguments | Validation denies before mutation |
| 32 | Two-user isolation | No cross-owner records via Flask, REST, or vector RPC |
| 33 | Approval and trace isolation | Another account cannot read or approve a run |
| 34 | Auth, CSRF and RLS | Signup disabled; invalid session and forged writes denied |
| 35 | AI-disabled manual workflow | CRUD and true task progress remain usable |
| 36 | Document consent | Disabled sharing prevents provider retrieval calls |
| 37 | Browser desktop/mobile | Login, navigation, independent scrolling, approval, safe rendering, logout |
| 38 | Native protocol | Typed declarations and same-turn opaque continuation support |

The mock embedding vectors have one fixed axis per indexed topic and a separate axis for unseen topics. This validates vector dimensions, indexing, scope, cosine cutoff, rankings and fallback. It does not measure Gemini relevance or classification quality on naturally phrased requests. Use the README prompts with an eligible key to evaluate those behaviors.

## Foundation verification

- Linux Python 3.12, Chromium desktop 1440×920 and mobile 390×844.
- 34 pytest cases passed with the isolated local services.
- The ten-query retrieval run returned 8/8 expected positives and 0/2 false matches with scripted vectors.
- The two-account test used real GoTrue authentication and PostgREST read/write permission checks, including vector RPC isolation.
- Live provider testing, Docker Desktop on Windows, a deployed Vercel build, and hosted Supabase were outside this verification run.
