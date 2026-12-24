import { useEffect, useRef } from 'react'
import { settingsSectionPage } from '../../lib/settingsSections.js'

// Where a request lands: the page to show (null for the overview) and the
// section on it to focus (null when the request is the page itself). A request
// naming a page (`{ page }`, say one provider's) opens it whole. Chat
// models live on each provider's page, so `models` opens the first connected
// provider's, or the AI providers list while none is connected.
export function settingsFocusDestination({ section, page } = {}, modelsProvider = null) {
  if (page) return { page, anchor: null }
  if (section === 'models') {
    return modelsProvider
      ? { page: modelsProvider, anchor: 'chat-models' }
      : { page: null, anchor: 'ai-providers' }
  }
  const sectionPage = settingsSectionPage(section)
  return sectionPage ? { page: sectionPage, anchor: null } : { page: null, anchor: section }
}

/**
 * Navigate an explicit Settings request once: open its page, then focus its
 * section there. The destination is fixed when the request is taken, so a
 * later change (say, a fresh read reordering the providers before the focus
 * frame) cannot leave the open page waiting for a section it no longer shows.
 * `onArrive(section)` runs once per request when its section is focused, so a
 * caller can open that section's panel for every request, not only when the
 * highlight changes.
 */
export function useSettingsFocus({
  focusTarget, providerReady, providersFailed = false, modelsProvider = null, detailPage, setDetailPage,
  setupFocusRefs, setAttentionSection, onArrive,
}) {
  // { request, page, anchor } for the request being navigated.
  const taken = useRef(null)
  const handled = useRef(null)
  // Outlives the effect below: arriving re-renders Settings and re-runs that
  // effect, whose cleanup must not cancel the end of the highlight.
  const clearTimer = useRef(null)
  useEffect(() => () => clearTimeout(clearTimer.current), [])
  const section = focusTarget?.section
  // `models` needs the provider list to pick its page. When it cannot be read
  // (nothing cached and the read failed) the request lands on AI providers,
  // where that failure and its Retry show, rather than waiting for ever.
  const waiting = section === 'models' && !providerReady && !providersFailed

  useEffect(() => {
    if (!(section || focusTarget?.page) || waiting || taken.current?.request === focusTarget) return
    taken.current = { request: focusTarget, ...settingsFocusDestination(focusTarget, providerReady ? modelsProvider : null) }
    setDetailPage(taken.current.page)
  }, [focusTarget, section, waiting, providerReady, modelsProvider, setDetailPage])

  useEffect(() => {
    const target = taken.current
    if (target?.request !== focusTarget || !target.anchor || detailPage !== target.page) return undefined
    if (handled.current === focusTarget) return undefined
    const { anchor } = target
    const raf = requestAnimationFrame(() => {
      const node = setupFocusRefs.current[anchor]
      if (!node) return
      handled.current = focusTarget
      onArrive?.(anchor)
      node.scrollIntoView({ behavior: 'smooth', block: 'start' })
      node.focus({ preventScroll: true })
      setAttentionSection(anchor)
      clearTimeout(clearTimer.current)
      clearTimer.current = setTimeout(() => setAttentionSection(''), 1800)
    })
    return () => cancelAnimationFrame(raf)
  }, [focusTarget, waiting, providerReady, detailPage, setupFocusRefs, setAttentionSection, onArrive])
}
