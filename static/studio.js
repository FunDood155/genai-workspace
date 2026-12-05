"use strict";

const byId = (id) => document.getElementById(id);
const promptField = byId("prompt");
const historySelect = byId("history");
const csrf = document.querySelector('meta[name="studio-csrf"]').content;
const activeStates = new Set(["running", "awaiting_approval"]);
const statusText = {
  running: "Running", awaiting_approval: "Awaiting approval", completed: "Completed",
  failed: "Failed", cancelled: "Cancelled", interrupted: "Interrupted", limit_reached: "Limit reached",
};
const eventText = {
  started: "Run started", memory_loaded: "Matching preferences", model_response: "Model responded",
  tool_requested: "Tool requested", tool_result: "Tool result", awaiting_approval: "Approval required",
  approved: "Write approved", rejected: "Write rejected", completed: "Run completed",
  failed: "Run failed", cancelled: "Run cancelled", interrupted: "Run interrupted", limit_reached: "Limit reached",
};
let generationAvailable = false;
let working = false;
let currentRun = null;
let activeRunId = null;
let polling = false;
let pollTimer;
let operationVersion = 0;
let draftRequest = null;

function element(tag, content, className) {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  if (className) node.className = className;
  return node;
}

function notice(id, message) {
  const node = byId(id);
  node.textContent = message || "";
  node.hidden = !message;
}

async function api(path, data) {
  const options = { cache: "no-store" };
  if (data !== undefined) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json", "X-Studio-CSRF": csrf };
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  const body = await response.json().catch(() => null);
  if (!body || !response.ok) throw new Error(body?.error || "The local app did not return a usable response.");
  return body;
}

function controls() {
  const active = Boolean(activeRunId);
  byId("run").disabled = !generationAvailable || working || active || !promptField.value.trim();
  historySelect.disabled = working;
  byId("approve").disabled = working;
  byId("reject").disabled = working;
  byId("cancel").hidden = !currentRun || !activeStates.has(currentRun.status);
  for (const button of document.querySelectorAll("[data-example]")) button.disabled = working;
}

function panel(label, content) {
  const details = element("details", undefined, "panel-item");
  details.append(element("summary", label), content);
  return details;
}

function renderTools(tools) {
  byId("tools").replaceChildren(...tools.map((tool) => panel(
    `${tool.name} · ${tool.write ? "Approval" : "Read"}`, element("p", tool.description, "hint"),
  )));
}

function renderRecords(data) {
  const container = byId("records");
  const opened = new Set([...container.querySelectorAll("details[open]")].map((item) => item.dataset.category));
  container.replaceChildren();
  for (const [key, label] of [["tasks", "Tasks"], ["notes", "Notes"], ["preferences", "Preferences"]]) {
    const rows = element("div");
    if (!data[key].length) rows.append(element("p", `No saved ${key}.`, "hint"));
    for (const record of data[key]) {
      const row = element("div", undefined, "record");
      row.append(element("strong", record.title || record.key));
      if (key === "tasks") {
        row.append(element("p", `${record.status}${record.due_date ? ` · Due ${record.due_date}` : ""}`, "hint"));
        if (record.description) row.append(element("p", record.description, "text"));
        row.append(element("p", record.id, "hint text"));
      } else {
        row.append(element("p", record.content || record.value, "text"));
      }
      rows.append(row);
    }
    const details = panel(`${label} · ${data.counts[key]}`, rows);
    details.dataset.category = key;
    details.open = opened.has(key);
    container.append(details);
  }
}

function renderRun(run) {
  currentRun = run;
  byId("welcome").hidden = Boolean(run);
  byId("run-content").hidden = !run;
  if (!run) {
    byId("trace").replaceChildren();
    byId("metrics").textContent = "Tool activity appears during a run.";
    controls();
    return;
  }
  byId("run-status").textContent = statusText[run.status] || run.status;
  byId("run-prompt").textContent = run.prompt;
  byId("run-summary").textContent = run.summary || "";
  renderWriteOutcomes(run.events);
  const approval = run.approval;
  byId("approval").hidden = !approval;
  if (approval) {
    byId("approval-effect").textContent = `${approval.tool} · ${approval.effect}`;
    byId("approval-arguments").textContent = JSON.stringify(approval.arguments, null, 2);
  }
  const usage = Object.entries(run.usage).map(([metric, count]) =>
    `${count.tokens} ${metric} tokens${count.reported_calls < run.model_calls ? " (partial)" : ""}`);
  byId("metrics").textContent = [
    `${run.model_calls} model calls`, `${run.tool_calls} tool requests`, ...(usage.length ? usage : ["Tokens unavailable"]),
  ].join(" · ");
  const trace = byId("trace");
  const existing = new Set([...trace.querySelectorAll("[data-event-id]")].map((node) => node.dataset.eventId));
  if (trace.dataset.run !== run.id) {
    trace.replaceChildren();
    trace.dataset.run = run.id;
    existing.clear();
  }
  for (const event of run.events) {
    if (existing.has(String(event.id))) continue;
    const title = [eventText[event.kind] || event.kind, event.tool,
      event.data.duration_ms != null ? `${event.data.duration_ms} ms` : null,
      event.data.ok === false ? "Error" : null,
    ].filter(Boolean).join(" · ");
    const item = panel(title, element("pre", JSON.stringify(event.data, null, 2)));
    item.dataset.eventId = event.id;
    trace.append(item);
  }
  controls();
}

