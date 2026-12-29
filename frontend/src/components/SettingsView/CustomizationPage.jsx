/* Settings → Customization: light or dark, the accent, a background from one
   of the Looks, contrast, corners, text size, chat width, sidebar and density,
   laid over whatever theme Möbius wears (backend theme_custom.py). "Group
   recents by date" sits with the sidebar but is a choice of this device that
   applies at once (SidebarSettings.jsx), outside Save and Cancel.

   Edit mode: every pick paints at once from the server's preview, and a bar
   offers Cancel or Save; leaving the page without saving puts the saved theme
   back. "Reset to default" drops the choices and keeps the theme underneath.

   Only the latest action may paint: each pick, Cancel, Save, Reset and
   putting the saved theme back takes a new turn, and an answer for an older
   turn is dropped, checked again at the moment it paints (a View Transition
   paints later). The turns live here, outside the component, so putting the
   saved theme back outlives the page that asked for it: leaving a page that
   shows the saved choices takes no turn, and only a newer action, or a newer
   saved theme in the shell's copy, supersedes it. The saved theme is put back
   from that copy (the theme query), so Cancel works without a request.
   Whenever that copy changes (the light/dark switch, an edit elsewhere) an
   unsaved preview is shown again over it.

   Save and Reset outlive the page too: the saved choices and a write on its
   way are kept here, so leaving and reopening Customization mid-write keeps
   the choices locked until the answer and then shows what was saved. A
   refused write settles the screen: the page that asked, with its unsaved
   choices still open, keeps them, their preview and the bar with the reason;
   otherwise the saved theme is painted back here and the reason stays here
   until the next action, so every visit until then shows it. */
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Alert } from '@openai/apps-sdk-ui/components/Alert'
import { api } from '../../api/client.js'
import { themeQueries } from '../../hooks/queries.js'
import * as themeService from '../../lib/themeService.js'
import GroupRecentsRow from './SidebarSettings.jsx'
import './CustomizationPage.css'

// Each choice is a segmented row; the first value is the default and is
// never saved (backend theme_custom.py keeps the same lists).
const GROUPS = [
  { key: 'corners', section: 'appearance', title: 'Corner style', desc: 'Menus, windows and switches.',
    values: ['sharp', 'default', 'round'], defaultValue: 'default',
    labels: { sharp: 'Sharp', default: 'Default', round: 'Round' } },
  { key: 'contrast', section: 'appearance', title: 'Contrast', desc: 'High makes letters, helper text and edges stronger.',
    values: ['default', 'high'], labels: { default: 'Default', high: 'High' } },
  { key: 'text', section: 'conversation', title: 'Text size', desc: 'Chat messages and the message field.',
    values: ['default', 'large'], labels: { default: 'Default', large: 'Large' } },
  { key: 'chat_width', section: 'conversation', title: 'Chat width', desc: 'Applies to larger screens.',
    values: ['normal', 'wide'], labels: { normal: 'Normal', wide: 'Wide' } },
  { key: 'sidebar', section: 'sidebar', title: 'Sidebar', desc: 'On a computer. Icons keeps a narrow strip, Hidden leaves a handle on the left edge, Auto opens it while the pointer is at that edge.',
    values: ['shown', 'icons', 'hidden', 'auto'], labels: { shown: 'Shown', icons: 'Icons', hidden: 'Hidden', auto: 'Auto' } },
  { key: 'density', section: 'sidebar', title: 'Density', desc: 'Sidebar rows with a mouse or trackpad. Touch keeps its larger rows.',
    values: ['comfortable', 'compact'], labels: { comfortable: 'Comfortable', compact: 'Compact' } },
]
const SECTIONS = [
  { key: 'appearance', title: 'Appearance' },
  { key: 'conversation', title: 'Conversation' },
  { key: 'sidebar', title: 'Sidebar' },
]
// A light swatch takes a dark check mark, a deep one a white check.
const LIGHT_SWATCH = new Set(['#22d3ee', '#cba6f7', '#ebbcba'])
const groupDefault = (group) => group.defaultValue || group.values[0]

