/* A project's knowledge: its instructions, memory and skills (backend
   project_knowledge). Outside client.js because only the project screens use
   it, and client.js is part of the shell's first download
   (scripts/check-bundle-budget.mjs). */
import { apiFetch } from './client.js'

const base = projectId => `/projects/${encodeURIComponent(projectId)}/knowledge`

export const projectKnowledge = {
  read: (projectId, { signal } = {}) => apiFetch(base(projectId), { signal }),
  // The project's shared memory as linked notes (project_notes).
  notes: (projectId, { signal } = {}) => apiFetch(`${base(projectId)}/notes`, { signal }),
  // The owner has the facts agents saved filed into notes now, not tonight.
  fileFacts: projectId => apiFetch(`${base(projectId)}/notes/file-facts`, { method: 'POST' }),
  // Take a saved fact back before it becomes a note.
  removeFact: (projectId, factId) => apiFetch(`${base(projectId)}/notes/waiting/${factId}`, { method: 'DELETE' }),
  // The owner lets the project's agents use general memory, or not.
  setGeneralMemory: (projectId, enabled) => apiFetch(`${base(projectId)}/general-memory`, {
    method: 'PUT', body: JSON.stringify({ enabled }),
  }),
  // The owner turns on an imported repository's instructions and skills.
  review: projectId => apiFetch(`${base(projectId)}/review`, { method: 'POST' }),
}
