/* One gallery for a whole chat: tapping any picture an agent posted or looked
 * at opens it, and the viewer steps through all the others in conversation
 * order. A picture that is not one of those (an attachment inside a quoted
 * note, say) opens alone. */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { apiFetch, chatPath, jsonOrThrow } from '../../api/client.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import PanePortal from '../ui/PanePortal.jsx'
import { usePaneViewerTurn } from '../ui/PaneHost.jsx'
import { chatPictures, uniquePictures } from './chatPictures.js'
import { OpenChatPictureContext } from './chatPicturesContext.js'
import { useCloseWhenHidden } from './chatSurfaceHiddenContext.js'
import ImageLightbox from './markdown/ImageLightbox.jsx'
import { refreshedImageSrc, resolveStaticImageSrc } from './markdown/InlineContent.jsx'
import { decodeImage, sourceForReference } from './useToolImagePreview.js'

const PAGE_SIZE = 100
// Pictures kept ready on each side of the one on show, so a swipe is instant.
// Beyond them only the list is held: some pictures are megabytes of text.
const READY_BESIDE = 3

/** The pictures in the messages this chat has not loaded, on either side of
 * the window it has. */
async function unloadedPictures(chatId, { offset, end, newer }, signal) {
  const page = async query => jsonOrThrow(
    await apiFetch(`${chatPath(chatId)}?limit=${PAGE_SIZE}&compact=1&${query}`, { signal }),
    'The chat’s other pictures failed to load',
  )
  let before = []
  for (let cursor = offset; cursor > 0;) {
    const data = await page(`before=${cursor}`)
    before = [...chatPictures(data.messages, chatId), ...before]
    // A cursor that does not move would ask for the same page forever.
    cursor = data.offset < cursor ? data.offset : 0
  }
  const after = []
  for (let cursor = end, more = newer; more;) {
    const data = await page(`after=${cursor}`)
    after.push(...chatPictures(data.messages, chatId))
    cursor += data.messages.length
    more = data.messages.length > 0 && cursor < data.total
  }
  return { before, after }
}

async function addressOf(reference, signal) {
  const src = reference.kind === 'url'
    ? await refreshedImageSrc(reference.src, resolveStaticImageSrc(reference.src))
    : await sourceForReference(reference, signal)
  if (!src) throw new Error('Picture address unavailable')
  return src
}

/** Hands `show` the picture's address as soon as it is known, so the reader
 * can step to it at once, and settles when it has painted. Rejects when neither
 * the file nor the step's own copy can be shown. `renderedSrc` is the address
 * the tapped picture already shows from, for when no current one can be had. */
async function loadPicture({ reference, fallback, renderedSrc }, show, signal) {
  let image = null
  signal.addEventListener('abort', () => { if (image && !image.complete) image.src = '' }, { once: true })
  const load = async address => {
    const src = await address
    signal.throwIfAborted()
    show(src)
    await decodeImage(src, value => { image = value })
  }
  const address = addressOf(reference, signal)
  return load(renderedSrc ? address.catch(() => renderedSrc) : address).catch(error => {
    if (signal.aborted || !fallback) throw error
    return load(addressOf(fallback, signal))
  })
}

/** `opened` is one opening: the tapped picture, the messages the chat had
 * loaded, and whether it is still the pane's latest. Mount one per opening. */