const same = (a, b) => (a.accent || '') === (b.accent || '') && (a.background || '') === (b.background || '')
  && GROUPS.every((group) => (a[group.key] || groupDefault(group)) === (b[group.key] || groupDefault(group)))

// apiFetch answers with the Response; a refusal carries the server's reason.
async function body(request) {
  const res = await request
  const data = await res.json().catch(() => ({}))
  if (!res.ok) throw Object.assign(new Error(data?.detail || res.statusText), { detail: typeof data?.detail === 'string' ? data.detail : '' })
  return data
}

// Arrow keys move the choice within a group (wrapping), Home and End jump to
// its ends; only the chosen option is a Tab stop.
function radioKeys(event, values, index, choose) {
  const last = values.length - 1
  const to = { ArrowRight: index + 1, ArrowDown: index + 1, ArrowLeft: index - 1, ArrowUp: index - 1, Home: 0, End: last }[event.key]
  if (to === undefined) return
  event.preventDefault()
  const next = to > last ? 0 : to < 0 ? last : to
  choose(values[next])
  event.currentTarget.parentElement?.children[next]?.focus()
}

// The saved choices and the Save or Reset on its way, shared by every visit
// to the page (a write keeps going after the page closes).
const writes = { pending: null, saved: null, count: 0, listeners: new Set(), done: new Set(), failed: new Set(), error: '' }
// The latest action that may paint, shared by every visit (see the top).
const paints = { turn: 0 }
const takeTurn = () => ++paints.turn
const isLatest = (turn) => turn === paints.turn
const onWritesChange = (listener) => {
  writes.listeners.add(listener)
  return () => writes.listeners.delete(listener)
}
const writing = () => writes.pending !== null
const announce = () => writes.listeners.forEach((listener) => listener())
const refusal = () => writes.error
// A new action answers the last refusal.
function clearRefusal() {
  if (!writes.error) return
  writes.error = ''
  announce()
}

// Paints the saved theme for `turn`: the shell's own copy when it has one,
// else the server's. Asked again when the paint lands: a newer action wins,
// and so does a newer saved theme in the shell's copy (the shell paints that
// one itself). Throws when neither copy can be had.
async function putSavedBack(queryClient, turn = takeTurn()) {
  const copy = queryClient.getQueryData(themeQueries.keys.all)
  const theme = copy?.css ? copy : await body(api.theme.get())
  const current = () => isLatest(turn) && queryClient.getQueryData(themeQueries.keys.all) === copy
  if (current()) themeService.applyThemeToDom(theme.css, theme.bg, theme.mode, { shouldPaint: current })
}

// Sends one write, paints and adopts the theme it returns, and hands the saved
// choices to whichever page is open by then. A refusal stays with the page
// that still shows its unsaved choices; otherwise the saved theme is painted
// back here and the reason kept for whichever page shows it. Never throws:
// both outcomes are settled here.
async function runWrite(queryClient, request, failure) {
  takeTurn()
  const write = (async () => {
    const theme = await body(request())
    await themeService.adoptSavedTheme(queryClient, theme)
    return theme.customization || {}
  })()
  writes.pending = write
  announce()
  try {
    const saved = await write
    writes.saved = saved
    writes.count += 1
    writes.error = ''
    writes.done.forEach((listener) => listener(saved))
    return saved
  } catch (err) {
    const reason = err?.detail || failure
    const kept = [...writes.failed].some((keeps) => keeps(reason))
    if (!kept) {
      writes.error = reason
      putSavedBack(queryClient).catch(() => {})
    }
    return null
  } finally {
    if (writes.pending === write) writes.pending = null
    announce()
  }
}

// Bumps whenever the shell's copy of the saved theme is replaced.
function useSavedThemeRevision(queryClient) {
  const revision = useRef(0)
  const subscribe = useCallback((listener) => queryClient.getQueryCache().subscribe((event) => {
    if (event?.type !== 'updated' || event.action?.type !== 'success') return
    const key = event.query?.queryKey
    if (JSON.stringify(key) !== JSON.stringify(themeQueries.keys.all)) return
    revision.current += 1
    listener()
  }), [queryClient])
  return useSyncExternalStore(subscribe, () => revision.current, () => 0)
}

