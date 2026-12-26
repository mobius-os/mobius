/* Runs the parts of Möbius an app draws inside the shell's page. Only an app
   made on this Möbius has any (backend app_page_code.py); its script shares the
   page's React and gets a small toolkit as `mobius/page`.

   A part that breaks while drawing is caught where it is shown
   (AppExtras/part.jsx). One that hangs the page cannot be, so an app's version
   is noted before its code runs or draws, and cleared once the page has painted
   or is left, which a hung page cannot do. A note whose page is gone means that
   code took it down: it stays off until the app changes. */
import * as React from 'react'
import * as jsxRuntime from 'react/jsx-runtime'
import * as ReactDOM from 'react-dom'
import * as ReactDOMClient from 'react-dom/client'
import { apiFetch } from '../api/client.js'
import Button from '../components/ui/Button.jsx'
import Spinner from '../components/ui/Spinner.jsx'
import { recordClientError } from './errorLog.js'

/** What `import … from 'mobius/page'` gives an app (building-apps.md). It may
 *  gain names, never lose or change one. */
const toolkit = { Button, Spinner, apiFetch }

const RETRY_MS = 5000
const RUNNING_KEY = 'mobius:page-code-running'
const STOPPED_KEY = 'mobius:page-code-stopped'
// app id -> the version asked for, and the parts of the last one that ran.
const asked = new Map()
const ran = new Map()
const listeners = new Set()
let count = 0

const codeKey = app => `${app.id}:${app.contributes?.page_version}`

function stored(key) {
  try { return JSON.parse(localStorage.getItem(key)) || [] } catch { return [] }
}
function store(key, values) {
  try {
    if (values.length) localStorage.setItem(key, JSON.stringify(values))
    else localStorage.removeItem(key)
  } catch { /* Without storage a hang is not remembered; safe mode still works. */ }
}

// A note names its page, which holds a lock of that name for as long as it
// lives, so one that is only busy drawing in another window is not taken for
// one that hung.
const PAGE = `page-code-${Math.random().toString(36).slice(2)}`
const noted = key => `${PAGE} ${key}`

async function readNotes() {
  const { locks } = navigator
  locks?.request(PAGE, () => new Promise(() => {})).catch(() => {})
  const held = new Set((await locks?.query().catch(() => null))?.held.map(lock => lock.name))
  const gone = stored(RUNNING_KEY).filter(note => !held.has(note.split(' ')[0]))
  if (!gone.length) return
  store(STOPPED_KEY, [...new Set([...stored(STOPPED_KEY), ...gone.map(note => note.split(' ')[1])])])
  store(RUNNING_KEY, stored(RUNNING_KEY).filter(note => !gone.includes(note)))
}
let notesRead = null // once, when the first app's code is asked for

/** Whether this version of the app's page code took the page down before. */
const pageCodeStopped = app => stored(STOPPED_KEY).includes(codeKey(app))

const watched = new Set()

/** Note that this app's code is about to run, until the page has painted. A
 *  page in the background paints nothing, so there it is not noted. */
export function watchPageCode(app) {
  const key = codeKey(app)
  if (document.hidden || watched.has(key)) return
  watched.add(key)
  store(RUNNING_KEY, [...stored(RUNNING_KEY), noted(key)])
  const clear = () => {
    document.removeEventListener('visibilitychange', clear)
    window.removeEventListener('pagehide', clear)
    watched.delete(key)
    store(RUNNING_KEY, stored(RUNNING_KEY).filter(note => note !== noted(key)))
  }
  document.addEventListener('visibilitychange', clear)
  window.addEventListener('pagehide', clear)
  requestAnimationFrame(() => requestAnimationFrame(clear))
}

const page = {
  modules: {
    react: React, 'react/jsx-runtime': jsxRuntime, 'react-dom': ReactDOM,
    'react-dom/client': ReactDOMClient, 'mobius/page': toolkit,
  },
}

function runScript(source) {
  let parts = null
  page.define = defined => { parts = defined }
  globalThis.__mobiusPage = page // also how lib/appExtras.js knows app code ran
  // An inline classic script runs before append() returns.
  const script = document.createElement('script')
  script.textContent = source
  document.head.append(script)
  script.remove()
  if (!parts) throw new Error('The app’s page code did not start.')
  for (const [name, Drawn] of Object.entries(parts)) {
    // Anything else would break the screen around the part when drawn.
    if (typeof Drawn !== 'function' && !Drawn?.$$typeof) throw new Error(`The file for “${name}” does not export a component.`)
  }
  return parts
}

async function load(app) {
  await (notesRead ||= readNotes())
  if (pageCodeStopped(app)) throw new Error('Stopped: this version took the page down before.')
  let response
  try {
    response = await apiFetch(`/apps/${app.id}/page-code?v=${encodeURIComponent(app.contributes.page_version)}`)
  } catch { /* no connection */ }
  if (!response || [502, 503, 504].includes(response.status)) {
    // Out of reach or restarting: ask again when it may answer, unless a newer version was asked for.
    asked.delete(app.id)
    const again = () => { if (!asked.has(app.id)) loadPageCode(app) }
    if (navigator.onLine === false) window.addEventListener('online', again, { once: true })
    else setTimeout(again, RETRY_MS)
    return null
  }
  if (!response.ok) throw new Error(`The app’s page code could not be read (${response.status}).`)
  const source = await response.text()
  watchPageCode(app)
  return runScript(source)
}

/** Run this app's current version, once, also when it fails. The one before it keeps drawing until
 *  then, so an update never flashes Möbius's own part in between. */
export function loadPageCode(app) {
  const key = codeKey(app)
  if (asked.get(app.id) === key) return
  asked.set(app.id, key)
  load(app).then(parts => {
    if (!parts || asked.get(app.id) !== key) return
    ran.set(app.id, parts)
    count += 1
    listeners.forEach(listener => listener())
  }, error => {
    recordClientError({ where: `app-part:${app.slug}`, message: error?.message || error, error })
  })
}

/** The parts this app draws, by name, or null until its code has run. */
export const pageCode = app => ran.get(app.id) || null
export const pageCodeCount = () => count
export function subscribePageCode(listener) {
  listeners.add(listener)
  return () => listeners.delete(listener)
}