function ChatPictureViewer({ chatId, opened, readUnloaded, onClose }) {
  const { transcript } = opened
  const [unloaded, setUnloaded] = useState(null)
  const [current, setCurrent] = useState(opened.picture)
  // By picture key: its address once known, or null when it cannot be shown.
  const [sources, setSources] = useState(() => (
    new Map(opened.picture.src ? [[opened.picture.key, opened.picture.src]] : [])
  ))
  const requestsRef = useRef(new Map())
  const shownRef = useRef(!!opened.picture.src)
  const currentKeyRef = useRef(current.key)
  currentKeyRef.current = current.key
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose
  // Here as well as in the viewer, which is not there while the picture loads.
  useCloseWhenHidden(onClose)

  // Reading the messages parses their Markdown, so it happens once per opening
  // and not each time a picture loads or the reader steps.
  const loaded = useMemo(() => chatPictures(transcript.messages, chatId), [chatId, transcript])
  const listed = loaded.some(picture => picture.key === opened.picture.key)
  const pictures = useMemo(() => (
    listed ? uniquePictures([...(unloaded?.before || []), ...loaded, ...(unloaded?.after || [])]) : [opened.picture]
  ), [listed, loaded, opened, unloaded])
  const items = useMemo(() => pictures
    .map(picture => ({ ...picture, src: sources.get(picture.key) }))
    .filter(picture => picture.src !== null), [pictures, sources])
  const index = items.findIndex(item => item.key === current.key)

  useEffect(() => {
    if (!listed) return undefined
    const request = new AbortController()
    readUnloaded(transcript, request.signal).then(
      found => { if (!request.signal.aborted) setUnloaded(found) },
      // The loaded messages' pictures stay browsable; opening again retries.
      () => {},
    )
    return () => request.abort()
  }, [listed, readUnloaded, transcript])

  useEffect(() => {
    const requests = requestsRef.current
    return () => {
      for (const request of requests.values()) request.abort()
      requests.clear()
    }
  }, [])

  useEffect(() => {
    const near = items.slice(Math.max(0, index - READY_BESIDE), index + READY_BESIDE + 1)
    const nearKeys = new Set(near.map(item => item.key))
    const requests = requestsRef.current
    for (const [key, request] of requests) {
      if (nearKeys.has(key)) continue
      request.abort()
      requests.delete(key)
    }
    if ([...sources].some(([key, src]) => src && !nearKeys.has(key))) {
      setSources(known => new Map([...known].filter(([key, src]) => !src || nearKeys.has(key))))
    }
    const settle = (key, src) => setSources(known => new Map(known).set(key, src))
    for (const picture of near) {
      const { key } = picture
      if (picture.src || requests.has(key)) continue
      const request = new AbortController()
      requests.set(key, request)
      const tapped = key === opened.picture.key
      loadPicture(tapped ? { ...picture, renderedSrc: opened.picture.renderedSrc } : picture, src => {
        if (tapped && !shownRef.current) {
          // Another viewer opened in this pane while this one waited.
          if (!opened.isCurrent()) { onCloseRef.current(); return }
          shownRef.current = true
        }
        settle(key, src)
      }, request.signal).catch(() => {
        if (request.signal.aborted) return
        // The picture on show is never taken away from under the reader.
        if (key !== currentKeyRef.current) settle(key, null)
        else if (!shownRef.current) onCloseRef.current()
      }).finally(() => {
        if (requests.get(key) === request) requests.delete(key)
      })
    }
  }, [index, items, opened, sources])

  const src = items[index]?.src
  return src ? (
    <PanePortal>
      <ImageLightbox
        src={src}
        alt={current.alt}
        items={items}
        index={index}
        onNavigate={next => setCurrent(items[next])}
        onClose={onClose}
      />
    </PanePortal>
  ) : null
}

/** `readTranscript` returns what the chat has loaded when a picture is opened:
 * `{ messages, offset, end, newer }`, the window's bounds in the whole chat and
 * whether messages exist past its end. Mount one per chat. */
export default function ChatPictures({ chatId, readTranscript, children }) {
  const [opened, setOpened] = useState(null)
  const openingRef = useRef(0)
  const readTranscriptRef = useRef(readTranscript)
  readTranscriptRef.current = readTranscript
  // Older messages do not change, so the next opening reuses their pictures.
  const olderRef = useRef(null)
  const readUnloaded = useCallback(async (transcript, signal) => {
    const known = olderRef.current
    if (!transcript.newer && known && transcript.offset <= known.offset) return known.found
    const found = await unloadedPictures(chatId, transcript, signal)
    if (!transcript.newer) olderRef.current = { offset: transcript.offset, found }
    return found
  }, [chatId])
  const claimViewer = usePaneViewerTurn()
  const { open: openHistory, close } = useHistoryDismiss(() => setOpened(null))
  const openPicture = useCallback(picture => {
    const isCurrent = claimViewer()
    openHistory()
    openingRef.current += 1
    setOpened({ id: openingRef.current, picture, transcript: readTranscriptRef.current(), isCurrent })
  }, [claimViewer, openHistory])

  return (
    <OpenChatPictureContext.Provider value={openPicture}>
      {children}
      {opened && (
        <ChatPictureViewer
          key={opened.id}
          chatId={chatId}
          opened={opened}
          readUnloaded={readUnloaded}
          onClose={close}
        />
      )}
    </OpenChatPictureContext.Provider>
  )
}
