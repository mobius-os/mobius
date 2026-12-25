/* What installed apps add to Möbius's screens. Apps declare it (backend
   app_contributions.py names the places); the shell asks for a place and never
   for an app. */

const readsNewChatDraft = app => app.capability_contract?.runtime?.['chat.draft.read']?.version === 1
const MOST_LAYERS = 2 // each is a whole app frame, starting as someone begins to type

/** The installed apps' extras. An `action` is a button that opens one of its
 *  app's components. */
export function buildExtras(apps) {
  const actions = []
  const views = []
  const layers = []
  for (const app of [...(apps || [])].sort((a, b) => a.name.localeCompare(b.name))) {
    const { contributes } = app
    // Its code runs only in the version Möbius admits now.
    if (!contributes?.frame_digest || app.deleted_at) continue
    const components = new Map(contributes.components.map(component => [component.id, component]))
    for (const component of components.values()) {
      if (component.in.includes('reply')) views.push({ app, component })
      if (component.in.includes('new-chat')) layers.push({ app, component, readsDraft: readsNewChatDraft(app) })
    }
    for (const action of contributes.actions) {
      actions.push({ key: `${app.slug}/${action.id}`, app, action, component: components.get(action.opens), title: action.title })
    }
  }
  // One stable list per place, so whatever reads it re-renders only when the
  // extras themselves change.
  const places = new Map()
  return {
    /** The buttons in a place. */
    actions: place => {
      if (!places.has(place)) places.set(place, actions.filter(({ action }) => action.in.includes(place)))
      return places.get(place)
    },
    /** What apps draw over a new chat, and whether each may read what is typed. */
    layers: layers.slice(0, MOST_LAYERS),
    /** The component an agent's `mobius-app` view block names, or the app's
     *  first one for replies. */
    reply: (slug, id) => views.find(({ app, component }) => app.slug === slug && (!id || component.id === id)) || null,
  }
}

export const NO_EXTRAS = buildExtras([])
