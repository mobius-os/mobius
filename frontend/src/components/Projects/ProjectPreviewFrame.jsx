/* ProjectPreviewFrame gives opaque project HTML a browser-private test-data namespace. */
import { useCallback, useEffect, useMemo, useRef } from 'react'
import useProjectTheme from '../../hooks/useProjectTheme.js'
import { projectPreviewSandbox } from '../../lib/projectPreview.js'
import {
  applyProjectPreviewStorageRequest,
  PROJECT_PREVIEW_STORAGE_EVENT,
  projectPreviewStorageKey,
  readProjectPreviewStore,
} from '../../lib/projectPreviewStorage.js'

// `allowFullscreen` lets the page take the whole screen itself (a slideshow or
// a video, or a game). `readOnlyStorage` (a
// thumbnail) answers the page's reads but never stores its writes, so a
// picture of a result cannot change its test data. `savedStore` (a result's
// own tab) replaces the browser-private namespace with the result's server-side
// saves: { values, save(path, value), remove(path) }; `values` must be the same
// snapshot embedded in srcDoc.
export default function ProjectPreviewFrame({ projectId, sourcePath, title, className, srcDoc, allowFullscreen = false, readOnlyStorage = false, savedStore = null }) {
  const frameRef = useRef(null)
  const savedRef = useRef(null)
  savedRef.current = savedStore
  const savedValues = useRef({})
  useEffect(() => { savedValues.current = { ...(savedStore?.values || {}) } }, [savedStore])
  const inheritsTheme = useMemo(() => {
    if (typeof document === 'undefined') return false
    // Template contents remain inert: checking opt-in cannot fetch HTML resources.
    const template = document.createElement('template')
    template.innerHTML = srcDoc || ''
    return template.content.querySelector('meta[name="mobius-theme"]')?.content === 'inherit'
  }, [srcDoc])
  const theme = useProjectTheme(projectId, inheritsTheme)
  const sendTheme = useCallback(() => {
    if (inheritsTheme && theme.data) frameRef.current?.contentWindow?.postMessage({
      type: 'mobius:project-theme', theme: theme.data,
    }, '*')
  }, [inheritsTheme, theme.data])
  useEffect(sendTheme, [sendTheme])
  const storageKey = useMemo(
    () => projectPreviewStorageKey(projectId, sourcePath),
    [projectId, sourcePath],
  )

  useEffect(() => {
    const notifyFrame = (path, value) => frameRef.current?.contentWindow?.postMessage({
      type: 'mobius:project-preview-storage-changed', path, value,
    }, '*')
    const onMessage = event => {
      if (event.source !== frameRef.current?.contentWindow) return
      const message = event.data
      if (!message || message.type !== 'mobius:project-preview-storage') return
      const response = {
        type: 'mobius:project-preview-storage-result',
        requestId: message.requestId,
      }
      const remote = savedRef.current
      if (remote) {
        const reply = event.source
        void applySavedStoreRequest(remote, savedValues.current, message).then(
          value => { response.value = value },
          cause => { response.error = cause?.message || 'Saved data could not be stored.' },
        ).then(() => reply.postMessage(response, '*'))
        return
      }
      try {
        response.value = applyProjectPreviewStorageRequest(localStorage, storageKey, message, { readOnly: readOnlyStorage })
        if (!readOnlyStorage && (message.method === 'set' || message.method === 'delete')) {
          const value = message.method === 'delete' ? null : message.value
          window.dispatchEvent(new CustomEvent(PROJECT_PREVIEW_STORAGE_EVENT, {
            detail: { storageKey, path: message.path, value },
          }))
        }
      } catch (cause) {
        response.error = cause?.message || 'Personal preview data could not be saved.'
      }
      event.source.postMessage(response, '*')
    }
    const onLocalChange = event => {
      if (event.detail?.storageKey === storageKey) {
        notifyFrame(event.detail.path, event.detail.value)
      }
    }
    const onStorage = event => {
      if (event.key !== storageKey) return
      let previous = {}
      try {
        previous = event.oldValue ? JSON.parse(event.oldValue) : {}
      } catch {
        // A malformed old browser value should not break the live preview bridge.
      }
      const next = readProjectPreviewStore(localStorage, storageKey)
      for (const path of new Set([...Object.keys(previous), ...Object.keys(next)])) {
        if (JSON.stringify(previous[path]) !== JSON.stringify(next[path])) {
          notifyFrame(path, Object.hasOwn(next, path) ? next[path] : null)
        }
      }
    }
    window.addEventListener('message', onMessage)
    window.addEventListener(PROJECT_PREVIEW_STORAGE_EVENT, onLocalChange)
    window.addEventListener('storage', onStorage)
    return () => {
      window.removeEventListener('message', onMessage)
      window.removeEventListener(PROJECT_PREVIEW_STORAGE_EVENT, onLocalChange)
      window.removeEventListener('storage', onStorage)
    }
  }, [storageKey, readOnlyStorage])

  return <>
    {inheritsTheme && theme.isError && <p role="alert">The inherited theme could not load. <button type="button" onClick={() => theme.refetch()}>Retry theme</button></p>}
    <iframe
    ref={frameRef}
    title={title}
    className={className}
    sandbox={projectPreviewSandbox()}
    allow={allowFullscreen ? 'fullscreen' : undefined}
    srcDoc={srcDoc}
    onLoad={() => {
      frameRef.current?.contentWindow?.postMessage({ type: 'mobius:project-preview-storage-connected' }, '*')
      sendTheme()
    }}
  /></>
}

async function applySavedStoreRequest(store, values, message) {
  const path = message.path == null ? '' : String(message.path)
  if (message.method === 'list') return Object.keys(values).filter(key => key.startsWith(path)).sort()
  if (message.method === 'get') return Object.hasOwn(values, path) ? values[path] : null
  if (message.method === 'set') {
    await store.save(path, message.value)
    values[path] = message.value
    return message.value
  }
  if (message.method === 'delete') {
    await store.remove(path)
    delete values[path]
    return null
  }
  throw new Error('Unsupported storage operation.')
}
