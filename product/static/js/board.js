import { api } from "/js/api.js";

const POLL_INTERVAL_MS = 2000;
const POLL_FAILURES_BEFORE_ERROR = 2;

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function field(labelText, control) {
  const label = element("label", "");
  label.append(element("span", labelText), control);
  return label;
}

function noteLine(base) {
  const note = element("p", "", base);
  note.setAttribute("role", "status");
  return note;
}

function setNote(note, base, text, { role = "status", kind = "" } = {}) {
  note.textContent = text;
  note.setAttribute("role", role);
  note.className = kind ? `${base} ${kind}` : base;
}

function formatElapsed(startedAt, endedAt) {
  if (!startedAt) return "—";
  const start = Date.parse(startedAt);
  const end = endedAt ? Date.parse(endedAt) : Date.now();
  if (Number.isNaN(start) || Number.isNaN(end) || end < start) return "—";
  const total = Math.floor((end - start) / 1000);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  if (hours) return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  if (minutes) return `${minutes}m ${String(seconds).padStart(2, "0")}s`;
  return `${seconds}s`;
}

function formatCost(value) {
  const cost = typeof value === "number" && Number.isFinite(value) ? value : 0;
  const decimals = cost !== 0 && Math.abs(cost) < 0.01 ? 4 : 2;
  return `$${cost.toFixed(decimals)}`;
}

function formatClock(date) {
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function statusBadge(status) {
  const badge = element("span", status, "status-badge");
  badge.dataset.status = status;
  return badge;
}

function requestCard(request, onStartRun) {
  const card = element("li", "", "board-card board-card-request");
  card.append(element("strong", request.title));
  if (request.body) card.append(element("p", request.body, "card-detail"));
  if (request.acceptance) card.append(element("p", request.acceptance, "card-detail"));
  const start = element("button", "Start run", "button card-action");
  start.type = "button";
  start.dataset.focusKey = `request:${request.id}`;
  start.addEventListener("click", () => onStartRun(request, start));
  card.append(element("p", `Request #${request.id}`, "card-meta"), start);
  return card;
}

function runCard(run, titles) {
  const card = element("li", "", "board-card");
  card.dataset.status = run.status;
  const title = element("p", "", "card-title");
  title.append(element("strong", titles.get(run.request_id) ?? `Run #${run.id}`), statusBadge(run.status));
  card.append(title);
  card.append(element("p", `Run #${run.id} · ${formatElapsed(run.started_at, run.ended_at)} · ${formatCost(run.cost_usd)}`, "card-meta"));
  if (run.status === "failed" && run.error) card.append(element("p", run.error, "card-error"));
  return card;
}

export function createProjectForm(onCreated) {
  const form = element("form", "", "form");
  const name = element("input", "");
  name.type = "text";
  name.required = true;
  name.autocomplete = "off";
  name.placeholder = "My project";
  const repoPath = element("input", "");
  repoPath.type = "text";
  repoPath.required = true;
  repoPath.autocomplete = "off";
  repoPath.spellcheck = false;
  repoPath.placeholder = "/path/to/repo";
  const githubUrl = element("input", "");
  githubUrl.type = "text";
  githubUrl.autocomplete = "off";
  githubUrl.spellcheck = false;
  githubUrl.placeholder = "https://github.com/org/repo";
  const submit = element("button", "Create project", "button");
  submit.type = "submit";
  const note = noteLine("form-note");
  form.append(
    field("Name", name),
    field("Local repo path", repoPath),
    field("GitHub URL (optional)", githubUrl),
    submit,
    note,
  );
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const data = { name: name.value, repo_path: repoPath.value };
    const github = githubUrl.value.trim();
    if (github) data.github_url = github;
    submit.disabled = true;
    setNote(note, "form-note", "Creating project…");
    try {
      const project = await api.createProject(data);
      name.value = "";
      repoPath.value = "";
      githubUrl.value = "";
      setNote(note, "form-note", `Created “${project.name}”.`, { kind: "success" });
      onCreated(project);
    } catch (error) {
      setNote(note, "form-note", error.message, { role: "alert", kind: "error" });
    } finally {
      submit.disabled = false;
    }
  });
  return form;
}

