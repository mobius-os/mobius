import { jsonOrThrow } from '../api/client.js'

/*
 * Invitations sent from the New project window once the project exists.
 *
 * The bodies carry exactly the fields the server accepts: projects have one
 * member role, and both invite routes refuse unknown fields, so a stray
 * `role` turns every invitation into a 422.
 *
 * Every handle is sent at once so the wait is one delivery budget, not one per
 * handle. Delivered and unconfirmed stay apart: a 202 means the other Möbius
 * never confirmed it received the invitation.
 */
export async function inviteToNewProject(projectsApi, projectId, { handles = [], wantLink = false } = {}) {
  const invited = []
  const failed = []
  const settled = await Promise.allSettled(handles.map(async handle => {
    const result = await jsonOrThrow(
      await projectsApi.sendHandleInvite({ project_id: projectId, handle }), 'Invitation failed:',
    )
    return { handle, delivery: result?.delivery === 'unconfirmed' ? 'unconfirmed' : 'delivered' }
  }))
  settled.forEach((outcome, index) => {
    if (outcome.status === 'fulfilled') invited.push(outcome.value)
    else failed.push({ handle: handles[index], message: outcome.reason?.message || 'Could not send.' })
  })
  let link = null
  if (wantLink) {
    try {
      link = (await jsonOrThrow(
        await projectsApi.createInvite(projectId, { invitee_name: null }), 'Invitation failed:',
      )).join_url
    } catch (cause) {
      failed.push({ handle: null, message: cause?.message || 'Could not create the link.' })
    }
  }
  return { invited, failed, link }
}
