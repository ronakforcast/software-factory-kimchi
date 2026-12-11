async function request(path, method = "GET", data) {
  const options = { method };
  if (data !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(data);
  }
  const response = await fetch(`/api${path}`, options);
  if (response.status === 204) return null;
  const payload = await response.json().catch(() => null);
  if (!response.ok) throw new Error(payload?.error ?? `Request failed (HTTP ${response.status})`);
  if (payload === null) throw new Error("The product server did not return JSON.");
  return payload;
}

const project = (id) => `/projects/${encodeURIComponent(id)}`;
const workflow = (id) => `/workflows/${encodeURIComponent(id)}`;
const workRequest = (id) => `/requests/${encodeURIComponent(id)}`;
const run = (id) => `/runs/${encodeURIComponent(id)}`;

export const api = {
  health: () => request("/health"),
  listProjects: () => request("/projects"),
  createProject: (data) => request("/projects", "POST", data),
  getProject: (id) => request(project(id)),
  updateProject: (id, data) => request(project(id), "PATCH", data),
  listWorkflows: (projectId) => request(`${project(projectId)}/workflows`),
  createWorkflow: (projectId, data) => request(`${project(projectId)}/workflows`, "POST", data),
  getWorkflow: (id) => request(workflow(id)),
  updateWorkflow: (id, data) => request(workflow(id), "PUT", data),
  deleteWorkflow: (id) => request(workflow(id), "DELETE"),
  listRequests: (projectId) => request(`${project(projectId)}/requests`),
  createRequest: (projectId, data) => request(`${project(projectId)}/requests`, "POST", data),
  getRequest: (id) => request(workRequest(id)),
  createRun: (requestId, data) => request(`${workRequest(requestId)}/runs`, "POST", data),
  listRuns: (projectId) => request(projectId == null ? "/runs" : `/runs?project_id=${encodeURIComponent(projectId)}`),
  getRun: (id) => request(run(id)),
  listEvents: (id, after = 0) => request(`${run(id)}/events?after=${encodeURIComponent(after)}`),
  approve: (id, data) => request(`${run(id)}/approve`, "POST", data),
  reject: (id, data) => request(`${run(id)}/reject`, "POST", data),
  cancel: (id) => request(`${run(id)}/cancel`, "POST"),
};
