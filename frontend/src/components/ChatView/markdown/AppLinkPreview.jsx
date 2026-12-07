import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { apiFetch } from '../../../api/client.js'
import { appQueries } from '../../../hooks/queries.js'
import {
  getArtifactPreviewCache, invalidateArtifactPreview, readArtifactPreview,
  rememberArtifactPreview, subscribeToPreviewSession, trackArtifactPreviewRead,
} from './artifactPreviewCache.js'

function staticArtifactDocument(source) {
  const parser = new DOMParser()
  const document = parser.parseFromString(source, 'text/html')
  document.querySelectorAll(
    'script, iframe, frame, object, embed, portal, base, link[rel="stylesheet"], meta[http-equiv="refresh"]',
  ).forEach((node) => node.remove())
  const policy = document.createElement('meta')
  policy.httpEquiv = 'Content-Security-Policy'
  policy.content = "default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src 'none'; frame-src 'none'; connect-src 'none'"
  document.head.prepend(policy)
  return `<!doctype html>${document.documentElement.outerHTML}`
}

function longitudeToTile(value, zoom) {
  return ((Number(value) + 180) / 360) * (2 ** zoom)
}

function latitudeToTile(value, zoom) {
  const latitude = Math.max(-85.0511, Math.min(85.0511, Number(value)))
  const radians = latitude * Math.PI / 180
  return (1 - Math.asinh(Math.tan(radians)) / Math.PI) / 2 * (2 ** zoom)
}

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

async function responseJson(path, signal) {
  const response = await apiFetch(path, { signal, timeoutMs: 8000 })
  if (!response.ok) throw new Error(`Preview read failed: ${response.status}`)
  return response.json()
}

async function loadArtifactPreview(path, itemId, cached, signal) {
  const record = await apiFetch(`${path}/artifacts/${itemId}.json`, { signal, timeoutMs: 8000 })
  if (!record.ok) return artifactPreviewFailure(record.status)
  const version = Number((await record.json())?.current_version) || 1
  if (cached?.version === version) return cached

  const response = await apiFetch(`${path}/versions/${itemId}/v${version}.html`, { signal, timeoutMs: 8000 })
  if (!response.ok) return artifactPreviewFailure(response.status)
  return { version, html: staticArtifactDocument(await response.text()) }
}

function artifactPreviewFailure(status) {
  // Do not keep showing a deleted page or one the session can no longer read.
  return { failure: [401, 403, 404, 410].includes(status) ? 'unavailable' : 'temporary' }
}

async function mapPreview(appId, itemId, signal) {
  const record = await responseJson(
    `/storage/apps/${appId}/maps/${encodeURIComponent(itemId)}.json`,
    signal,
  )
  const center = record?.center || record?.origin
  if (!center) throw new Error('Map preview has no center.')
  const zoom = Math.max(11, Math.min(15, Math.floor(Number(record.zoom) || 15) - 2))
  const centerX = longitudeToTile(center.lon, zoom)
  const centerY = latitudeToTile(center.lat, zoom)
  const baseX = Math.floor(centerX) - 1
  const baseY = Math.floor(centerY)
  const modulus = 2 ** zoom
  const blobs = await Promise.all([0, 1, 2].map(async (index) => {
    const x = ((baseX + index) % modulus + modulus) % modulus
    const source = `https://tile.openstreetmap.org/${zoom}/${x}/${baseY}.png`
    const response = await apiFetch(`/proxy?url=${encodeURIComponent(source)}`, {
      signal,
      timeoutMs: 8000,
    })
    if (!response.ok) throw new Error(`Map tile failed: ${response.status}`)
    return response.blob()
  }))
  const tiles = blobs.map((blob) => URL.createObjectURL(blob))
  const pins = (record.places || []).map((place) => ({
    id: place.id,
    left: (longitudeToTile(place.lon, zoom) - baseX) / 3 * 100,
    top: (latitudeToTile(place.lat, zoom) - baseY) * 100,
  })).filter((pin) => pin.left >= 0 && pin.left <= 100 && pin.top >= 0 && pin.top <= 100)
  return { type: 'map', tiles, pins }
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
  const [request, setRequest] = useState(null)
  const [painted, setPainted] = useState(null)

  useEffect(() => {
    if (!near || !appId) return undefined
    const controller = new AbortController()
    const { signal } = controller
    const safeId = encodeURIComponent(itemId)
    const path = `/storage/apps/${appId}`
    const key = `${path}/${safeId}`
    const read = trackArtifactPreviewRead(cache, key, () => {
      setPainted(null)
      setRequest({ cache, failed: true })
    })
    const cached = readArtifactPreview(cache, key)
    if (cached) setRequest({ cache, preview: cached })
    loadArtifactPreview(path, safeId, cached, signal).then(preview => {
      if (signal.aborted || read.invalidated || cache !== getArtifactPreviewCache()) return
      if (preview.failure) {
        if (preview.failure === 'temporary') {
          const usable = read.latestPreview?.() || cached
          if (usable) {
            setRequest({ cache, preview: usable })
            return
          }
        }
        if (preview.failure === 'unavailable') invalidateArtifactPreview(cache, key)
        setPainted(null)
        setRequest({ cache, failed: true })
      } else {
        const current = rememberArtifactPreview(cache, key, preview, read)
        if (current) setRequest({ cache, preview: current })
      }
    }).catch(() => {
      if (signal.aborted || read.invalidated) return
      const usable = read.latestPreview?.() || cached
      if (usable) setRequest({ cache, preview: usable })
      else setRequest({ cache, failed: true })
    })
    return () => {
      controller.abort()
      read.finish()
    }
  }, [appId, itemId, near, cache])

  if (!visible) return null
  const active = request?.cache === cache ? request : null
  if (appMissing || active?.failed) return <PreviewFallback icon={fallbackIcon} />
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
    mapPreview(appId, itemId, controller.signal).then(next => {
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
  const artifact = card.kindKey === 'artifact'
  const [hostRef, near, visible] = usePreviewViewport(artifact)
  const Preview = artifact ? ArtifactPreview : MapPreview
  return (
    <span ref={hostRef} className={`md-app-card__visual md-app-card__visual--${card.app}`} aria-hidden="true">
      <Preview key={`${appId}:${card.itemId}`} {...{ appId, appMissing, itemId: card.itemId, near, visible, fallbackIcon }} />
    </span>
  )
}
