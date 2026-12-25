// The frame components of tests/app-extras.spec.mjs (building-apps.md "Adding
// to Möbius's screens"): one that shows what it was given, grows, can say it
// is in use, adds text to the draft, finishes, and breaks; and one that is in
// use as soon as it opens, like a player.
import { useLayoutEffect, useRef, useState } from 'react'

export const appBlockSessions = true

export default function Extras({ blockSession }) {
  if (!blockSession?.features.includes('component-v1')) return <p>Open</p>
  return <Given session={blockSession} {...blockSession.data} />
}

function Given({ session, component, place, data }) {
  const root = useRef(null)
  const [count, setCount] = useState(0)
  const [active, setActive] = useState(component === 'player')
  const report = extra => session.setState({ view: { height: root.current.offsetHeight, active, ...extra } })
  useLayoutEffect(() => {
    report()
    const observer = new ResizeObserver(() => report())
    observer.observe(root.current)
    return () => observer.disconnect()
  }, [session, active])
  if (count > 2) throw new Error('The component broke')
  return <div ref={root} id="given" style={{ padding: '8px' }}>
    <code id="payload">{JSON.stringify({ component, place, data })}</code>
    <button onClick={() => setCount(count + 1)}>More {count}</button>
    <button onClick={() => setActive(!active)}>{active ? 'Stop' : 'Start'}</button>
    <button onClick={() => report({ done: true, insert: 'from the app' })}>Done</button>
    {count > 1 ? <div style={{ height: 200 }}>Details</div> : null}
  </div>
}
