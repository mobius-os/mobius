// One of the files agents in a project learn from (its instructions, a skill,
// a memory note), as its Settings read them: `{ content, revision }`, with a
// null revision while there is no such file.
import { api, jsonOrThrow } from '../api/client.js'

export const knowledgeFileQuery = (projectId, path) => ({
  queryKey: ['projects', 'knowledge-file', String(projectId), path],
  queryFn: () => readKnowledgeFile(projectId, path),
  staleTime: 5_000,
})

export async function readKnowledgeFile(projectId, path) {
  const response = await api.projects.readFile(projectId, path)
  if (response.status === 404) return { content: '', revision: null }
  const body = await jsonOrThrow(response, 'Could not open the file')
  return { content: body?.content ?? '', revision: body?.revision ?? null }
}
