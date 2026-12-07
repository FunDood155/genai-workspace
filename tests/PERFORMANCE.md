# M06-WP-02 performance verification

The results below are historical measurements of the Gemini-generation baseline and its optimization. They predate the Groq migration.

Baseline `4e0b420812be84e49a841618e9b729d23b4d1252` and the optimized branch were measured in separate fresh loopback PostgreSQL 17.12 databases with pgvector, real GoTrue Auth and PostgREST. The same harness ran against both versions on Linux and Python 3.12. The fixtures included one project, ten tasks, and a populated conversation with eight saved runs. The benchmark omits browser rendering. It measures logical requests for eight expansions. A separate Chromium regression exercises actual button clicks.

The harness adds controlled delays of 8 ms per explicit SQL execute, 24 ms per physical PostgreSQL connection and 12 ms per Auth request. Scripted Gemini generation takes 60 ms per call. Each operation uses seven fresh application instances for the cold median and 20 samples for the warm median and nearest-rank p95. Cold samples reuse the already-issued Auth session and start with empty application pools. The baseline benchmark issues individual detail requests. The optimized benchmark issues the batched equivalent.

| Operation | Cold median before → after | Warm median before → after | Warm p95 before → after |
| --- | ---: | ---: | ---: |
| Project task-tab navigation | 260 → 176 ms | 182 → 73 ms | 198 → 84 ms |
| Create project task and follow redirect | 390 → 240 ms | 324 → 139 ms | 335 → 170 ms |
| Open populated conversation | 271 → 217 ms | 188 → 103 ms | 214 → 117 ms |
| Expand eight saved runs | 1,304 → 99 ms | 1,272 → 64 ms | 1,383 → 68 ms |
| One-call assistant turn | 796 → 351 ms | 801 → 283 ms | 819 → 311 ms |
| Two-call assistant turn with one tool | 1,274 → 477 ms | 1,260 → 412 ms | 1,286 → 461 ms |

Warm sample medians. Each pair is before → after. Explicit SQL counts exclude driver-issued BEGIN/COMMIT/ROLLBACK. SQL time measures explicit execute calls and does not include acquisition. Checkout time includes connection establishment on the baseline.

| Operation | Physical connections | Checkouts | Work transactions | Explicit SQL executes | Setup statements | SQL execute time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Navigation | 1 → 0 | 1 → 1 | 1 → 1 | 12 → 4 | 6 → 1 | 109 → 35 ms |
| Task and redirect | 2 → 0 | 2 → 2 | 2 → 2 | 20 → 7 | 12 → 2 | 180 → 60 ms |
| Conversation | 1 → 0 | 1 → 1 | 1 → 1 | 13 → 7 | 6 → 1 | 116 → 61 ms |
| Eight saved results | 8 → 0 | 8 → 1 | 8 → 1 | 80 → 3 | 48 → 1 | 722 → 27 ms |
| One-call turn | 6 → 0 | 6 → 4 | 5 → 3 | 58 → 20 | 30 → 3 | 520 → 177 ms |
| Two-call tool turn | 10 → 0 | 10 → 6 | 9 → 5 | 91 → 26 | 54 → 5 | 811 → 236 ms |

Warm checkout medians went from 27–273 ms total per operation to under 1 ms. Cold new connections ranged from 1 to 2 after optimization. One and two-call turns held one advisory lease each before and after. History detail and upstream Auth requests dropped from eight to one for the eight completed runs. Auth request counts for the other operations are unchanged, including both sides of the task redirect. Their warm Auth times were approximately 35–39 ms per request after optimization including the added delay. Gemini calls stayed at one and two, respectively.

The harness reports timings and counts only. Run it with locally configured `M06_TEST_*` variables as described in the README:

```bash
M06_BENCHMARK=1 python -m pytest -q -s tests/test_performance_benchmark.py
```

For a repeatable source comparison, copy that test into a detached baseline worktree and run the same command there with the same toolchain and equivalent fresh local database fixtures. `M06_BENCH_DB_MS=0` removes the simulated PostgreSQL network delay. No credential or prompt logging is added to the app.

### Compare against Mumbai

After the Mumbai move, start the baseline and optimized versions in turn using the **same Mumbai DSN, Auth URL, Gemini model, and settings**. Use a synthetic account or project. This comparison is separate from the isolated benchmark above. The loopback harness deliberately refuses hosted database or Auth URLs.

```bash
git worktree add --detach ../genai-workspace-before 4e0b420812be84e49a841618e9b729d23b4d1252
```

Use Python 3.12 with dependencies from each checkout and load the same private configuration via `python -m flask --env-file /absolute/path/to/your/private/.env --app app run --host 127.0.0.1 --port 5000`. Stop the first server before starting the second. In browser DevTools Network, capture the time to load a project task tab, create a synthetic task and complete its redirect, and open a populated conversation. For Gemini timing, reuse the same generation settings and test prompt in a fresh chat. Record one cold request and several warm repetitions, then compare medians. Include separate results for a simple answer and a scoped request that needs a tool. Keep the provider quota and approved test data in mind.

The Tokyo numbers were single reported observations across a different network path. Hosted application and live Gemini timings are still unmeasured by this work package.