export default function CustomizationPage({ appearanceToggle }) {
  const queryClient = useQueryClient()
  const [choices, setChoices] = useState(null)
  const [saved, setSaved] = useState({})
  const [draft, setDraft] = useState({})
  const busy = useSyncExternalStore(onWritesChange, writing, writing)
  const refused = useSyncExternalStore(onWritesChange, refusal, refusal)
  const [ownError, setError] = useState('')
  const error = ownError || refused
  const dirtyRef = useRef(false)
  const dirty = !same(draft, saved)
  dirtyRef.current = dirty

  const restoreSaved = useCallback((turn) => putSavedBack(queryClient, turn), [queryClient])

  useEffect(() => {
    let live = true
    const countAtOpen = writes.count
    body(api.theme.customization()).then((res) => {
      if (!live) return
      const accents = res.accents || []
      setChoices({ accents, themeAccent: res.theme_accent || '', backgrounds: res.backgrounds || [], ...Object.fromEntries(GROUPS.map((g) => [g.key, res[g.key] || g.values])) })
      // A write that finished after this request left may be newer than its answer.
      const current = writes.count !== countAtOpen ? writes.saved : res.customization || {}
      setSaved(current)
      setDraft(current)
    }).catch(() => live && setError('Could not load Customization. Check your connection and try again.'))
    return () => { live = false }
  }, [])

  // A Save or Reset finishing, from this visit or an earlier one, is what is
  // saved now: the page shows it and the next write starts from it.
  useEffect(() => {
    const done = (current) => { setSaved(current); setDraft(current) }
    writes.done.add(done)
    return () => writes.done.delete(done)
  }, [])

  // A refused Save or Reset: a page still showing its unsaved choices keeps
  // them, their preview and the bar, with the reason. Otherwise the store
  // paints the saved theme back and keeps the reason (shown above).
  useEffect(() => {
    const keeps = (reason) => {
      if (!dirtyRef.current) return false
      setError(reason)
      return true
    }
    writes.failed.add(keeps)
    return () => writes.failed.delete(keeps)
  }, [])

  // Leaving the page with an unsaved preview showing puts the saved theme
  // back, which also drops any preview still on its way (a write on its way
  // paints its own answer instead). A page showing the saved choices takes no
  // turn: a Cancel or a refusal still putting the saved theme back finishes.
  useEffect(() => () => {
    if (dirtyRef.current && !writing()) restoreSaved().catch(() => {})
  }, [restoreSaved])

  const preview = useCallback(async (next) => {
    const turn = takeTurn()
    setError('')
    clearRefusal()
    try {
      if (same(next, saved)) {
        await restoreSaved(turn)
        return
      }
      const theme = await body(api.theme.previewCustomization(next))
      if (isLatest(turn)) themeService.applyThemeToDom(theme.css, theme.bg, theme.mode, { preview: true, shouldPaint: () => isLatest(turn) })
    } catch (err) {
      if (isLatest(turn)) setError(err?.detail || 'Could not show this change.')
    }
  }, [saved, restoreSaved])

  // A new saved theme (the light/dark switch's answer, an edit elsewhere) is
  // painted over the preview; show the unsaved choices again on top of it.
  const savedRevision = useSavedThemeRevision(queryClient)
  const revisionRef = useRef(savedRevision)
  useEffect(() => {
    if (revisionRef.current === savedRevision) return
    revisionRef.current = savedRevision
    if (dirtyRef.current && !writing()) preview(draft)
  }, [savedRevision, draft, preview])

  function pick(change) {
    if (busy) return
    const next = { ...draft, ...change }
    setDraft(next)
    preview(next)
  }

  async function write(request, failure) {
    setError('')
    clearRefusal()
    await runWrite(queryClient, request, failure)
  }

  const save = () => write(() => api.theme.saveCustomization(draft), 'Could not save. Check your connection and try again.')

  async function cancel() {
    const turn = takeTurn()
    const draftBefore = draft
    setDraft(saved)
    setError('')
    clearRefusal()
    try {
      await restoreSaved(turn)
    } catch {
      // The preview is still painted: keep it as the draft so the bar stays.
      if (isLatest(turn)) {
        setDraft(draftBefore)
        setError('Could not put the saved look back. Check your connection and try again.')
      }
    }
  }

  const reset = () => write(() => api.theme.resetCustomization(), 'Could not reset. Check your connection and try again.')

  // The first swatch is the default: the theme's own accent (Möbius purple
  // unless the theme brings another), in its own colour. Choosing it saves
  // nothing, so that colour is not offered a second time among the others.
  const themeAccent = choices?.themeAccent || ''
  const accent = draft.accent === themeAccent ? '' : draft.accent || ''
  const hasSaved = !same(saved, {})
  const locked = !choices || busy
  const accentLabels = new Map((choices?.accents || []).map(({ value, label }) => [value, label]))
  const accentValues = ['', ...[...accentLabels.keys()].filter((value) => value !== themeAccent)]
  const accentName = (value) => value
    ? accentLabels.get(value) || value
    : `${accentLabels.get(themeAccent) || 'Theme'} (default)`
  const pickAccent = (value) => pick({ accent: value })

  // Each background swatch shows its page and panel in the mode Möbius is in.
  const background = draft.background || ''
  const backgroundValues = ['', ...(choices?.backgrounds || []).map(({ value }) => value)]
  const pickBackground = (value) => pick({ background: value })
  const backgroundLabel = background ? (choices?.backgrounds || []).find(({ value }) => value === background)?.label || background : 'Theme'
  const light = typeof document !== 'undefined' && document.documentElement.getAttribute('data-theme') === 'light'

  function choiceRow(group) {
    const current = draft[group.key] || groupDefault(group)
    const titleId = `customize-${group.key}-title`
    const values = choices?.[group.key] || group.values
    const choose = (value) => pick({ [group.key]: value })
    return (
      <div key={group.key} className="settings-item settings-item--block customize__row">
        <span className="settings-item__body">
          <span className="settings-item__title" id={titleId}>{group.title}</span>
          <span className="settings-item__sub settings-item__sub--wrap">{group.desc}</span>
        </span>
        <div className="customize__seg" role="radiogroup" aria-labelledby={titleId}>
          {values.map((value, index) => (
            <button
              key={value}
              type="button"
              role="radio"
              aria-checked={current === value}
              tabIndex={current === value ? 0 : -1}
              className={`customize__seg-option${current === value ? ' customize__seg-option--active' : ''}`}
              onClick={() => choose(value)}
              onKeyDown={(event) => radioKeys(event, values, index, choose)}
              disabled={locked}
            >
              {group.labels[value] || value}
            </button>
          ))}
        </div>
        {group.key === 'text' && (
          <div className={`customize__preview customize__preview--text${current === 'large' ? ' is-large' : ''}`} aria-hidden="true">
            <span>How can I help you today?</span>
            <span className="customize__preview-sub">Text preview</span>
          </div>
        )}
        {group.key === 'chat_width' && (
          <div className={`customize__preview customize__preview--width${current === 'wide' ? ' is-wide' : ''}`} aria-hidden="true">
            <span /><span /><span />
          </div>
        )}
      </div>
    )
  }

  return (
    <div className="customize">
      {error && <Alert color="danger" variant="soft" description={error} />}

      {SECTIONS.map((section) => (
        <section key={section.key} className="settings-group" aria-labelledby={`customize-${section.key}-heading`}>
          <div className="settings-group__head">
            <div className="settings-group__heading">
              <h2 className="settings-group__title" id={`customize-${section.key}-heading`}>{section.title}</h2>
            </div>
          </div>
          <div className="settings-list">
            {section.key === 'appearance' && (
              <>
                <div className="settings-item">
                  <span className="settings-item__body">
                    <span className="settings-item__title" id="customize-mode-title">Theme</span>
                    <span className="settings-item__sub">Across Möbius and its apps.</span>
                  </span>
                  {appearanceToggle}
                </div>
                <div className="settings-item settings-item--block customize__row customize__row--accent">
                  <span className="settings-item__body">
                    <span className="settings-item__title" id="customize-accent-title">Accent color</span>
                    <span className="settings-item__sub settings-item__sub--wrap">The Send button, counts, dots and focus rings.</span>
                  </span>
                  <div className="customize__swatches" role="radiogroup" aria-labelledby="customize-accent-title">
                    {accentValues.map((value, index) => {
                      const color = value || themeAccent
                      return (
                        <button
                          key={value || 'theme'}
                          type="button"
                          role="radio"
                          aria-checked={accent === value}
                          aria-label={accentName(value)}
                          title={accentName(value)}
                          tabIndex={accent === value ? 0 : -1}
                          className={`customize__swatch${color ? '' : ' customize__swatch--unread'}${LIGHT_SWATCH.has(color) ? ' customize__swatch--light' : ''}`}
                          style={color ? { '--swatch': color } : undefined}
                          onClick={() => pickAccent(value)}
                          onKeyDown={(event) => radioKeys(event, accentValues, index, pickAccent)}
                          disabled={locked}
                        >
                          <span className="customize__dot" aria-hidden="true">
                            {accent === value && (
                              <svg viewBox="0 0 16 16" width="16" height="16"><path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" /></svg>
                            )}
                          </span>
                        </button>
                      )
                    })}
                  </div>
                  <span className="customize__selected" aria-hidden="true">Selected: {accentName(accent)}</span>
                </div>
                <div className="settings-item settings-item--block customize__row customize__row--accent">
                  <span className="settings-item__body">
                    <span className="settings-item__title" id="customize-background-title">Background</span>
                    <span className="settings-item__sub settings-item__sub--wrap">The page, panels and letters of a Look from the Design System. The accent stays.</span>
                  </span>
                  <div className="customize__swatches" role="radiogroup" aria-labelledby="customize-background-title">
                    {backgroundValues.map((value, index) => {
                      const entry = value ? choices.backgrounds[index - 1] : null
                      const label = entry ? entry.label : 'Theme'
                      return (
                        <button
                          key={value || 'theme'}
                          type="button"
                          role="radio"
                          aria-checked={background === value}
                          aria-label={entry ? label : "Theme's own background"}
                          title={entry ? label : "Theme's own background"}
                          tabIndex={background === value ? 0 : -1}
                          className={`customize__swatch customize__swatch--bg${entry ? '' : ' customize__swatch--theme'}${entry && light ? ' customize__swatch--light' : ''}`}
                          style={entry ? { '--swatch-page': light ? entry.light : entry.dark, '--swatch-panel': light ? entry.light_panel : entry.dark_panel } : undefined}
                          onClick={() => pickBackground(value)}
                          onKeyDown={(event) => radioKeys(event, backgroundValues, index, pickBackground)}
                          disabled={locked}
                        >
                          <span className="customize__dot" aria-hidden="true">
                            {background === value && (
                              <svg viewBox="0 0 16 16" width="16" height="16"><path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" /></svg>
                            )}
                          </span>
                        </button>
                      )
                    })}
                  </div>
                  <span className="customize__selected" aria-hidden="true">Selected: {backgroundLabel}</span>
                </div>
              </>
            )}
            {GROUPS.filter((group) => group.section === section.key).map(choiceRow)}
            {section.key === 'sidebar' && <GroupRecentsRow />}
          </div>
        </section>
      ))}

      <button
        type="button"
        className="customize__reset"
        onClick={reset}
        disabled={busy || (!hasSaved && !dirty)}
      >
        Reset to defaults
      </button>

      {dirty && (
        <div className="customize__bar" role="region" aria-label="Unsaved changes">
          <span className="customize__bar-text">Previewing changes</span>
          <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={cancel} disabled={busy}>Cancel</button>
          <button type="button" className="settings__btn settings__btn--sm" onClick={save} disabled={busy}>Save</button>
        </div>
      )}
    </div>
  )
}
