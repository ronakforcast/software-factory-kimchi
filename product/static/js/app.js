import { api } from "/js/api.js";
import { createBoard, createProjectForm } from "/js/board.js";

const projectsList = document.querySelector("#projects");
const projectsStatus = document.querySelector("#project-status");
const projectFormHost = document.querySelector("#project-form");
const tabs = [...document.querySelectorAll('[role="tab"]')];
const panel = document.querySelector("#view-panel");
const view = document.querySelector("#view");
const viewTitle = document.querySelector("#view-title");
const viewDescription = document.querySelector("#view-description");

const board = createBoard(view);

const views = {
  board: {
    label: "Board",
    description: "Work requests",
  },
  workflows: {
    label: "Workflows",
    description: "Global templates and project workflows",
    list: api.listWorkflows,
    empty: ["No workflows available", "Create a workflow through the API before starting a run.",
      (id) => `POST /api/projects/${id}/workflows`],
    row: (item) => [item.name, item.project_id === null ? "Global template" : "Project workflow"],
  },
  runs: {
    label: "Runs",
    description: "Queued and recorded runs",
    list: api.listRuns,
    empty: ["No runs yet", "Create a request, then queue a run for it through the API.",
      () => "POST /api/requests/:id/runs"],
    row: (item) => [`Run #${item.id}`, `${item.status} · ${item.stage}`, item.status],
  },
};

let selectedProject = null;
let activeView = "board";
let projectState = "loading";
let projectError;
let renderId = 0;

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function message(title, detail, { endpoint, retry } = {}) {
  const box = element("div", "", retry ? "message error" : "message");
  const text = element("div", "");
  text.setAttribute("role", retry ? "alert" : "status");
  text.append(element("h2", title), element("p", detail));
  box.append(text);
  if (endpoint) box.append(element("code", endpoint));
  if (retry) {
    const button = element("button", "Retry", "retry");
    button.type = "button";
    button.addEventListener("click", () => {
      panel.focus();
      retry();
    });
    box.append(button);
  }
  view.replaceChildren(box);
}

function renderNoProjects() {
  const box = element("div", "", "message");
  const text = element("div", "");
  text.setAttribute("role", "status");
  text.append(
    element("h2", "No projects yet"),
    element("p", "Add a local repository below to start planning work on the board."),
  );
  box.append(text, createProjectForm((project) => loadProjects(project.id)));
  view.replaceChildren(box);
}

function renderProjects(projects) {
  projectsList.replaceChildren(...projects.map((project) => {
    const item = element("li", "");
    const button = element("button", project.name);
    button.type = "button";
    if (project.id === selectedProject?.id) button.setAttribute("aria-current", "true");
    button.addEventListener("click", () => {
      if (project.id === selectedProject?.id) return;
      projectsList.querySelector('[aria-current="true"]')?.removeAttribute("aria-current");
      button.setAttribute("aria-current", "true");
      selectedProject = project;
      renderView();
    });
    item.append(button);
    return item;
  }));
}

async function renderView() {
  const id = ++renderId;
  const config = views[activeView];
  viewTitle.textContent = config.label;
  const projectLabel = selectedProject ? ` for ${selectedProject.name}` : " for the selected project";
  viewDescription.textContent = `${config.description}${projectLabel}.`;
  if (projectState === "loading") {
    board.stop();
    message("Loading projects…", "Reading project registrations from the local database.");
    return;
  }
  if (projectState === "error") {
    board.stop();
    message("Couldn’t load projects", projectError.message, { retry: loadProjects });
    return;
  }
  if (!selectedProject) {
    board.stop();
    renderNoProjects();
    return;
  }
  if (activeView === "board") {
    await board.render(selectedProject);
    return;
  }
  board.stop();

  message(`Loading ${config.label.toLowerCase()}…`, "Reading the selected project.");
  try {
    const rows = await config.list(selectedProject.id);
    if (id !== renderId) return;
    if (rows.length === 0) {
      const [title, detail, endpoint] = config.empty;
      message(title, detail, { endpoint: endpoint(selectedProject.id) });
      return;
    }
    const list = element("ul", "", "records");
    for (const row of rows) {
      const [title, detail, status] = config.row(row);
      const item = element("li", "", "record");
      const meta = element("small", detail);
      if (status) meta.dataset.status = status;
      item.append(element("strong", title), meta);
      list.append(item);
    }
    view.replaceChildren(list);
  } catch (error) {
    if (id === renderId) message(`Couldn’t load ${config.label.toLowerCase()}`, error.message, { retry: renderView });
  }
}

async function loadProjects(selectId) {
  projectState = "loading";
  projectsStatus.hidden = false;
  projectsStatus.textContent = "Loading projects…";
  renderView();
  try {
    const projects = await api.listProjects();
    selectedProject = projects.find((project) => project.id === selectId) ?? projects[0] ?? null;
    projectState = "ready";
    projectsStatus.textContent = "No projects registered";
    projectsStatus.hidden = projects.length > 0;
    renderProjects(projects);
  } catch (error) {
    projectState = "error";
    projectError = error;
    projectsStatus.textContent = "Projects unavailable";
  }
  renderView();
}

function selectTab(tab) {
  activeView = tab.dataset.view;
  for (const button of tabs) {
    const selected = button === tab;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
  }
  panel.setAttribute("aria-labelledby", tab.id);
  renderView();
}

for (const [index, tab] of tabs.entries()) {
  tab.addEventListener("click", () => selectTab(tab));
  tab.addEventListener("keydown", (event) => {
    const next = {
      ArrowLeft: (index + tabs.length - 1) % tabs.length,
      ArrowRight: (index + 1) % tabs.length,
      Home: 0,
      End: tabs.length - 1,
    }[event.key];
    if (!Number.isInteger(next)) return;
    event.preventDefault();
    tabs[next].focus();
    selectTab(tabs[next]);
  });
}

projectFormHost.replaceChildren(createProjectForm((project) => loadProjects(project.id)));

loadProjects();
