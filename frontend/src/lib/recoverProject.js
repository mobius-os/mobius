// Bring back a deleted project. One some people joined by link asks first
// whether they come back with it (a link is a pass anyone holding it can use).
// Resolves to the recovered project, or null when the question was dismissed:
// nothing was recovered, since leaving them out deletes their private chats.
import { api, jsonOrThrow } from '../api/client.js'
import { chooseDialog } from './confirmDialog.js'
import { linkAccessQuestion } from './projectMembership.js'

export async function recoverProjectAsking(projectId, payload) {
  const recover = async linkAccess => jsonOrThrow(
    await api.projects.recover(projectId, payload, linkAccess), 'Project recovery failed',
  )
  try {
    return await recover()
  } catch (error) {
    if (error?.code !== 'link_access_choice') throw error
    const linkAccess = await chooseDialog(linkAccessQuestion(error.detail))
    return linkAccess ? recover(linkAccess) : null
  }
}
