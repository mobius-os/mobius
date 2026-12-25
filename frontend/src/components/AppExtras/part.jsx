/* A named part of Möbius that apps made here may draw instead (building-apps.md
   "Changing a part of Möbius"). The file that owns the part exports
   `part('name', Itself)`; without such an app that is all it is.

   An app's component gets the part's own props. One that wraps the part also
   gets `Original`, which draws what was there before it: Möbius's own, or
   another app's version. Until the app's code is in, and if it breaks, that is
   what shows; the change between the two draws the part anew. */
import { Component, memo, useEffect, useState, useSyncExternalStore } from 'react'
import { recordClientError } from '../../lib/errorLog.js'
import { loadPageCode, pageCode, pageCodeCount, subscribePageCode, watchPageCode } from '../../lib/pageCode.js'
import { useAppExtras } from './appExtrasContext.js'

class Guard extends Component {
  state = { broken: false }

  static getDerivedStateFromError() {
    return { broken: true }
  }

  componentDidCatch(error, info) {
    recordClientError({ where: this.props.where, message: error?.message || error, error, componentStack: info?.componentStack })
  }

  render() {
    return this.state.broken ? this.props.fallback : this.props.children
  }
}

function Watched({ app, children }) {
  useState(() => watchPageCode(app))
  return children
}

/** `Drawn` over `Inner`, one component per pair so nothing remounts between renders. */
const layers = new WeakMap()
function layer({ app, part: name, replaces }, Drawn, Inner) {
  if (!layers.has(Drawn)) layers.set(Drawn, new WeakMap())
  const over = layers.get(Drawn)
  if (!over.has(Inner)) {
    const given = { app: { id: app.id, slug: app.slug, name: app.name }, ...(replaces ? {} : { Original: Inner }) }
    over.set(Inner, memo(function AppPart(props) {
      return <Guard where={`app-part:${app.slug}/${name}`} fallback={<Inner {...props} />}>
        <Watched app={app}><Drawn {...props} {...given} /></Watched>
      </Guard>
    }))
  }
  return over.get(Inner)
}

export function part(name, Original) {
  // Memoized: a part is drawn often, a reply on every keystroke in a long chat.
  const Part = memo(function Part(props) {
    const drawers = useAppExtras().parts(name)
    useSyncExternalStore(subscribePageCode, pageCodeCount, () => 0)
    useEffect(() => { drawers.forEach(({ app }) => loadPageCode(app)) }, [drawers])
    const Shown = drawers.reduce((Inner, entry) => {
      const Drawn = pageCode(entry.app)?.[name]
      return Drawn ? layer(entry, Drawn, Inner) : Inner
    }, Original)
    return <Shown {...props} />
  })
  Part.displayName = `Part(${name})`
  return Part
}
