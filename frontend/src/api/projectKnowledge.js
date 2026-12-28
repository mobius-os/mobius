/* A project's knowledge: its instructions, memory and skills (backend
   project_knowledge). Outside client.js because only the project screens use
   it, and client.js is part of the shell's first download
   (scripts/check-bundle-budget.mjs). */
import { apiFetch } from './client.js'

const base = projectId => `/projects/${encodeURIComponent(projectId)}/knowledge`

export const projectKnowledge = {
  read: (projectId, { signal } = {}) => apiFetch(base(projectId), { signal }),
  // The owner lets the project's agents use general memory, or not.
  setGeneralMemory: (projectId, enabled) => apiFetch(`${base(projectId)}/general-memory`, {
    method: 'PUT', body: JSON.stringify({ enabled }),
  }),
  // The owner turns on an imported repository's instructions and skills.
  review: projectId => apiFetch(`${base(projectId)}/review`, { method: 'POST' }),
}