function renderWriteOutcomes(events) {
  const outcomes = events.filter((event) => event.kind === "tool_result" && event.data.classification === "write");
  const target = byId("write-outcomes");
  target.replaceChildren(element("h2", "Verified local writes"));
  if (!outcomes.length) target.append(element("p", "No writes applied.", "hint"));
  for (const outcome of outcomes) {
    const details = outcome.data;
    const message = details.ok
      ? `${outcome.tool} · ${details.result.status}`
      : `${outcome.tool} · ${details.error.message}`;
    target.append(element("p", message, details.ok ? "write-success" : "hint"));
  }
}

function applyHistory(runs, takeActive) {
  activeRunId = runs.find((item) => activeStates.has(item.status))?.id || null;
  const viewed = takeActive ? activeRunId || currentRun?.id || runs[0]?.id : currentRun?.id;
  historySelect.replaceChildren(element("option", "Choose a run"));
  historySelect.options[0].value = "";
  for (const run of runs) {
    const option = element("option", `${statusText[run.status] || run.status} · ${run.prompt}`);
    option.value = run.id;
    historySelect.append(option);
  }
  historySelect.value = viewed || "";
  controls();
  return viewed;
}

async function refresh(takeActive = false, expectedVersion = operationVersion) {
  const [{ runs }, records] = await Promise.all([api("/api/runs"), api("/api/records")]);
  if (expectedVersion !== operationVersion) return;
  renderRecords(records);
  const viewed = applyHistory(runs, takeActive);
  if (viewed) {
    const run = await api(`/api/runs/${viewed}`);
    if (expectedVersion === operationVersion && historySelect.value === viewed) renderRun(run);
  }
}

async function pollProgress() {
  if (polling || !working) return;
  polling = true;
  const version = operationVersion;
  try {
    await refresh(true, version);
  } catch {
    // The primary request will report failures to the user.
  } finally {
    polling = false;
    if (working) pollTimer = setTimeout(pollProgress, 700);
  }
}

async function execute(path, data, message) {
  if (working) return false;
  working = true;
  ++operationVersion;
  controls();
  notice("request-message", message);
  pollTimer = setTimeout(pollProgress, 350);
  let finished = false;
  try {
    const result = await api(path, data);
    renderRun(result);
    notice("request-message", "");
    finished = true;
  } catch (error) {
    notice("request-message", error.message);
  } finally {
    ++operationVersion;
    working = false;
    clearTimeout(pollTimer);
    try {
      await refresh(true);
    } catch (error) {
      notice("request-message", error.message);
    }
    controls();
  }
  return finished;
}

for (const button of document.querySelectorAll("[data-example]")) {
  button.addEventListener("click", () => {
    promptField.value = button.dataset.example;
    promptField.focus();
    controls();
  });
}
promptField.addEventListener("input", controls);

byId("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (byId("run").disabled) return;
  const prompt = promptField.value.trim();
  if (!draftRequest || prompt !== draftRequest.prompt) {
    draftRequest = { prompt, request_id: crypto.randomUUID() };
  }
  if (await execute("/api/runs", draftRequest, "The agent is working…")) draftRequest = null;
});

for (const decision of ["approve", "reject"]) {
  byId(decision).addEventListener("click", () => {
    const run = currentRun;
    if (!run?.approval || working) return;
    execute(`/api/runs/${run.id}/decision`, {
      approval_id: run.approval.id, decision,
    }, decision === "approve" ? "Applying the approved operation…" : "Recording rejection…");
  });
}

byId("cancel").addEventListener("click", async () => {
  if (!currentRun) return;
  const id = currentRun.id;
  try {
    const result = await api(`/api/runs/${id}/cancel`, {});
    if (currentRun?.id === id) renderRun(result);
    if (activeRunId === id) activeRunId = null;
    controls();
  } catch (error) {
    notice("request-message", error.message);
  }
});

historySelect.addEventListener("change", async () => {
  const viewed = historySelect.value;
  if (!viewed) return renderRun(null);
  try {
    const result = await api(`/api/runs/${viewed}`);
    if (historySelect.value === viewed) renderRun(result);
  } catch (error) {
    notice("request-message", error.message);
  }
});

async function initialize() {
  try {
    const status = await api("/api/status");
    generationAvailable = status.generation_available;
    byId("model").textContent = `${status.model} · ${status.limits.model_calls} model calls / ${status.limits.tool_calls} tool requests max`;
    notice("service-message", status.message);
    renderTools(status.tools);
    await refresh(true);
  } catch (error) {
    notice("service-message", error.message);
  }
}
initialize();
