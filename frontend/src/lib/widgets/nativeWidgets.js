/* The phone app's widget bridge. The Möbius Android app defines
   `window.MobiusNative.widgets` in the shell's top frame on the owner's own
   origin (never inside an app frame):

     await MobiusNative.widgets.save(spec, { dataKey })  // { saved: true } (or { id }) or { error: { code, message } };
                                              // dataKey (a spec with live data only) lets the phone read
                                              // that widget's data, GET /api/widget-data/<id>
     await MobiusNative.widgets.pin(id, size) // "requested": the system asked to place it;
                                              // "unsupported": the launcher can't place widgets
                                              // for an app, so the owner adds it from its widget
                                              // list (Möbius, then the widget, which offers saved specs)
     await MobiusNative.widgets.list()        // [{ id, title, revision }]
     await MobiusNative.widgets.remove(id)    // null; placed copies show "removed"

   The app keeps each saved spec on the phone and draws it with its one generic
   renderer, so adding a widget never needs an app update. */

export function nativeWidgets(win = typeof window === 'undefined' ? null : window) {
  const bridge = win?.MobiusNative?.widgets
  return bridge && typeof bridge.save === 'function' && typeof bridge.pin === 'function' ? bridge : null
}

/** Saves the spec on the phone, then asks to place it. A spec with live data
 *  first gets a read-only key for it from mintDataKey (resolving to the key).
 *  Resolves with 'requested', 'unsupported', 'unavailable' (not in the phone
 *  app) or { error } when the phone refused the spec. */
export async function addWidgetToHomeScreen(spec, size, win, mintDataKey) {
  const bridge = nativeWidgets(win)
  if (!bridge) return 'unavailable'
  const saved = spec.data && mintDataKey
    ? await bridge.save(spec, { dataKey: await mintDataKey(spec.id) })
    : await bridge.save(spec)
  if (!saved || saved.error) return { error: saved?.error?.message || 'The phone did not keep the widget.' }
  const placed = await bridge.pin(spec.id, size)
  if (placed && typeof placed === 'object' && placed.error) return { error: placed.error.message || 'The phone could not place the widget.' }
  return placed === 'requested' ? 'requested' : 'unsupported'
}