export function createBoard(container) {
  let renderToken = 0;
  let pollTimer = null;
  let pollFailures = 0;
  let refreshing = false;
  let currentProject = null;
  let workflow = null;
  let grid = null;
  let boardNote = null;
  let formHost = null;
  let newRequestButton = null;
  let workflowCache = new Map();

  function clearTimer() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function stop() {
    renderToken += 1;
    clearTimer();
  }

  function setBoardNote(text, options) {
    if (boardNote) setNote(boardNote, "board-note", text, options);
  }

  function boardMessage(title, detail, { retry } = {}) {
    clearTimer();
    grid = null;
    formHost = null;
    newRequestButton = null;
    const box = element("div", "", retry ? "message error" : "message");
    const text = element("div", "");
    text.setAttribute("role", retry ? "alert" : "status");
    text.append(element("h2", title), element("p", detail));
    box.append(text);
    if (retry) {
      const button = element("button", "Retry", "retry");
      button.type = "button";
      button.addEventListener("click", () => render(currentProject));
      box.append(button);
    }
    container.replaceChildren(box);
  }

  async function getWorkflow(id) {
    if (id == null) return null;
    if (!workflowCache.has(id)) {
      try {
        workflowCache.set(id, await api.getWorkflow(id));
      } catch {
        workflowCache.set(id, null);
      }
    }
    return workflowCache.get(id);
  }

  async function resolveWorkflow(project, workflows) {
    if (project.default_workflow_id != null) {
      const matched = workflows.find((entry) => entry.id === project.default_workflow_id);
      if (matched) return matched;
      try {
        return await api.getWorkflow(project.default_workflow_id);
      } catch {
        return workflows.find((entry) => entry.project_id === null && entry.name === "Factory") ?? null;
      }
    }
    return workflows.find((entry) => entry.project_id === null && entry.name === "Factory") ?? null;
  }

  function columnFor(columns, trailing, stageKey, label) {
    const existing = columns.find((column) => column.key === stageKey);
    if (existing) return existing;
    if (!trailing.has(stageKey)) {
      const column = { key: stageKey, label, cards: [] };
      trailing.set(stageKey, column);
      columns.push(column);
    }
    return trailing.get(stageKey);
  }

  async function requestPlacement(request) {
    const workflowId = request.workflow_id ?? workflow?.id ?? null;
    if (workflow && workflowId === workflow.id) {
      const first = workflow.definition?.stages?.[0];
      if (first) return { key: first.id, label: first.name };
    }
    const other = await getWorkflow(workflowId);
    const first = other?.definition?.stages?.[0];
    if (first) return { key: first.id, label: first.name };
    return { key: `workflow:${workflowId ?? "none"}`, label: other?.name ?? `Workflow #${workflowId ?? "?"}` };
  }

  async function runPlacement(run) {
    const defined = new Set((workflow?.definition?.stages ?? []).map((stage) => stage.id));
    if (defined.has(run.stage)) return { key: run.stage };
    const other = await getWorkflow(run.workflow_id);
    const stage = other?.definition?.stages?.find((entry) => entry.id === run.stage);
    return { key: run.stage, label: stage?.name ?? run.stage };
  }

  async function startRun(request, button) {
    button.disabled = true;
    setBoardNote(`Starting run for “${request.title}”…`);
    try {
      await api.createRun(request.id);
      setBoardNote(`Run queued for request #${request.id}.`);
      tick(renderToken);
    } catch (error) {
      button.disabled = false;
      setBoardNote(`Couldn’t start the run: ${error.message}`, { role: "alert", kind: "error" });
    }
  }

  async function buildColumns(requests, runs) {
    const columns = (workflow?.definition?.stages ?? []).map((stage) => ({
      key: stage.id, label: stage.name, cards: [],
    }));
    const trailing = new Map();
    const titles = new Map(requests.map((request) => [request.id, request.title]));
    const started = new Set(runs.map((run) => run.request_id));
    for (const request of requests) {
      if (started.has(request.id)) continue;
      const placement = await requestPlacement(request);
      columnFor(columns, trailing, placement.key, placement.label).cards.push(requestCard(request, startRun));
    }
    for (const run of runs) {
      const placement = await runPlacement(run);
      columnFor(columns, trailing, placement.key, placement.label).cards.push(runCard(run, titles));
    }
    return columns;
  }

  function columnNode(column, index) {
    const section = element("section", "", "board-column");
    const heading = element("h3", column.label);
    heading.id = `board-column-${index}`;
    section.setAttribute("aria-labelledby", heading.id);
    const header = element("header", "");
    header.append(heading, element("span", String(column.cards.length), "column-count"));
    const list = element("ul", "");
    list.replaceChildren(...column.cards);
    section.append(header, list);
    return section;
  }

  function renderColumns(columns) {
    if (!grid) return;
    const active = document.activeElement;
    const focusKey = active instanceof Element && grid.contains(active) ? active.dataset.focusKey : undefined;
    grid.replaceChildren(...columns.map(columnNode));
    if (focusKey) {
      grid.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`)?.focus({ preventScroll: true });
    }
  }

  async function tick(token) {
    if (token !== renderToken || pollTimer === null || refreshing) return;
    refreshing = true;
    try {
      const [requests, runs] = await Promise.all([
        api.listRequests(currentProject.id),
        api.listRuns(currentProject.id),
      ]);
      if (token !== renderToken) return;
      pollFailures = 0;
      if (!grid) {
        render(currentProject);
        return;
      }
      const columns = await buildColumns(requests, runs);
      if (token !== renderToken) return;
      renderColumns(columns);
      setBoardNote(`Updated ${formatClock(new Date())}`);
    } catch (error) {
      if (token !== renderToken) return;
      pollFailures += 1;
      if (pollFailures >= POLL_FAILURES_BEFORE_ERROR) {
        boardMessage("Board updates failed", error.message, { retry: () => render(currentProject) });
      } else {
        setBoardNote(`Update failed: ${error.message}`, { role: "alert", kind: "error" });
      }
    } finally {
      refreshing = false;
    }
  }

  function startPolling(token) {
    clearTimer();
    pollTimer = setInterval(() => tick(token), POLL_INTERVAL_MS);
  }

  function toggleRequestForm() {
    formHost.hidden = !formHost.hidden;
    newRequestButton.setAttribute("aria-expanded", String(!formHost.hidden));
    if (!formHost.hidden) formHost.querySelector("input, textarea")?.focus();
  }

  function createRequestForm(project, workflows, onCreated) {
    const form = element("form", "", "form");
    const title = element("input", "");
    title.type = "text";
    title.required = true;
    title.autocomplete = "off";
    const description = element("textarea", "");
    description.rows = 3;
    const acceptance = element("textarea", "");
    acceptance.rows = 3;
    const workflowSelect = element("select", "");
    workflowSelect.append(new Option("Project default", ""));
    for (const entry of workflows) {
      const label = entry.project_id === null ? `${entry.name} (global template)` : entry.name;
      workflowSelect.append(new Option(label, String(entry.id)));
    }
    const submit = element("button", "Create request", "button");
    submit.type = "submit";
    const note = noteLine("form-note");
    form.append(
      field("Title", title),
      field("Description", description),
      field("Acceptance criteria", acceptance),
      field("Workflow (optional)", workflowSelect),
      submit,
      note,
    );
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const data = { title: title.value, body: description.value, acceptance: acceptance.value };
      if (workflowSelect.value) data.workflow_id = Number(workflowSelect.value);
      submit.disabled = true;
      setNote(note, "form-note", "Creating request…");
      try {
        await api.createRequest(project.id, data);
        title.value = "";
        description.value = "";
        acceptance.value = "";
        workflowSelect.value = "";
        setNote(note, "form-note", "Request created.", { kind: "success" });
        onCreated();
      } catch (error) {
        setNote(note, "form-note", error.message, { role: "alert", kind: "error" });
      } finally {
        submit.disabled = false;
      }
    });
    return form;
  }

  async function render(project) {
    const token = ++renderToken;
    currentProject = project;
    clearTimer();
    workflowCache = new Map();
    grid = null;
    formHost = null;
    newRequestButton = null;
    container.replaceChildren(element("p", "Loading board…", "message"));
    let workflows;
    let requests;
    let runs;
    try {
      [workflows, requests, runs] = await Promise.all([
        api.listWorkflows(project.id),
        api.listRequests(project.id),
        api.listRuns(project.id),
      ]);
    } catch (error) {
      if (token === renderToken) boardMessage("Couldn’t load the board", error.message, { retry: () => render(project) });
      return;
    }
    if (token !== renderToken) return;
    workflow = await resolveWorkflow(project, workflows);
    if (token !== renderToken) return;
    if (!workflow || (workflow.definition?.stages ?? []).length === 0) {
      boardMessage(
        "No workflow for this project",
        "The project has no default workflow and the seeded Factory template is missing, so the board has no stages to show.",
        { retry: () => render(project) },
      );
      return;
    }

    const root = element("div", "", "board-root");
    const toolbar = element("div", "", "board-toolbar");
    newRequestButton = element("button", "New request", "button");
    newRequestButton.type = "button";
    newRequestButton.setAttribute("aria-expanded", "false");
    newRequestButton.setAttribute("aria-controls", "board-request-form");
    newRequestButton.addEventListener("click", toggleRequestForm);
    boardNote = noteLine("board-note");
    toolbar.append(newRequestButton, boardNote);
    formHost = element("div", "", "board-form");
    formHost.id = "board-request-form";
    formHost.hidden = true;
    formHost.replaceChildren(createRequestForm(project, workflows, () => tick(renderToken)));
    grid = element("div", "", "board");
    grid.tabIndex = 0;
    grid.setAttribute("role", "region");
    grid.setAttribute("aria-label", "Workflow stages");
    root.append(toolbar, formHost, grid);
    container.replaceChildren(root);

    pollFailures = 0;
    const columns = await buildColumns(requests, runs);
    if (token !== renderToken) return;
    if (requests.length === 0) {
      const empty = element("p", "No requests yet. Use “New request” to create the first one for this project.", "board-empty");
      empty.setAttribute("role", "status");
      root.insertBefore(empty, grid);
    }
    renderColumns(columns);
    setBoardNote(`Updated ${formatClock(new Date())}`);
    startPolling(token);
  }

  return { render, stop };
}
