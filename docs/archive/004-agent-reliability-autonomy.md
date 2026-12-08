# Handoff 004 · Agent reliability and permissions

Mindlo opens the Assistant after sign-in. The conversation groups work into a primary result, record links, exact reviews when required, and collapsed Execution details. The desktop keeps separate workspace navigation and conversation history. The mobile drawer provides both from a full-width chat. Existing Today, Projects, Tasks, Knowledge, Memory, and Settings routes remain available.

## Database and rollout

The [permission and indexing settings migration](../../supabase/migrations/20261208191907_persistent_agent_permissions.sql) follows the Handoff 003 dual-embedding migration. It changes only `workspace_private.settings`. Existing accounts keep their current mode and start with persistent agent consent off. Default approval, existing ownership policies and grants remain in place. Automatic indexing defaults on and is subject to AI and saved-context consent, embedding configuration, and provider quota.

1. Apply the pending migration to a disposable test database and exercise every policy using synthetic records.
2. For a hosted database, obtain separate authorization and apply only this migration once. Check the recorded migration names and actual columns. The earlier hosted entries may use different timestamp prefixes from their repository filenames.
3. Use Handoff 004 code after the schema update. Handoff 003 can use the expanded schema with the original policies. Before reverting the application after enabling Allow all, switch affected accounts to **Always request approval** while Handoff 004 is still running. Earlier code cannot select the new policy. Leave the additive columns installed.

| Mode | Effect |
| --- | --- |
| Always request approval | Uses exact review cards for protected writes. Existing automatic-memory consent and rules still govern routine capture. |
| Allow explicit low-risk actions | Persistent after explicit confirmation. Exact low-risk task and note creates qualify. Existing low-risk accounts continue with per-turn consent until they confirm. |
| Allow all | After explicit confirmation, the backend can perform supported, explicitly authorized operations. It still checks ownership, project scope, exact targets and fields, and current revisions. Exact named deletion can be permanent. |

Policy confirmation changes take effect when Settings saves. Each mutation reads current settings under a row lock. Existing approvals keep their own snapshots and expiry. Temporary chats have no write authority. Bulk deletion, cascading deletion of a nonempty project, permission changes, shell access, and arbitrary SQL are outside the agent's tools. Relative dates supported for autonomous validation include today, tomorrow, and explicit offsets in days. For other date phrases, give the exact date.

## Execution and recovery

Exact conditional task creation performs a scoped lookup under the same destination-project lock used by task writes. An approval repeats the absence check. Known commands, including **Show my tasks**, can return database-grounded results without a model call. The per-run ledger records outcomes from committed changes, current approvals, and pending work. A model promise or unsupported success triggers one repair attempt under existing budgets. Compound task mutations need evidence for the requested fields.

Labeled memory lists can be handled in five-item batches without regenerating the prompt. A turn handles up to 20 such items. **Continue** can finish unattempted labeled items using the original message as evidence. **Do it** can resume a uniquely identified recent, exact unfinished task create, conditional create, or exact correction. Work that was applied, declined, rejected, or still pending its approval retains its original outcome. Give a new explicit instruction for other incomplete model-interpreted actions. Draft recovery reuses the original request ID when checking a disconnected turn.

Processing still uses bounded local inference and the configured 4096 or 8192 context, with thinking off by default. Execution details show measured provider phases where available, database and embedding work, and turn persistence. Context overflow can still occur for very long prompts or several large tool responses. The assistant reports the limit and retains recorded work.

## Automatic indexing

After a document or memory change commits, Mindlo can attempt one document batch and one batch of up to five active memory revisions within the request budget. Progress can be incomplete if consent, capacity, time or the provider prevents the attempt. Knowledge and Memory retain manual retry. Document replacement invalidates obsolete passages. The active revision and provider-specific vector space drive retrieval. Existing Gemini and Nomic vectors remain separate. No background worker is required.

Windows setup still uses [the Ollama instructions](../LOCAL_SETUP.md#use-local-ollama-on-windows) and `python app.py`. Keep Ollama on loopback and use a single Flask process in local mode. For hosted inference, select `AI_PROVIDER=groq` and `EMBEDDING_PROVIDER=gemini` with their configured keys.

## Verification scope

Browser regressions exercise a desktop conversation with independently scrolling history and sidebar, a 1024-pixel laptop viewport, and a 390-pixel mobile viewport with a single drawer. They cover keyboard composition, pending review after reload, compact confirmed state after approval, mobile layout, and the local stream's sign-in and request-ID restoration.

A controlled isolated comparison used the existing-task conditional prompt with the same database fixture and a zero-delay scripted provider. The Handoff 003 median was 25.87 ms cold and 11.05 ms warm with one model call and 27 scripted tokens. Handoff 004 measured 20.85 ms cold and 8.91 ms warm with zero model calls. Handoff 003's scripted reply promised a check. Handoff 004 returned the actual lookup. These are local application measurements from five cold and twelve warm samples, with no real inference or end-user network latency. Actual Windows model reliability and cold/warm provider latency require a machine with the installed models.

## Suggested synthetic smoke test

1. Try the existing-task check from the Assistant and repeat it in a scratch project. Try an absent title in Approval mode, then explicitly enable Allow all and confirm that repeated checks leave one task.
2. Save a labeled memory batch and correct an exact preference. Compare the prior revision in Memory and verify the current value in a fresh chat.
3. Import the Lab Reference Guide, inspect its receipt, and search for the checkpoint by paraphrase. Follow the citation into the project document. Stop Ollama or disable automatic indexing to check the manual retry path.
