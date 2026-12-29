/* A project's GitHub repository, as its GitHub panel connects and syncs it.
   Outside client.js because only that panel uses it, and client.js is part of
   the shell's first download (scripts/check-bundle-budget.mjs). */
import { apiFetch } from './client.js'

export const projectRemote = {
  connect: (projectId, repository) => apiFetch(
    `/projects/${encodeURIComponent(projectId)}/git/remote`, {
      method: 'POST', body: JSON.stringify({ repository }),
    },
  ),
  fetch: (projectId) => apiFetch(
    `/projects/${encodeURIComponent(projectId)}/git/fetch`, { method: 'POST' },
  ),
  pull: (projectId, expectedHead) => apiFetch(
    `/projects/${encodeURIComponent(projectId)}/git/pull`, {
      method: 'POST', body: JSON.stringify({ expected_head: expectedHead || null }),
    },
  ),
  push: (projectId, expectedHead, expectedPushBranch, expectedRepository) => apiFetch(
    `/projects/${encodeURIComponent(projectId)}/git/push`, {
      method: 'POST',
      body: JSON.stringify({
        expected_head: expectedHead || null,
        expected_push_branch: expectedPushBranch || null,
        expected_repository: expectedRepository || null,
        confirmed: true,
      }),
    },
  ),
}
