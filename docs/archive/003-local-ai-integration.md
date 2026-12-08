# Handoff 003 · Local AI and agent execution

The optional developer runtime uses the installed `qwen3:4b-q4_K_M` for conversations, tools and titles, and `nomic-embed-text:v1.5` for semantic search. The default hosted configuration uses Groq with GPT-OSS 120B, GPT-OSS 20B and Qwen 3.8 27B, plus optional Gemini embeddings. Generation and embedding selection are independent. A local inference failure stays on the selected provider.

[Windows Git Bash setup](../LOCAL_SETUP.md#use-local-ollama-on-windows)

## Migration and data

The additive migration is [20261208085406_ollama_embeddings.sql](../../supabase/migrations/20261208085406_ollama_embeddings.sql). Apply it to the development database after the foundation, identity-bound semantic search, and global assistant migrations. Apply only this pending migration to an already-initialized hosted database, under separate authorization. Earlier migrations may be registered there under different timestamps.

| Property | Gemini | Ollama |
| --- | --- | --- |
| Version stored | `gemini-embedding-001:768:v1` | `nomic-embed-text:v1.5:768:prefix-v1` |
| Dimensions | 768 | 768 |
| Task preprocessing | Gemini retrieval task type | `search_document: ` for chunks and memory values, `search_query: ` for queries |
| Storage | Original embedding and version columns and existing invoker RPC | Separate nullable Nomic embedding and version columns on the same owned rows |
| Retrieval | Version-filtered cosine similarity | Version-filtered cosine similarity in the selected owner/project scope |

Both spaces reuse existing passage and revision IDs, ownership policies and cascade behavior. Text replacement replaces the corresponding passages. Memory search uses the active revision, and undo restores the earlier revision's vectors with that revision's text. New records have independent indexing state per provider. Nomic enforces matching returned model, count, dimensionality and finite nonzero vectors. Oversized inputs fail explicitly with truncation disabled. A failed network batch leaves existing vectors available. First-time indexing handles up to six passages per request. Reindex refreshes in six-passage provider batches and commits replacements together after all batches return usable vectors. There is no migration-time inference or reindex.

Local counters and run recovery metadata use the new schema. The counters use owner RLS and the restricted backend login, separately from cloud budgets. Keyword search remains available when embeddings are disabled, unavailable or lack a match. A cloud rollback can leave the additive migration installed. Switch the provider settings back or restore the 002 application while retaining Nomic vectors. Existing Gemini columns and RPC continue to work.

## Local execution

| Setting | Value and effect |
| --- | --- |
| Endpoint | HTTP loopback with an explicit port. Default `http://127.0.0.1:11434`. |
| Context | `4096` by default. Set `8192` only if useful on your machine. The client estimates the prompt, schemas, history, tool results and reserved output before requesting inference. |
| Thinking | Explicitly off for routine calls and titles. `OLLAMA_THINK=true` opts into thinking for complex or planning requests within the same output and time bounds. |
| Inference time | Default 120 seconds per local call and 240 seconds per turn, including tool use. The connect timeout is at most three seconds. |
| Output and residency | Up to 560 generated tokens per assistant request, 32 for title requests, and a five-minute model keep-alive. |
| Admission | One local inference sequence at a time in the recommended single Flask process. A concurrent request receives a busy response. Database work uses short transactions outside local inference. |
| Usage | Local attempts are counted separately by model and purpose. Any operation using a cloud provider still uses its hosted counters. |
| Progress | Native Ollama NDJSON is assembled and validated before using tool calls. The browser receives authenticated progress and a sanitized final result. A replay with the same request ID retrieves the original run and approvals. |

The browser saves a pending local draft in that tab for up to one hour, bound to the signed-in account and conversation. Temporary chat stays in memory only. If a submission reports expired authentication, use **Sign in again** and resend the same draft to check the original request. Sign-in and cookie lifetimes are unchanged.

The owner previously observed about 10–11 generated tokens per second with thinking disabled, including approximately 48 seconds for a 447-token roadmap. Those were standalone Ollama measurements. Actual cold load, tool workflows, warm latency and RAM use depend on the Windows machine, model residency, prompt, and concurrent workload.

## Windows acceptance checklist

1. Run the setup against a disposable database and use two synthetic accounts. Check **Settings** for local usage, then test a short greeting, a longer plan, closing and reopening a conversation, and a manually named title. Compare first and repeated requests after the five-minute idle window and while warm. Record elapsed time, model attempts, tool calls, load and generation duration, and Task Manager memory.
2. Create a project named **Python Learning Hub** and five tasks including **Revise Python fundamentals**, **Build a calculator** with a due date, and **Learn exception handling**. Ask for the three updates together using bullets and end with “Update the existing records without creating duplicate tasks.” Review the cards, approve one, reject one, refresh, and confirm the original deadline was the basis for the requested extension.
3. Ask: “Under Python Learning Hub, save a note titled ‘Python Quick Reference’. Also import a text document titled ‘Study Schedule’ using the following exact content:” and supply a synthetic fact. Approve and index the document, search for the fact by paraphrase, and check the citation and locator. Try a combined read and write request and confirm the read answer appears alongside the review card.
4. Capture five independent global preferences and five project facts. Recall them in a fresh chat, revise one, then use **Forget** on an exact topic and verify review is required. Enable project-private memory, compare Global Assistant and the project assistant, and verify the second account cannot retrieve either user's data.
5. Submit a turn twice through a disconnect or expired sign-in and confirm the original approval or receipt appears once. Test temporary chat, stop and restart Ollama, turn AI off and verify manual pages, then switch back to Groq/Gemini and verify cloud route and index labels. Actual cloud smoke testing requires authorized credentials and available provider quota.

Native protocol references appear in the [Ollama chat documentation](https://docs.ollama.com/api/chat), [tool-calling examples](https://docs.ollama.com/capabilities/tool-calling), and [embedding documentation](https://docs.ollama.com/api/embed).
