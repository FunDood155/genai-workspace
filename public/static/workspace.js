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

  function element(tag, text, className) {
    const item = document.createElement(tag);
    if (text) item.textContent = text;
    if (className) item.className = className;
    return item;
  }
  function scrollLatest() { historyPanel.scrollTop = historyPanel.scrollHeight; }
  function updateControls() {
    send.disabled = busy || !allowed || (archived && !temporary);
    temporaryToggle.disabled = busy;
    const option = document.querySelector("#auto-option");
    if (option) option.hidden = temporary || form.elements.mode.value !== "act";
  }
  async function api(path, body) {
    const response = await fetch(path, body === undefined ? {} : {
      method: "POST", headers: {"X-CSRF-Token": csrf, "Content-Type": "application/json"},
      body: JSON.stringify(body)
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Request failed.");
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
  function approvalCard(approval, refresh) {
    const card = element("section", "", "approval");
    const heading = ({"save_memory":"Review memory", "create_tasks":"Review task batch",
                      "update_task":"Review task update", "save_note":"Review note"})[approval.operation];
    card.append(element("strong", (heading || "Review proposed change") + " · " + approval.status));
    const args = approval.arguments;
    const list = element("ul");
    if (Array.isArray(args.tasks)) {
      for (const task of args.tasks) {
        const defaults = [task.status || "todo", task.priority || "normal", task.due || "no due date"];
        list.append(element("li", task.title + " · " + defaults.join(" · ") +
                            (task.description ? " · " + task.description : "")));
      }
    } else {
      for (const [key, value] of Object.entries(args)) {
        list.append(element("li", key.replaceAll("_", " ") + " · " + (value ?? "clear")));
      }
    }
    card.append(list);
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
  function showRun(container, data, refresh) {
    const details = element("details");
    const area = element("div", "", "run-area");
    const traces = element("ul");
    const sources = new Map();
    const events = data.events || [];
    const response = events.find(event => event.kind === "model_response");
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
        traces.append(element("li", "Saved memory IDs supplied · " + (detail.memory_ids?.join(", ") || "none")));
      }
      if (event.kind === "model_response") {
        traces.append(element("li", "Model responded · " + detail.model + " · " + detail.reason));
      }
      if (event.kind === "model_attempt" && response?.detail.model !== detail.model &&
          !attempted.has(detail.model)) {
        traces.append(element("li", "Model attempted · " + detail.model + " · " + detail.reason));
        attempted.add(detail.model);
      }
      if (result.fallback) traces.append(element("li", result.fallback));
      if (event.kind === "interrupted") traces.append(element("li",detail.message));
      for (const source of result.sources || []) sources.set(source.id, source);
      if (result.memory_id && result.status === "saved") {
        const receipt = element("div", "", "receipt");
        receipt.append(element("span", "Memory saved · " + result.category.replaceAll("_"," ") + " · " + result.scope),
                       undoForm(result));
        area.append(receipt);
      }
      if (detail.name === "save_memory" && result.message && result.status !== "unchanged") {
        area.append(element("small", result.message));
      }
      for (const record of result.records || []) {
        area.append(element("div", "Verified record · " + record.title, "receipt"));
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
    for (const approval of data.approvals || []) area.append(approvalCard(approval,refresh));
    if (sources.size) {
      const list = element("ul");
      for (const source of sources.values()) list.append(element("li", source.title + " · " + source.locator + " · " + source.id));
      details.append(list);
    }
    if (data.id) details.append(element("small", data.status + " · " + data.model_calls + " model calls"));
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
  }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (send.disabled || !field.value.trim()) return;
    const text = field.value.trim();
    const mode = form.elements.mode.value;
    const allowAuto = !temporary && mode === "act" && Boolean(form.elements.allow_auto?.checked);
    const requestId = repeat && repeat.text === text && repeat.mode === mode && repeat.allowAuto === allowAuto
      ? repeat.id : crypto.randomUUID();
    repeat = {text, mode, allowAuto, id: requestId};
    busy = true;
    updateControls();
    const userMessage = message("user",text);
    scrollLatest();
    feedback.textContent = "Groq is working…";
    try {
      const data = await api("/api/turns", {conversation_id: temporary ? null : thread,
        project_id: form.dataset.project || null, request_id: requestId, mode, temporary,
        allow_auto: allowAuto, message: text, temporary_history: temporary ? previousTemporary : []});
      const answer = message("assistant",data.text || "The turn was interrupted. Review recorded actions.",
                             data.html);
      const result = element("div");
      answer.append(result);
      renderRun(result,data);
      if (temporary) {
        previousTemporary.push({user: text.slice(0,3000), assistant: data.text.slice(0,3500)});
        previousTemporary = previousTemporary.slice(-8);
      } else if (data.conversation_id) {
        thread = data.conversation_id;
        window.history.replaceState(null,"","/assistant?chat=" + encodeURIComponent(thread));
      }
      if (field.value.trim() === text) field.value = "";
      if (form.elements.allow_auto) form.elements.allow_auto.checked = false;
      repeat = null;
      feedback.textContent = data.status === "completed" ? "" : "Turn " + data.status + ".";
      scrollLatest();
    } catch (error) {
      userMessage.remove();
      feedback.textContent = error.message + " Resend the same draft to check the original request.";
    } finally {
      busy = false;
      updateControls();
      field.focus();
    }
  });
  field.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") form.requestSubmit();
  });
  scrollLatest();
  updateControls();
}
