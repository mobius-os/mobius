/* Settings → Customization: light or dark, the accent, corners, text size,
   chat width, sidebar and density, laid over whatever theme Möbius wears
   (backend theme_custom.py).

   Edit mode: every pick paints at once from the server's preview, and a bar
   offers Cancel or Save; leaving the page without saving puts the saved theme
   back. "Reset to default" drops the choices and keeps the theme underneath.

   Only the latest action may paint: each pick, Cancel, Save, Reset and leaving
   the page starts a new turn, and an answer for an older turn is dropped. The
   saved theme is put back from the shell's own copy (the theme query), so
   Cancel works without a request. Choices are locked while Save or Reset is
   writing, so no pick can be lost under the answer. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Alert } from '@openai/apps-sdk-ui/components/Alert'
import { api } from '../../api/client.js'
import { themeQueries } from '../../hooks/queries.js'
import * as themeService from '../../lib/themeService.js'
import './CustomizationPage.css'

// Each choice is a segmented row; the first value is the default and is
// never saved (backend theme_custom.py keeps the same lists).
const GROUPS = [
  { key: 'corners', section: 'appearance', title: 'Corner style', desc: 'Menus, windows and switches.',
    values: ['sharp', 'default', 'round'], defaultValue: 'default',
    labels: { sharp: 'Sharp', default: 'Default', round: 'Round' } },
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
  { key: 'sidebar', title: 'Sidebar and density' },
]
// A light swatch takes a dark check mark, a deep one a white check.
const LIGHT_SWATCH = new Set(['#22d3ee', '#cba6f7', '#ebbcba'])
const groupDefault = (group) => group.defaultValue || group.values[0]

const same = (a, b) => (a.accent || '') === (b.accent || '')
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

export default function CustomizationPage({ appearanceToggle, themeMode }) {
  const queryClient = useQueryClient()
  const [choices, setChoices] = useState(null)
  const [saved, setSaved] = useState({})
  const [draft, setDraft] = useState({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const turnRef = useRef(0)
  const dirtyRef = useRef(false)
  const dirty = !same(draft, saved)
  dirtyRef.current = dirty
  const newTurn = () => ++turnRef.current
  const isCurrent = (turn) => turn === turnRef.current

  // The saved theme, painted from the shell's own copy when it has one.
  const restoreSaved = useCallback(async (turn) => {
    const local = queryClient.getQueryData(themeQueries.keys.all)
    const theme = local?.css ? local : await body(api.theme.get())
    if (turn === turnRef.current) themeService.applyThemeToDom(theme.css, theme.bg, theme.mode)
  }, [queryClient])

  useEffect(() => {
    let live = true
    body(api.theme.customization()).then((res) => {
      if (!live) return
      setChoices({ accents: res.accents || [], ...Object.fromEntries(GROUPS.map((g) => [g.key, res[g.key] || g.values])) })
      setSaved(res.customization || {})
      setDraft(res.customization || {})
    }).catch(() => live && setError('Could not load Customization. Check your connection and try again.'))
    return () => { live = false }
  }, [])

  // Leaving the page drops any preview still on its way and, with an
  // unsaved preview showing, puts the saved theme back.
  useEffect(() => () => {
    const turn = ++turnRef.current
    if (dirtyRef.current) restoreSaved(turn).catch(() => {})
  }, [restoreSaved])

  const preview = useCallback(async (next) => {
    const turn = ++turnRef.current
    setError('')
    try {
      if (same(next, saved)) {
        await restoreSaved(turn)
        return
      }
      const theme = await body(api.theme.previewCustomization(next))
      if (turn === turnRef.current) themeService.applyThemeToDom(theme.css, theme.bg, theme.mode)
    } catch (err) {
      if (turn === turnRef.current) setError(err?.detail || 'Could not show this change.')
    }
  }, [saved, restoreSaved])

  // The light/dark switch repaints the saved theme; show the draft again in the new mode.
  const modeRef = useRef(themeMode)
  useEffect(() => {
    if (modeRef.current === themeMode) return
    modeRef.current = themeMode
    if (dirtyRef.current) preview(draft)
  }, [themeMode, draft, preview])

  function pick(change) {
    if (busy) return
    const next = { ...draft, ...change }
    setDraft(next)
    preview(next)
  }

  async function save() {
    newTurn()
    setBusy(true)
    setError('')
    try {
      const theme = await body(api.theme.saveCustomization(draft))
      await themeService.adoptSavedTheme(queryClient, theme)
      setSaved(theme.customization || {})
      setDraft(theme.customization || {})
    } catch (err) {
      setError(err?.detail || 'Could not save. Check your connection and try again.')
    } finally {
      setBusy(false)
    }
  }

  async function cancel() {
    const turn = newTurn()
    const draftBefore = draft
    setDraft(saved)
    setError('')
    try {
      await restoreSaved(turn)
    } catch {
      // The preview is still painted: keep it as the draft so the bar stays.
      if (isCurrent(turn)) {
        setDraft(draftBefore)
        setError('Could not put the saved look back. Check your connection and try again.')
      }
    }
  }

  async function reset() {
    newTurn()
    setBusy(true)
    setError('')
    try {
      const theme = await body(api.theme.resetCustomization())
      await themeService.adoptSavedTheme(queryClient, theme)
      setSaved({})
      setDraft({})
    } catch (err) {
      setError(err?.detail || 'Could not reset. Check your connection and try again.')
    } finally {
      setBusy(false)
    }
  }

  const accent = draft.accent || ''
  const hasSaved = !same(saved, {})
  const locked = !choices || busy
  const accentValues = ['', ...(choices?.accents || []).map(({ value }) => value)]
  const pickAccent = (value) => pick({ accent: value })

  const accentLabel = accent ? (choices?.accents || []).find(({ value }) => value === accent)?.label || accent : 'Theme'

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
                    <span className="settings-item__sub settings-item__sub--wrap">A small detail: dots, focus rings and the selected item.</span>
                  </span>
                  <div className="customize__swatches" role="radiogroup" aria-labelledby="customize-accent-title">
                    {accentValues.map((value, index) => {
                      const label = value ? choices.accents[index - 1].label : 'Theme'
                      return (
                        <button
                          key={value || 'theme'}
                          type="button"
                          role="radio"
                          aria-checked={accent === value}
                          aria-label={value ? label : "Theme's own accent"}
                          title={value ? label : "Theme's own accent"}
                          tabIndex={accent === value ? 0 : -1}
                          className={`customize__swatch${value ? '' : ' customize__swatch--theme'}${LIGHT_SWATCH.has(value) ? ' customize__swatch--light' : ''}`}
                          style={value ? { '--swatch': value } : undefined}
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
                  <span className="customize__selected" aria-hidden="true">Selected: {accentLabel}</span>
                </div>
              </>
            )}
            {GROUPS.filter((group) => group.section === section.key).map(choiceRow)}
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
