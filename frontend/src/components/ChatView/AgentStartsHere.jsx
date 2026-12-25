/* AgentStartsHere — the divider a shared project's chat shows below the
   messages its agent never got (`agent_unseen_count`), drawn like BranchOrigin.
   The people in the chat still read them; the agent began without them. */
export default function AgentStartsHere() {
  return (
    <li className="chat__branch-origin" data-key="agent-starts-here">
      <span className="chat__branch-origin-label chat__branch-origin-label--sentence">
        This project was shared, so its agent can’t see the messages above.
      </span>
    </li>
  )
}
