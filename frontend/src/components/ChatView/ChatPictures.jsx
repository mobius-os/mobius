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
 * the file nor the step's own copy can be shown. */
async function loadPicture({ reference, fallback }, show, signal) {
  const load = async from => {
    const src = await addressOf(from, signal)
    show(src)
    await decodeImage(src, () => {})
  }
  return load(reference).catch(error => {
    if (signal.aborted || !fallback) throw error
    return load(fallback)
  })
}

function ChatPictureViewer({ chatId, opened, readTranscript, readUnloaded, onClose }) {
  const [loaded] = useState(readTranscript)
  const [unloaded, setUnloaded] = useState(null)
  const [current, setCurrent] = useState(opened)
  // By picture key: its address once ready, or null when it cannot be shown.
  const [sources, setSources] = useState(() => new Map(opened.src ? [[opened.key, opened.src]] : []))
  const pendingRef = useRef(new Set())
  const lifeRef = useRef(null)
  const currentKeyRef = useRef(current.key)
  currentKeyRef.current = current.key
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose

  const items = useMemo(() => {
    const pictures = uniquePictures([
      ...(unloaded?.before || []), ...chatPictures(loaded.messages, chatId), ...(unloaded?.after || []),
    ]).filter(picture => sources.get(picture.key) !== null)
    const known = pictures.some(picture => picture.key === current.key) ? pictures : [current]
    return known.map(picture => ({ ...picture, src: sources.get(picture.key) }))
  }, [chatId, current, loaded, sources, unloaded])
  const index = items.findIndex(item => item.key === current.key)

  useEffect(() => {
    const life = new AbortController()
    lifeRef.current = life
    const pending = pendingRef.current
    readUnloaded(loaded, life.signal).then(
      found => { if (!life.signal.aborted) setUnloaded(found) },
      // The loaded messages' pictures stay browsable; opening again retries.
      () => {},
    )
    return () => {
      life.abort()
      pending.clear()
    }
  }, [loaded, readUnloaded])

  useEffect(() => {
    const near = items.slice(Math.max(0, index - READY_BESIDE), index + READY_BESIDE + 1)
    const nearKeys = new Set(near.map(item => item.key))
    if ([...sources].some(([key, src]) => src && !nearKeys.has(key))) {
      setSources(known => new Map([...known].filter(([key, src]) => !src || nearKeys.has(key))))
    }
    const { signal } = lifeRef.current
    const pending = pendingRef.current
    const settle = (key, src) => setSources(known => new Map(known).set(key, src))
    for (const picture of near) {
      const { key } = picture
      if (picture.src || pending.has(key)) continue
      pending.add(key)
      let shown = false
      loadPicture(picture, src => {
        if (signal.aborted) return
        // Another viewer opened in this pane while this one waited.
        if (!opened.isCurrent()) { onCloseRef.current(); return }
        shown = true
        settle(key, src)
      }, signal).catch(() => {
        if (signal.aborted) return
        // The picture on show is never taken away from under the reader.
        if (key !== currentKeyRef.current) settle(key, null)
        else if (!shown) onCloseRef.current()
      }).finally(() => pending.delete(key))
    }
  }, [index, items, opened, sources])

  const src = items[index].src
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
 * whether messages exist past its end. */
export default function ChatPictures({ chatId, readTranscript, children }) {
  const [opened, setOpened] = useState(null)
  const readTranscriptRef = useRef(readTranscript)
  readTranscriptRef.current = readTranscript
  // Older messages do not change, so the next opening reuses their pictures.
  const olderRef = useRef(null)
  const readUnloaded = useCallback(async (loaded, signal) => {
    const known = olderRef.current
    if (!loaded.newer && known?.chatId === chatId && loaded.offset <= known.offset) return known.found
    const found = await unloadedPictures(chatId, loaded, signal)
    if (!loaded.newer) olderRef.current = { chatId, offset: loaded.offset, found }
    return found
  }, [chatId])
  const claimViewer = usePaneViewerTurn()
  const { open: openHistory, close } = useHistoryDismiss(() => setOpened(null))
  const openPicture = useCallback(picture => {
    const isCurrent = claimViewer()
    openHistory()
    setOpened({ ...picture, isCurrent })
  }, [claimViewer, openHistory])

  return (
    <OpenChatPictureContext.Provider value={openPicture}>
      {children}
      {opened && (
        <ChatPictureViewer
          chatId={chatId}
          opened={opened}
          readTranscript={() => readTranscriptRef.current()}
          readUnloaded={readUnloaded}
          onClose={close}
        />
      )}
    </OpenChatPictureContext.Provider>
  )
}
