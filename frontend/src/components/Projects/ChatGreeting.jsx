import ChatLandingGreeting from '../ChatView/ChatLandingGreeting.jsx'

// What a new chat shows before anything is said (ChatView's own empty state),
// for a project's screen while it has no chat view to show it.
export default function ChatGreeting({ className = '', children = null }) {
  return (
    <div className={`chat chat--empty ${className}`.trim()}>
      <div className="chat__empty-wrap">
        <div className="chat__empty">
          <ChatLandingGreeting />
          {children}
        </div>
      </div>
    </div>
  )
}
