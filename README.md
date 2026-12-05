# GenAI Agent Studio

A local productivity agent for Codomax Digital Solutions' Generative AI Internship, Module 05. Ask for a calculation, a forecast, or a multi-step workflow. The execution trace shows which tools Gemini requested, validated arguments, timings and results. Every proposed task, note or preference write waits for explicit approval.

## How the agent runs

```mermaid
flowchart TD
    Request["User task and matching preferences"] --> Gemini["Gemini chooses native functions"]
    Gemini --> Check{"Controller validates request"}
    Check -->|"Read"| Read["Calculator, clock, weather or SQLite"]
    Check -->|"Write"| Approval{"User decision"}
    Approval -->|"Approve"| Transaction["Atomic SQLite operation"]
    Approval -->|"Reject"| Result["Correlated tool result"]
    Read --> Result
    Transaction --> Result
    Result --> Gemini
    Gemini -->|"Final answer or run limit"| Trace["Answer and execution trace"]
```

The official Google GenAI SDK sends native declarations to `gemini-3.5-flash-lite`. Flask's Python controller dispatches functions from an explicit registry. It returns tool results to Gemini with the original call IDs and preserves model-returned continuation parts in process memory. The public UI and local SQLite traces contain observable events without private reasoning or provider continuation metadata.

The controller supports multiple calls in one model turn. It checks every call and requests one decision per write. SQLite atomically consumes the approval, applies the approved operation and stores the result. The browser and SQLite each guard against duplicate requests. Records and history survive restart. A browser refresh can reopen a pending approval in the same process. After a Flask restart, unfinished runs are marked **Interrupted**, pending approvals expire, and completed writes remain available for inspection.

| Tool | Permission and behavior |
| --- | --- |
| `calculate` | Read. Bounded decimal arithmetic using `+`, `-`, `*`, `/`, parentheses and percent literals such as `18%`. Includes a separate two-place half-up result. |
| `get_datetime` | Read. Current time in an IANA timezone, default `Asia/Kolkata`. |
| `get_weather` | External read. Geocoded today/tomorrow forecast with explicit place, local date, timezone, °C range and maximum precipitation probability when available. |
| `list_tasks` | Read. Filter by pending, completed or all. Returns up to eight results with IDs. |
| `create_task`, `complete_task` | Approval. Create a task or complete an existing ID. Completing an already completed task returns its stored status. |
| `search_notes` | Read. Literal keyword matches, with up to five bounded content excerpts. |
| `create_note` | Approval. Save a local note. |
| `list_preferences` | Read. Up to three preferences that match a keyword. |
| `remember_preference` | Approval. Store or update an explicit preference. |

For the conditional weather demo, Gemini must obtain a forecast before proposing a task. The server requires a validated minimum rain probability after a weather lookup, blocks proposals without a usable forecast or threshold, and blocks proposals below the threshold. A qualifying proposal still needs approval. The approval card displays the threshold Gemini supplied. Review it against your request.

## Local setup

Use **64-bit Python 3.12**. Commands and runtime tests used Python 3.12.16 on Linux. Binary dependency resolution passed for Windows x64 and Python 3.12.

```bash
git clone --branch feature/module-05-agent-studio https://github.com/FunDood155/genai-agent-studio.git
cd genai-agent-studio
py -3.12 -m venv .venv
source .venv/Scripts/activate
python -m pip install -r requirements-dev.txt
test -f .env || cp .env.example .env
python -m pip check
python -m pytest -q
python -m evaluation.run
python -m flask --app app run
```

