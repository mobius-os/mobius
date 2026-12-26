import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { appQueries } from '../../../hooks/queries.js'
import {
  getArtifactPreviewCache, openArtifactPreview, subscribeToPreviewSession,
} from './artifactPreviewCache.js'

function usePreviewViewport(artifact) {
  const ref = useRef(null)
  const [near, setNear] = useState(false)
  const [visible, setVisible] = useState(false)
  useEffect(() => {
    const node = ref.current
    if (!node) return undefined
    if (typeof IntersectionObserver === 'undefined') {
      setNear(true)
      setVisible(true)
      return undefined
    }
    function onFirstIntersection(options, enter) {
      const observer = new IntersectionObserver(entries => {
        if (!entries.some(entry => entry.isIntersecting)) return
        observer.disconnect()
        enter()
      }, options)
      observer.observe(node)
      return observer
    }
    // A window margin cannot extend through the transcript's overflow clip.
    // Fetch ahead of the transcript, but keep the iframe out until entry.
    const root = artifact ? node.closest('.chat__scroll') : null
    const prefetch = onFirstIntersection({ root, rootMargin: artifact ? '240px 0px' : '240px' }, () => setNear(true))
    const reveal = artifact ? onFirstIntersection({ root }, () => setVisible(true)) : null
    return () => {
      prefetch.disconnect()
      reveal?.disconnect()
    }
  }, [artifact])
  return [ref, near || visible, visible]
}

function PreviewFallback({ icon }) {
  return (
    <span className="md-app-card__preview-fallback">
      <img src={icon} alt="" loading="lazy" />
    </span>
  )
}

const getServerPreviewCache = () => null

function ArtifactPreview({ appId, appMissing, itemId, near, visible, fallbackIcon }) {
  const cache = useSyncExternalStore(subscribeToPreviewSession, getArtifactPreviewCache, getServerPreviewCache)
  const [state, setState] = useState(null)
  const [painted, setPainted] = useState(null)

  useEffect(() => {
    if (!near || !appId) return undefined
    const safeId = encodeURIComponent(itemId)
    const path = `/storage/apps/${appId}`
    const key = `${path}/${safeId}`
    setState(null)
    const load = (signal, cached) => import('./loadAppLinkPreview.js').then(({ loadArtifactPreview }) => (
      loadArtifactPreview(path, safeId, cached, signal)
    ))
    return openArtifactPreview(cache, key, load, next => {
      if (next.hidden) setPainted(null)
      setState({ cache, ...next })
    })
  }, [appId, itemId, near, cache])

  if (!visible) return null
  const active = state?.cache === cache ? state : null
  if (appMissing || active?.hidden) return <PreviewFallback icon={fallbackIcon} />
  const current = painted?.cache === cache ? painted.preview : null
  const next = active?.preview
  // Keep the old frame painted while a newer version loads. Stable version
  // keys let React promote the loaded frame without remounting it.
  const frames = [current, next?.version !== current?.version ? next : null].filter(Boolean)
  return frames.map(preview => (
    <iframe
      key={preview.version}
      title=""
      sandbox=""
      srcDoc={preview.html}
      tabIndex="-1"
      className={preview === current ? undefined : 'md-app-card__preview-staging'}
      onLoad={() => setPainted({ cache, preview })}
    />
  ))
}

function MapPreview({ appId, itemId, near, fallbackIcon }) {
  const [preview, setPreview] = useState(null)

  useEffect(() => {
    if (!near || !appId) return undefined
    const controller = new AbortController()
    let ownedUrls = []
    setPreview(null)
    import('./loadAppLinkPreview.js').then(({ loadMapPreview }) => (
      loadMapPreview(appId, itemId, controller.signal)
    )).then(next => {
      if (controller.signal.aborted) {
        next.tiles.forEach(url => URL.revokeObjectURL(url))
        return
      }
      ownedUrls = next.tiles
      setPreview(next)
    }).catch(() => {
      if (!controller.signal.aborted) setPreview(null)
    })
    return () => {
      controller.abort()
      ownedUrls.forEach(url => URL.revokeObjectURL(url))
    }
  }, [appId, itemId, near])

  if (!preview) return <PreviewFallback icon={fallbackIcon} />
  return (
    <span className="md-app-card__map">
      <span className="md-app-card__map-tiles">
        {preview.tiles.map((source) => <img src={source} alt="" key={source} />)}
      </span>
      {preview.pins.map((pin) => (
        <i key={pin.id} style={{ left: `${pin.left}%`, top: `${pin.top}%` }} />
      ))}
      <small>© OpenStreetMap</small>
    </span>
  )
}

export default function AppLinkPreview({ appId, card, fallbackIcon }) {
  const appsQuery = appQueries.list.useQuery()
  const appMissing = !appId && (appsQuery.data !== undefined || appsQuery.isError)
  const artifact = card.picture === 'artifact'
  const [hostRef, near, visible] = usePreviewViewport(artifact)
  const Preview = artifact ? ArtifactPreview : MapPreview
  return (
    <span ref={hostRef} className={`md-app-card__visual md-app-card__visual--${card.picture}`} aria-hidden="true">
      <Preview key={`${appId}:${card.itemId}`} {...{ appId, appMissing, itemId: card.itemId, near, visible, fallbackIcon }} />
    </span>
  )
}
