// The frame components of tests/app-extras.spec.mjs (building-apps.md "Adding
// to Möbius's screens"): one that shows what it was given, grows, can say it
// is in use, adds text to the draft, opens its app, finishes, and breaks; one that is in
// use as soon as it opens, like a player; and one drawn over a new chat.
import { useEffect, useLayoutEffect, useRef, useState } from 'react'

export const appBlockSessions = true

export default function Extras({ appId, blockSession }) {
  if (!blockSession?.features.includes('component-v1')) return <p>Open</p>
  if (blockSession.data.place === 'new-chat') return <Sky session={blockSession} />
  return <Given appId={appId} session={blockSession} {...blockSession.data} />
}

function Sky({ session }) {
  const [scene, setScene] = useState(session.data.data)
  useEffect(() => session.subscribe(message => {
    if (message.type === 'moebius:app-block-init') setScene(message.data.data)
  }), [session])
  useEffect(() => { session.setState({ view: { done: scene.leaving, picture: { turn: 5, scale: 9 } } }) }, [session, scene.leaving])
  return <code id="scene">{JSON.stringify(scene)}</code>
}

function Given({ appId, session, component, place, data }) {
  const root = useRef(null)
  const [count, setCount] = useState(0)
  const [active, setActive] = useState(component === 'player')
  const report = () => session.setState({ view: { height: root.current.offsetHeight, active } })
  useLayoutEffect(() => {
    report()
    const observer = new ResizeObserver(report)
    observer.observe(root.current)
    return () => observer.disconnect()
  }, [session, active])
  if (count > 2) throw new Error('The component broke')
  return <div ref={root} id="given" style={{ padding: '8px' }}>
    <code id="payload">{JSON.stringify({ component, place, data })}</code>
    <button onClick={() => setCount(count + 1)}>More {count}</button>
    <button onClick={() => setActive(!active)}>{active ? 'Stop' : 'Start'}</button>
    <button onClick={() => window.parent.postMessage({ type: 'moebius:open-app', appId }, '*')}>Open app</button>
    <button onClick={() => session.setState({ view: { done: true, insert: 'from the app' } })}>Done</button>
    {count > 1 ? <div style={{ height: 200 }}>Details</div> : null}
  </div>
}