On Linux or macOS, use `python3.12 -m venv .venv` and `source .venv/bin/activate`. Open [http://127.0.0.1:5000](http://127.0.0.1:5000). The UI shows the tool registry and local records with generation disabled.

For live Gemini, confirm the model's free-tier eligibility in your own Google AI Studio project. Add `GEMINI_API_KEY` directly to your local `.env`, set `AI_ENABLED=true`, and restart Flask. Gemini uses Minimal thinking, a 1,024-token output cap, one attempt, a timeout of up to 20 seconds, and up to six model calls or eight tool requests per run. The controller checks an approximately 90-second active budget between steps, excluding approval wait. Cancellation prevents subsequent work once in-flight calls return. Completed writes remain committed.

### Try a workflow

- **Calculator.** Ask “Calculate 18% GST on 2500 and give the total.” Inspect the function requests and results. GST is 450 and the total is 2950.
- **Multi-step write.** Ask “Calculate 18% GST on 2500, then save the total as a note.” Check the exact proposed value. Reject once, then rerun and approve. The verified-write section and note list show the actual result.
- **Memory.** Ask “Remember that my preferred programming language is Python,” then approve. Restart Flask and ask which programming language you prefer.
- **Conditional weather.** Ask for tomorrow's weather in Coimbatore, India and request a task to carry an umbrella if the maximum rain probability is at least 50%. Look at the date, probability and approval state. A live forecast may take either branch.

## Evaluation

```bash
python -m evaluation.run
python -m evaluation.run --live-weather
# Optional, with your own eligible Gemini key configured
python -m evaluation.run --live
```

The offline harness runs ten scripted Gemini scenarios with real, isolated SQLite operations and mocked weather HTTP responses. It demonstrates function request → validated arguments → actual result → model continuation, including GST, parallel calls, write rejection and replay, task completion, calculator-to-note, memory across restart, and weather branches at 70%, 30%, missing probability and API failure. Pytest also runs a mocked HTTP protocol round trip through the Google SDK. It checks the preservation of call IDs and opaque provider parts and confirms that those parts stay out of observable traces. These tests exercise the controller and SDK protocol. Live model tool selection requires the opt-in run or a browser smoke test.

The optional Gemini CLI smoke uses one isolated, bounded calculator run. The Open-Meteo smoke sends one geocoding request and one forecast request when the place resolves. Weather data by [Open-Meteo](https://open-meteo.com/) under [CC BY 4.0 and Open-Meteo's non-commercial terms](https://open-meteo.com/en/terms).

## Local data, safety and troubleshooting

- Flask binds to loopback. Use one process per `data/agent.sqlite3` file. SQLite keeps tasks, notes, preferences, approvals and traces. The repository ignores the database and its sidecars, virtual environments and local `.env` variants.
- The browser renders results as text. Flask uses trusted loopback hosts, a same-origin check and a session CSRF token on operations. The model has no general shell, SQL, filesystem or URL capability.
- Explicit saved preferences are separate from tasks and notes. The run starts with up to three matching preference records. Gemini may receive the prompt, those preferences, and results from requested tools, including bounded note excerpts. The weather adapter sends the necessary location and forecast fields to Open-Meteo. Keep confidential material out of prompts and saved records.
- Live location matches can be ambiguous. Specify a region or country, and inspect the resolved location. Missing forecast values stay unknown. The weather feature provides a lookup and a local task proposal.
- Approvals enforce write authorization. Verify the model's interpretation and use the SQLite-backed write outcomes and trace to confirm what ran. The app has no background scheduling or notification delivery.
- If the run cannot continue after a restart, inspect the trace before retrying. If the database is busy, close the other Flask process using it. If Gemini is disabled or quota-limited, the existing local records are still readable.

### Module progression and frameworks

| Project | Main workflow |
| --- | --- |
| Module 03 Chat Studio | Multi-turn generation with optional structured output |
| Module 04 Document Studio | Semantic retrieval and cited document answers |
| Module 05 Agent Studio | Model-directed tools, execution state, approvals and persistence |

The manual controller makes tool dispatch, session state and orchestration visible in plain Python. [Google ADK](https://google.github.io/adk-docs/) supplies a framework for these concerns, including tool interfaces, sessions and runner orchestration. This project keeps those abstractions explicit for the internship demo.

- [Gemini function calling](https://ai.google.dev/gemini-api/docs/function-calling) · [Thought signatures](https://ai.google.dev/gemini-api/docs/thought-signatures) · [Gemini 3.5 Flash-Lite](https://aistudio.google.com/docs/models/gemini-3.5-flash-lite)
- [Open-Meteo forecast API](https://open-meteo.com/en/docs) · [Geocoding API](https://open-meteo.com/en/docs/geocoding-api)
