/* Load rich app previews only when their cards are near the viewport. */
import { apiFetch } from '../../../api/client.js'

function longitudeToTile(value, zoom) {
  return ((Number(value) + 180) / 360) * (2 ** zoom)
}

function latitudeToTile(value, zoom) {
  const latitude = Math.max(-85.0511, Math.min(85.0511, Number(value)))
  const radians = latitude * Math.PI / 180
  return (1 - Math.asinh(Math.tan(radians)) / Math.PI) / 2 * (2 ** zoom)
}

async function responseJson(path, signal) {
  const response = await apiFetch(path, { signal, timeoutMs: 8000 })
  if (!response.ok) throw new Error(`Preview read failed: ${response.status}`)
  return response.json()
}

export async function loadMapPreview(appId, itemId, signal) {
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

export async function loadArtifactPreview(path, itemId, cached, signal) {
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
