/* Settings → Customization: light or dark, the accent, corners, text size,
   chat width, sidebar and density, laid over whatever theme Möbius wears
   (backend theme_custom.py).

   Edit mode: every pick paints at once from the server's preview, and a bar
   offers Cancel or Save; leaving the page without saving puts the saved theme
   back. "Reset to default" drops the choices and keeps the theme underneath. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Alert } from '@openai/apps-sdk-ui/components/Alert'
import { api } from '../../api/client.js'
import * as themeService from '../../lib/themeService.js'
import './CustomizationPage.css'

// Each choice is a segmented row; the first value is the default and is
// never saved (backend theme_custom.py keeps the same lists).
const GROUPS = [
  { key: 'corners', title: 'Corners', desc: 'Menus, windows and switches.',
    values: ['sharp', 'default', 'round'], defaultValue: 'default',
    labels: { sharp: 'Sharp', default: 'Default', round: 'Round' } },
  { key: 'text', title: 'Text size', desc: 'Chat messages and the message field.',
    values: ['default', 'large'], labels: { default: 'Default', large: 'Large' } },
  { key: 'chat_width', title: 'Chat width', desc: 'How wide a conversation reads on a large screen.',
    values: ['normal', 'wide'], labels: { normal: 'Normal', wide: 'Wide' } },
  { key: 'sidebar', title: 'Sidebar', desc: 'On a computer. Icons keeps a narrow strip, Hidden leaves a handle on the left edge, Auto opens it while the pointer is at that edge.',
    values: ['shown', 'icons', 'hidden', 'auto'], labels: { shown: 'Shown', icons: 'Icons', hidden: 'Hidden', auto: 'Auto' } },
  { key: 'density', title: 'Density', desc: 'Sidebar rows with a mouse or trackpad. Touch keeps its larger rows.',
    values: ['comfortable', 'compact'], labels: { comfortable: 'Comfortable', compact: 'Compact' } },
]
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

async function paintSaved() {
  const theme = await body(api.theme.get())
  themeService.applyThemeToDom(theme.css, theme.bg, theme.mode)
}

export default function CustomizationPage({ appearanceToggle, themeMode }) {
  const queryClient = useQueryClient()
  const [choices, setChoices] = useState(null)
  const [saved, setSaved] = useState({})
  const [draft, setDraft] = useState({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const previewTurn = useRef(0)
  const dirtyRef = useRef(false)
  const dirty = !same(draft, saved)
  dirtyRef.current = dirty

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

  // Leaving the page with an unsaved preview puts the saved theme back.
  useEffect(() => () => {
    if (dirtyRef.current) paintSaved().catch(() => {})
  }, [])

  const preview = useCallback(async (next) => {
    const turn = ++previewTurn.current
    setError('')
    try {
      if (same(next, saved)) {
        await paintSaved()
        return
      }
      const theme = await body(api.theme.previewCustomization(next))
      if (turn === previewTurn.current) themeService.applyThemeToDom(theme.css, theme.bg, theme.mode)
    } catch (err) {
      if (turn === previewTurn.current) setError(err?.detail || 'Could not show this change.')
    }
  }, [saved])

  // The light/dark switch repaints the saved theme; show the draft again in the new mode.
  const modeRef = useRef(themeMode)
  useEffect(() => {
    if (modeRef.current === themeMode) return
    modeRef.current = themeMode
    if (dirtyRef.current) preview(draft)
  }, [themeMode, draft, preview])

  function pick(change) {
    const next = { ...draft, ...change }
    setDraft(next)
    preview(next)
  }

  async function save() {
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
    previewTurn.current++
    setDraft(saved)
    setError('')
    await paintSaved().catch(() => {})
  }

  async function reset() {
    setBusy(true)
    setError('')
    previewTurn.current++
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

  return (
    <div className="customize">
      {error && <Alert color="danger" variant="soft" description={error} />}

      <section className="settings-group" aria-labelledby="customize-mode-title">
        <div className="settings-list">
          <div className="settings-item">
            <span className="settings-item__body">
              <span className="settings-item__title" id="customize-mode-title">Light or dark</span>
              <span className="settings-item__sub">For all of Möbius and its apps.</span>
            </span>
            {appearanceToggle}
          </div>
        </div>
      </section>

      <section className="settings-group" aria-labelledby="customize-accent-title">
        <div className="settings-group__head">
          <div className="settings-group__heading">
            <h2 className="settings-group__title" id="customize-accent-title">Accent</h2>
            <p className="settings-group__desc">A small detail: dots, focus rings and the selected item.</p>
          </div>
        </div>
        <div className="customize__swatches" role="radiogroup" aria-labelledby="customize-accent-title">
          <button
            type="button"
            role="radio"
            aria-checked={!accent}
            className="customize__swatch customize__swatch--theme"
            onClick={() => pick({ accent: '' })}
            disabled={!choices}
          >
            <span className="customize__dot customize__dot--theme" aria-hidden="true" />
            <span className="customize__swatch-label">Theme</span>
          </button>
          {(choices?.accents || []).map(({ value, label }) => (
            <button
              key={value}
              type="button"
              role="radio"
              aria-checked={accent === value}
              className="customize__swatch"
              onClick={() => pick({ accent: value })}
            >
              <span className="customize__dot" style={{ background: value }} aria-hidden="true" />
              <span className="customize__swatch-label">{label}</span>
            </button>
          ))}
        </div>
      </section>

      {GROUPS.map((group) => {
        const current = draft[group.key] || groupDefault(group)
        const titleId = `customize-${group.key}-title`
        return (
          <section key={group.key} className="settings-group" aria-labelledby={titleId}>
            <div className="settings-group__head">
              <div className="settings-group__heading">
                <h2 className="settings-group__title" id={titleId}>{group.title}</h2>
                <p className="settings-group__desc">{group.desc}</p>
              </div>
            </div>
            <div className="customize__seg" role="radiogroup" aria-labelledby={titleId}>
              {(choices?.[group.key] || group.values).map((value) => (
                <button
                  key={value}
                  type="button"
                  role="radio"
                  aria-checked={current === value}
                  className={`customize__seg-option${current === value ? ' customize__seg-option--active' : ''}`}
                  onClick={() => pick({ [group.key]: value })}
                  disabled={!choices}
                >
                  {group.labels[value] || value}
                </button>
              ))}
            </div>
          </section>
        )
      })}

      <section className="settings-group" aria-labelledby="customize-reset-title">
        <div className="settings-list">
          <div className="settings-item">
            <span className="settings-item__body">
              <span className="settings-item__title" id="customize-reset-title">Reset to default</span>
              <span className="settings-item__sub settings-item__sub--wrap">Everything on this page goes back to default. Your theme stays.</span>
            </span>
            <button
              type="button"
              className="settings__btn settings__btn--outline settings__btn--sm"
              onClick={reset}
              disabled={busy || (!hasSaved && !dirty)}
            >
              Reset
            </button>
          </div>
        </div>
      </section>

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
