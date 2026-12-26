/* What installed apps add to Möbius's screens and change in them. Apps declare
   it (backend app_contributions.py names the places and parts); the shell asks
   for a place or a part and never for an app. */

/** The installed apps' extras. An `action` is a button that opens one of its
 *  app's components; a part is a piece of Möbius an app wraps or replaces. */
export function buildExtras(apps) {
  const actions = []
  const views = []
  const parts = []
  for (const app of [...(apps || [])].sort((a, b) => a.name.localeCompare(b.name))) {
    const { contributes } = app
    if (!contributes || app.deleted_at) continue
    // Both kinds of code run only in the version Möbius admits now.
    if (contributes.frame_digest) {
      const components = new Map(contributes.components.map(component => [component.id, component]))
      for (const component of components.values()) {
        if (component.in.includes('reply')) views.push({ app, component })
      }
      for (const action of contributes.actions) {
        actions.push({ key: `${app.slug}/${action.id}`, app, action, component: components.get(action.opens), title: action.title })
      }
    }
    if (contributes.page_version) for (const entry of contributes.parts) parts.push({ app, ...entry })
  }
  // One stable list per name, so whatever reads it re-renders only when the
  // extras themselves change.
  const lookup = (all, matches) => {
    const cache = new Map()
    return name => {
      if (!cache.has(name)) cache.set(name, all.filter(extra => matches(extra, name)))
      return cache.get(name)
    }
  }
  return {
    /** The apps that draw any part. */
    partApps: [...new Set(parts.map(entry => entry.app))],
    /** The buttons in a place. */
    actions: lookup(actions, (extra, place) => extra.action.in.includes(place)),
    /** The apps that draw a part, the innermost first. */
    parts: lookup(parts, (entry, part) => entry.part === part),
    /** The component an agent's `mobius-app` view block names, or the app's
     *  first one for replies. */
    reply: (slug, id) => views.find(({ app, component }) => app.slug === slug && (!id || component.id === id)) || null,
  }
}

export const NO_EXTRAS = buildExtras([])

const SAFE_MODE_KEY = 'mobius:safe-mode'
export const SAFE_MODE_HREF = '/shell/?safe=1'

/** Safe mode: Möbius with nothing from apps on its screens, for this tab.
 *  `/shell/?safe=1` starts it, so a page an app has broken still has a way in;
 *  the note the shell shows meanwhile (AppExtras/SafeModeNote.jsx) ends it. */
export function safeMode() {
  try {
    if (new URLSearchParams(window.location.search).get('safe') === '1') sessionStorage.setItem(SAFE_MODE_KEY, '1')
    return sessionStorage.getItem(SAFE_MODE_KEY) === '1'
  } catch { return false }
}

export function leaveSafeMode() {
  try { sessionStorage.removeItem(SAFE_MODE_KEY) } catch { /* Then only the address keeps it on. */ }
  const here = new URL(window.location.href)
  here.searchParams.delete('safe')
  window.history.replaceState(window.history.state, '', here)
  window.location.reload()
}

/** Whether app code has run in this page, so a crash may be its doing. */
export const pageCodeRan = () => Boolean(globalThis.__mobiusPage)
