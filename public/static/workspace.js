"use strict";

const sidebar = document.querySelector("#workspace-sidebar");
const sidebarToggle = document.querySelector(".sidebar-toggle");
function toggleSidebar(open) {
  sidebar?.classList.toggle("open", open);
  sidebarToggle?.setAttribute("aria-expanded", String(open));
}
sidebarToggle?.addEventListener("click", () => toggleSidebar(!sidebar.classList.contains("open")));
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && sidebar?.classList.contains("open")) {
    toggleSidebar(false);
    sidebarToggle.focus();
  }
});

function revealLinkedRecord() {
  const target = document.getElementById(location.hash.slice(1));
  if (target instanceof HTMLDetailsElement) {
    target.open = true;
    target.scrollIntoView({block: "nearest"});
  }
}
window.addEventListener("hashchange", revealLinkedRecord);
revealLinkedRecord();

const composer = document.querySelector("#composer");
if (composer) setupAssistant(composer);

function setupAssistant(form) {
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const historyPanel = document.querySelector("#history");
  const stream = document.querySelector("#stream");
  const feedback = document.querySelector("#chat-feedback");
  const field = form.elements.message;
  const temporaryToggle = document.querySelector("#temporary-toggle");
  let original = [...stream.childNodes];
  const send = document.querySelector("#send-button");
  const archived = form.dataset.archived === "yes";
  const allowed = form.dataset.ai === "yes";
  let temporary = false;
  let busy = false;
  let thread = form.dataset.thread || null;
  let previousTemporary = [];
  let repeat = null;
  const local = form.dataset.local === "yes";
  const draftKey = "workspace-draft-" + form.dataset.draftOwner;
  const signIn = document.querySelector("#chat-sign-in");
  const cancel = document.querySelector("#cancel-turn");
  let activeRequest = null;
  cancel.addEventListener("click", () => activeRequest?.abort());
  stream.addEventListener("click", event => {
    const suggestion = event.target.closest("button[data-prompt]");
    if (!suggestion || busy) return;
    field.value = suggestion.dataset.prompt;
    updateControls();
    field.focus();
  });

  function remember(draft) {
    if (temporary) return;
    try {
      if (draft) sessionStorage.setItem(draftKey, JSON.stringify({...draft, thread,
        project: form.dataset.project, expires: Date.now() + 3600000}));
      else sessionStorage.removeItem(draftKey);
    } catch (_) {
      // Storage may be disabled by the browser.
    }
  }
  if (form.dataset.draftOwner) {
    try {
      const draft = JSON.parse(sessionStorage.getItem(draftKey));
      if (draft?.expires <= Date.now()) sessionStorage.removeItem(draftKey);
      else if (draft && draft.thread === thread && draft.project === form.dataset.project) {
        repeat = draft;
        field.value = draft.text;
        if (form.elements.allow_auto) form.elements.allow_auto.checked = draft.allowAuto;
        feedback.textContent = "Draft restored. Send it to check the original request.";
      }
    } catch (_) {
      // The composer remains usable even if storage is unavailable.
    }
  }

  function apiError(message, status) {
    const error = new Error(message || "Request failed.");
    error.status = status;
    return error;
  }

  async function streamTurn(body, signal) {
    const response = await fetch("/api/turns/stream", {
      method: "POST", headers: {"X-CSRF-Token": csrf, "Content-Type": "application/json"},
      body: JSON.stringify(body), signal
    });
    if (!response.ok) {
      const data = await response.json();
      throw apiError(data.error, response.status);
    }
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    try {
      while (true) {
        const {done, value} = await reader.read();
        if (done) throw new Error("The local turn connection closed.");
        buffer += value;
        const lines = buffer.split("\n");
        buffer = lines.pop();
        for (const line of lines) {
          const event = JSON.parse(line);
          if (event.progress) feedback.textContent = event.progress;
          if (event.error) throw apiError(event.error, event.status);
          if (event.result) return event.result;
        }
      }
    } finally {
      await reader.cancel().catch(() => {});
    }
  }

  function element(tag, text, className) {
    const item = document.createElement(tag);
    if (text) item.textContent = text;
    if (className) item.className = className;
    return item;
  }
  function scrollLatest() { historyPanel.scrollTop = historyPanel.scrollHeight; }
  function updateControls() {
    send.disabled = busy || !allowed || !field.value.trim() || (archived && !temporary);
    send.setAttribute("aria-busy", String(busy));
    send.setAttribute("aria-label", busy ? "Sending" : "Send");
    temporaryToggle.disabled = busy;
    cancel.hidden = !busy;
    const option = document.querySelector("#auto-option");
    if (option) option.hidden = temporary;
  }
  async function api(path, body, signal) {
    const response = await fetch(path, body === undefined ? {} : {
      method: "POST", headers: {"X-CSRF-Token": csrf, "Content-Type": "application/json"},
      body: JSON.stringify(body), signal
    });
    const data = await response.json();
    if (!response.ok) throw apiError(data.error, response.status);
    return data;
  }
  function enableTemporary() {
    temporary = !temporary;
    temporaryToggle.setAttribute("aria-pressed", String(temporary));
    document.querySelector("#temporary-note").hidden = !temporary;
    const archivedNote = document.querySelector("#archived-notice");
    if (archivedNote) archivedNote.hidden = temporary;
    repeat = null;
    previousTemporary = [];
    if (temporary) {
      original = [...stream.childNodes];
      const blank = element("section", "", "chat-empty");
      blank.append(element("h2", "Temporary chat"), element("p", "This conversation disappears when you leave."));
      stream.replaceChildren(blank);
    } else if (thread && !form.dataset.thread) {
      window.location.assign("/assistant?chat=" + encodeURIComponent(thread));
      return;
    } else {
      stream.replaceChildren(...original);
    }
    scrollLatest();
    updateControls();
    field.focus();
  }
  temporaryToggle.addEventListener("click", enableTemporary);
  form.addEventListener("change", updateControls);
  field.addEventListener("input", updateControls);

  function message(role, text, html) {
    stream.querySelector(".chat-empty")?.remove();
    const article = element("article", "", "message " + role);
    article.append(element("small", role === "user" ? "You" : "Assistant"));
    const body = element("div", text, "markdown");
    if (html) body.innerHTML = html; // This field is rendered and sanitized by the server.
    article.append(body);
    stream.append(article);
    return article;
  }
  function undoForm(data) {
    const form = element("form");
    form.method = "post";
    form.action = "/memory/" + encodeURIComponent(data.memory_id);
    for (const [name,value] of Object.entries({csrf, revision: data.revision, action: "undo"})) {
      const input = element("input");
      input.type = "hidden";
      input.name = name;
      input.value = value;
      form.append(input);
    }
    form.append(element("button", "Undo"));
    return form;
  }
  function readable(value) {
    return String(value ?? "clear").replace(/\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b/gi, "referenced record");
  }

  function approvalCard(approval, refresh) {
    const card = element("section", "", "approval");
    const heading = ({"save_memory":"Review memory", "create_tasks":"Review task batch",
                      "update_task":"Review task update", "save_note":"Review note"})[approval.operation];
    card.append(element("strong", (heading || "Review proposed change") + " · " + approval.status));
    const display = approval.display || {};
    if (display.target) card.append(element("p", readable(display.target), "help"));
    if (display.record) card.append(element("p", readable(display.record)));
    if (display.impact) card.append(element("p", readable(display.impact), "help"));
    const args = display.after || approval.arguments || {};
    const list = element("ul");
    if (Array.isArray(args.tasks)) {
      for (const task of args.tasks) {
        const defaults = [task.status || "todo", task.priority || "normal", task.due || "no due date"];
        list.append(element("li", readable(task.title + " · " + defaults.join(" · ") +
                            (task.description ? " · " + task.description : ""))));
      }
    } else {
      for (const [key, value] of Object.entries(args)) {
        if (key.endsWith("_id") || key === "task_name") continue;
        const label = key.replaceAll("_", " ");
        const prior = display.before && Object.hasOwn(display.before, key);
        list.append(element("li", prior
          ? label + "\nBefore · " + readable(display.before[key]) + "\nAfter · " + readable(value)
          : label + " · " + readable(value), "approval-diff"));
      }
    }
    if (list.children.length) card.append(list);
    if (approval.result?.message) card.append(element("p", approval.result.message, "help"));
    if (approval.status === "pending") {
      const actions = element("div", "", "actions");
      for (const choice of ["approve", "reject"]) {
        const button = element("button", choice === "approve" ? "Approve exact changes" : "Reject",
                               choice === "approve" ? "primary" : "");
        button.type = "button";
        button.addEventListener("click", async () => {
          for (const control of actions.children) control.disabled = true;
          try {
            const result = await api("/api/approvals/" + encodeURIComponent(approval.id), {choice});
            feedback.textContent = "Proposal " + result.status + ".";
            await refresh();
          } catch (error) {
            feedback.textContent = error.message;
            for (const control of actions.children) control.disabled = false;
          }
        });
        actions.append(button);
      }
      card.append(actions);
    }
    return card;
  }
  function recordLink(record) {
    if (!record.id || record.action === "deleted") return null;
    const id = encodeURIComponent(record.id);
    const project = record.project ? encodeURIComponent(record.project) : "";
    const href = ({
      task: (project ? "/projects/" + project + "?tab=tasks" : "/tasks") + "#task-" + id,
      note: "/knowledge" + (project ? "?project=" + project : "") + "#note-" + id,
      document: "/knowledge" + (project ? "?project=" + project : "") + "#document-" + id,
      memory: "/memory/" + id,
      project: "/projects/" + id,
    })[record.kind];
    if (!href) return null;
    const link = element("a", readable(record.title));
    link.href = href;
    return link;
  }

  function showRun(container, data, refresh) {
    const details = element("details", "", "activity");
    const area = element("div", "", "run-area");
    const evidence = element("div", "", "approval-group");
    const receipts = data.summary?.receipts || [];
    const undo = new Set();
    if (data.summary?.text) area.append(element("p", readable(data.summary.text), "turn-summary"));
    const links = element("div", "", "receipt-links");
    for (const record of receipts.slice(0, 3)) {
      const link = recordLink(record);
      if (link) links.append(link);
    }
    if (links.children.length) area.append(links);
    const traces = element("ul");
    const sources = new Map();
    const events = data.events || [];
    const response = events.findLast(event => event.kind === "model_response");
    const attempted = new Set();
    details.append(element("summary", data.id || events.some(event => event.kind === "model_attempt")
      ? "Execution details" : "Sources"));
    for (const event of events) {
      const detail = event.detail || event;
      const result = detail.result || {};
      if (detail.name) {
        traces.append(element("li", detail.name.replaceAll("_"," ") +
                              (result.status ? " · " + result.status : "") + (result.mode ? " · " + result.mode : "")));
      }
      if (event.kind === "context") {
        traces.append(element("li", detail.used_saved_memory || detail.memory_ids?.length
          ? "Saved memory supplied" : "No saved memory supplied"));
      }
      if (event.kind === "model_response") {
        const timing = detail.total_duration === undefined ? "" : " · " +
          (detail.total_duration / 1e9).toFixed(2) + "s total · " +
          ((detail.load_duration || 0) / 1e9).toFixed(2) + "s load";
        const phases = detail.prompt_eval_duration === undefined ? "" : " · " +
          (detail.prompt_eval_duration / 1e9).toFixed(2) + "s prompt · " +
          ((detail.eval_duration || 0) / 1e9).toFixed(2) + "s generation";
        const counts = detail.eval_count === undefined ? "" :
          " · " + (detail.prompt_eval_count || 0) + " prompt / " + detail.eval_count + " output tokens";
        traces.append(element("li", "Model responded · " + detail.model + " · " + detail.reason + timing + phases + counts));
      }
      if (event.kind === "model_attempt" && response?.detail.model !== detail.model &&
          !attempted.has(detail.model)) {
        traces.append(element("li", "Model attempted · " + detail.model + " · " + detail.reason));
        attempted.add(detail.model);
      }
      if (detail.db_ms !== undefined) {
        traces.append(element("li", "Database phase · " + detail.db_ms + " ms" +
          (detail.embedding_ms !== undefined ? " · Embedding phase " + detail.embedding_ms + " ms" : "")));
      }
      if (event.kind === "timing") {
        traces.append(element("li", "Turn " + detail.turn_ms + " ms · Persistence " + detail.persistence_ms + " ms"));
      }
      if (event.kind === "indexing") {
        traces.append(element("li", "Indexing phase · " + detail.embedding_and_db_ms + " ms"));
      }
      if (result.fallback) traces.append(element("li", result.fallback));
      if (event.kind === "interrupted") traces.append(element("li",detail.message));
      for (const source of result.sources || []) sources.set(source.id, source);
      if (result.memory_id && result.status === "saved") {
        const key = result.memory_id + ":" + result.revision;
        if (!undo.has(key)) {
          undo.add(key);
          const item = element("div", "", "receipt");
          item.append(element("span", readable((result.topic || result.category.replaceAll("_"," ")) +
            (result.value ? " · " + result.value : ""))), undoForm(result));
          if (receipts.length === 1) area.append(item);
          else evidence.append(item);
        }
      }
      if (result.message && ["save_memory", "create_tasks", "unknown"].includes(detail.name)) {
        evidence.append(element("small", readable(result.message)));
      }
      if (result.plan) {
        const plan = element("details");
        plan.append(element("summary", "Draft · " + result.plan.title));
        const steps = element("ol");
        for (const step of result.plan.steps) steps.append(element("li",step));
        plan.append(steps);
        if (result.plan.open_questions.length) {
          const questions = element("ul");
          for (const question of result.plan.open_questions) questions.append(element("li",question));
          plan.append(questions);
        }
        area.append(plan);
      }
    }
    const pending = (data.approvals || []).filter(item => item.status === "pending");
    if (pending.length) {
      const group = element("details", "", "approval-group");
      group.open = true;
      group.append(element("summary", "Review exact changes (" + pending.length + ")"));
      for (const approval of pending) group.append(approvalCard(approval,refresh));
      area.append(group);
    }
    for (const approval of (data.approvals || []).filter(item => item.status !== "pending")) {
      evidence.append(approvalCard(approval,refresh));
    }
    if (data.summary?.ledger.length) {
      const rows = element("ul");
      for (const item of data.summary.ledger) rows.append(element("li", readable(item.label + " · " + item.status)));
      details.append(rows);
    }
    for (const record of receipts) {
      if (!record.indexing && receipts.length <= 3) continue;
      const row = element("p");
      row.append(recordLink(record) || element("span", readable(record.title)));
      if (record.indexing) row.append(document.createTextNode(" · " + readable(record.indexing)));
      evidence.append(row);
    }
    if (evidence.children.length) details.append(evidence);
    if (sources.size) {
      const list = element("ul");
      for (const source of sources.values()) {
        const label = readable(source.title + " · " + source.locator + (source.project ? " · " + source.project : ""));
        const item = element("li");
        if (source.href?.startsWith("/knowledge")) {
          const link = element("a", label);
          link.href = source.href;
          item.append(link);
        } else item.textContent = label;
        list.append(item);
      }
      details.append(list);
    }
    if (data.id) details.append(element("small", data.status + (data.mode ? " · " + data.mode : "") + " · " + data.model_calls + " model calls"));
    if (traces.children.length) details.append(traces);
    if (data.status === "running" && data.id) {
      const recover = element("button", "Check interrupted turn");
      recover.type = "button";
      recover.addEventListener("click", async () => {
        recover.disabled = true;
        try {
          await api("/api/runs/" + encodeURIComponent(data.id) + "/recover", {});
          await refresh();
        } catch (error) {
          feedback.textContent = error.message;
          recover.disabled = false;
        }
      });
      area.append(recover);
    }
    if (data.id || sources.size || traces.children.length) area.append(details);
    container.replaceChildren(area);
  }
  function renderRun(container, data) {
    function refresh() { return api("/api/runs/" + encodeURIComponent(data.id)).then((fresh) => showRun(container,fresh,refresh)); }
    showRun(container,data,refresh);
  }
  const historical = [...stream.querySelectorAll("[data-run]")];
  const immutableRuns = new Map();
  const pendingBatches = new Map();

  function fetchHistorical(id) {
    if (immutableRuns.has(id)) return Promise.resolve(immutableRuns.get(id));
    const fetchSingle = () => api("/api/runs/" + encodeURIComponent(id));
    if (!form.dataset.thread) return fetchSingle();
    if (!pendingBatches.has(id)) {
      const ids = [id, ...historical.map((node) => node.dataset.run).filter((next) =>
        next !== id && !immutableRuns.has(next) && !pendingBatches.has(next))].slice(0, 12);
      const params = new URLSearchParams(ids.map((next) => ["id", next]));
      const batch = api("/api/conversations/" + encodeURIComponent(form.dataset.thread) + "/runs?" + params)
        .then(({runs}) => {
          for (const run of runs) {
            if (run.status !== "running" && !run.approvals.some((item) => item.status === "pending")) {
              immutableRuns.set(run.id, run);
            }
          }
          return new Map(runs.map((run) => [run.id, run]));
        }).finally(() => ids.forEach((next) => pendingBatches.delete(next)));
      for (const next of ids) pendingBatches.set(next, batch);
    }
    return pendingBatches.get(id).then((runs) => runs.get(id) || fetchSingle());
  }

  for (const placeholder of historical) {
    const load = element("button","Show actions and sources");
    load.type = "button";
    load.addEventListener("click", async () => {
      load.disabled = true;
      try {
        renderRun(placeholder, await fetchHistorical(placeholder.dataset.run));
      } catch (error) {
        feedback.textContent = error.message;
      } finally {
        load.disabled = false;
      }
    });
    placeholder.append(load);
    if (placeholder.dataset.review === "yes") load.click();
  }

  function syncTitle(id, title) {
    const list = document.querySelector("#chat-list");
    if (!list || !title) return;
    let link = [...list.querySelectorAll("[data-chat-id]")].find(item => item.dataset.chatId === id);
    if (!link && !archived) {
      link = element("a", "", "side-link selected");
      link.dataset.chatId = id;
      link.href = "/assistant?chat=" + encodeURIComponent(id);
      list.querySelector("p.help")?.remove();
      list.prepend(link);
    }
    if (link) {
      link.textContent = readable(title);
      const editor = document.querySelector(".header-menu input[name=title]");
      if (editor && document.activeElement !== editor) editor.value = title;
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (send.disabled || !field.value.trim()) return;
    const text = field.value.trim();
    const allowAuto = !temporary && Boolean(form.elements.allow_auto?.checked);
    const requestId = repeat && repeat.text === text && repeat.allowAuto === allowAuto
      ? repeat.id : crypto.randomUUID();
    repeat = {text, allowAuto, id: requestId};
    remember(repeat);
    signIn.hidden = true;
    busy = true;
    activeRequest = new AbortController();
    updateControls();
    const userMessage = message("user",text);
    scrollLatest();
    feedback.textContent = /^check|^show.+tasks/i.test(text) ? "Checking tasks…" : "Working on your request…";
    try {
      const body = {conversation_id: temporary ? null : thread,
        project_id: form.dataset.project || null, request_id: requestId, temporary,
        allow_auto: allowAuto, message: text, temporary_history: temporary ? previousTemporary : []};
      const data = await (local ? streamTurn(body, activeRequest.signal) : api("/api/turns", body, activeRequest.signal));
      const existing = data.id && [...stream.querySelectorAll("[data-run]")].find(item => item.dataset.run === data.id);
      if (existing) {
        userMessage.remove();
        renderRun(existing, data);
      } else {
        const text = data.answer ?? data.text;
        const content = !text && data.status === "running" ? "This turn is still running." : text;
        const answer = message("assistant", content, data.answer_html || (data.answer === undefined ? data.html : ""));
        const result = element("div");
        if (data.id) result.dataset.run = data.id;
        answer.append(result);
        renderRun(result,data);
      }
      if (temporary) {
        previousTemporary.push({user: text.slice(0,3000), assistant: data.text.slice(0,3500)});
        previousTemporary = previousTemporary.slice(-8);
      } else if (data.conversation_id) {
        thread = data.conversation_id;
        window.history.replaceState(null,"","/assistant?chat=" + encodeURIComponent(thread));
        syncTitle(thread, data.title);
        if (data.title_pending && data.status === "completed") {
          const identity = thread;
          api("/api/conversations/" + encodeURIComponent(identity) + "/title", {})
            .then(result => syncTitle(identity, result.title)).catch(() => {});
        }
      }
      if (field.value.trim() === text) field.value = "";
      if (form.elements.allow_auto) form.elements.allow_auto.checked = false;
      remember(null);
      repeat = null;
      feedback.textContent = data.status === "completed" ? "" : "Turn " + data.status + ".";
      scrollLatest();
    } catch (error) {
      userMessage.remove();
      signIn.hidden = error.status !== 401;
      const problem = error.name === "AbortError" ? "Stopped waiting." : error.message;
      feedback.textContent = problem + " Resend the same draft to check the original request.";
    } finally {
      activeRequest = null;
      busy = false;
      updateControls();
      field.focus();
    }
  });
  field.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing || event.keyCode === 229 ||
        (event.shiftKey && !event.ctrlKey && !event.metaKey)) return;
    event.preventDefault();
    if (!send.disabled && !event.repeat) form.requestSubmit();
  });
  scrollLatest();
  updateControls();
}
