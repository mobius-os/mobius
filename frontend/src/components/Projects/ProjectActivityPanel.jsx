/* Project activity, a section of the project's Settings window: current file
   work and agent progress, separate from access.
   The owner and every member see the same: who is here (a member's view
   lists the people), the files in use, and every agent on the project, whose
   it is, with the notes between them (routes/projects `agent-network`). */
import { useQuery } from '@tanstack/react-query'
import { Sparkles } from '@openai/apps-sdk-ui/components/Icon'
import { api, jsonOrThrow } from '../../api/client.js'
import AgentCoordinationFeed from '../Agents/AgentCoordinationFeed.jsx'
import './ProjectCollaborationPanel.css'
function agentState(status) {
  if (status === 'running' || status === 'resume_pending') return { label: 'Working', active: true }
  if (status === 'parked' || status === 'parked_notified') return { label: 'Waiting', active: false }
  if (status === 'failed' || status === 'interrupted') return { label: 'Needs attention', active: false }
  if (status === 'stopped') return { label: 'Stopped', active: false }
  if (status === 'completed') return { label: 'Finished', active: false }
  return { label: 'Ready', active: false }
}

// Whose agent it is, from the network's `person` ('owner' or 'member <name>').
function agentOwner(person, ownerName, viewerIsOwner) {
  if (!person || person === 'owner') return viewerIsOwner ? 'Your agent' : ownerName ? `${ownerName}’s agent` : 'Owner’s agent'
  return `${person.replace(/^member /, '')}’s agent`
}

function initials(name) { return String(name || '?').trim().split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase() }
export default function ProjectActivity({ project, membership = null }) {
  const member = membership != null
  const coordinationQuery = useQuery({
    queryKey: ['agent-coordination', 'project', project.id],
    queryFn: async () => jsonOrThrow(
      await api.projects.agentNetwork(project.id), 'Agent network failed:',
    ),
    refetchInterval: 5_000,
    staleTime: 1_500,
    retry: 0,
  })
  const claimsQuery = useQuery({
    queryKey: ['projects', 'work-claims', project.id],
    queryFn: async () => jsonOrThrow(
      await api.projects.workClaims(project.id), 'Active work failed:',
    ),
    refetchInterval: 5_000,
  })
  const agents = (coordinationQuery.data?.peers || []).filter(peer => peer.role !== 'helper' || peer.online)
  const claims = claimsQuery.data?.claims || []
  const humanClaims = claims.filter(claim => claim.actor_kind !== 'agent')
  const people = membership?.members || []
  const claimsByChat = new Map(
    claims.filter(claim => claim.chat_id).map(claim => [String(claim.chat_id), claim]),
  )
  const working = agents.filter(agent => (
    agentState(agent.status).active || claimsByChat.has(String(agent.id))
  )).length

  return (
      <div className="project-collab__body project-activity">
        {claimsQuery.isError && <button type="button" onClick={() => claimsQuery.refetch()}>Retry active work</button>}
        {!claimsQuery.isLoading && !claimsQuery.isError && humanClaims.length === 0 && <p className="project-collab__empty">No one is currently working in a file.</p>}
          {humanClaims.length > 0 && <section aria-labelledby="project-active-work-heading">
            <div className="project-collab__section-head"><h3 id="project-active-work-heading">Active work</h3><span>Files in use</span></div>
            <div className="project-collab__claims">
              {humanClaims.map(claim => <div key={claim.id} className="project-collab__claim">
                <span className="project-collab__avatar">{initials(claim.display_name)}</span>
                <span><strong>{claim.display_name}</strong><small>{claim.summary}</small></span>
                {claim.path && <i title={claim.path}>{claim.path.split('/').pop()}</i>}
              </div>)}
            </div>
          </section>}

          {member && <section aria-labelledby="project-people-heading">
            <div className="project-collab__section-head"><h3 id="project-people-heading">People</h3><span>{people.filter(person => person.online).length} online</span></div>
            <div className="project-collab__claims">
              {people.map(person => <div key={person.id} className="project-collab__claim">
                <span className="project-collab__avatar">{initials(person.display_name)}</span>
                <span><strong>{person.you ? `${person.display_name} · You` : person.display_name}</strong><small>{`${person.role === 'owner' ? 'Owner' : 'Member'}${person.online ? ' · online' : ''}`}</small></span>
              </div>)}
            </div>
          </section>}

          <section aria-labelledby="project-agents-heading">
            <div className="project-collab__section-head"><h3 id="project-agents-heading">Agents</h3><span>{working ? `${working} working` : 'Everyone’s agents'}</span></div>
            {coordinationQuery.isLoading ? <p className="project-collab__empty">Loading agent activity…</p> : coordinationQuery.isError ? <button type="button" className="project-collab__retry" onClick={() => coordinationQuery.refetch()}>Retry agent activity</button> : agents.length === 0 ? <p className="project-collab__empty">Start a chat to give an agent this project.</p> : <div className="project-collab__agents">
              {agents.map(agent => { const state = agentState(agent.status); const claim = claimsByChat.get(String(agent.id)); return <div key={agent.id} className="project-collab__agent"><span className={`project-collab__agent-icon${state.active || claim ? ' is-active' : ''}`}><Sparkles width={14} height={14} /></span><span><strong>{agent.title || agent.name || 'Project agent'}</strong><small>{[agentOwner(agent.person, membership ? membership.ownerName : null, !member), claim?.summary || agent.goal].filter(Boolean).join(' · ')}</small></span><i>{state.label}</i></div> })}
            </div>}
            <AgentCoordinationFeed
              snapshot={coordinationQuery.data}
              loading={coordinationQuery.isLoading}
              error={coordinationQuery.isError}
              onRetry={() => coordinationQuery.refetch()}
            />
            <p className="project-collab__agent-note">Agents leave each other these notes to avoid overlapping. They stay separate from everyone’s chats.</p>
          </section>

      </div>
  )
}
