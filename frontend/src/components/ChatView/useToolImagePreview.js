/* Resolve and decode a viewed image before its disclosure changes layout. */
import { useEffect, useRef, useState } from 'react'
import { apiUrl, chatPath } from '../../api/client.js'
import { mediaTokenParam } from '../../api/mediaToken.js'
import { fetchLazyText } from './lazySidecar.js'
import { inlineImageReference, sameImageReference } from './toolImageResult.js'

const EMPTY_PREVIEW = {
  reference: null,
  fallback: null,
  status: 'idle',
  src: '',
  width: 0,
  height: 0,
  expired: false,
}

/** The address a picture loads from, with a current media token. */
export async function sourceForReference(reference, signal) {
  if (reference.kind === 'inline') return reference.src
  if (reference.kind === 'file') {
    // Rare, so its reader stays out of the first download.
    const { workspacePictureSrc } = await import('../../lib/workspacePicture.js')
    return workspacePictureSrc(reference.src, signal)
  }
  if (reference.kind === 'stored') {
    const { text } = await fetchLazyText(
      `${chatPath(reference.chatId)}/tool-output/${encodeURIComponent(reference.filename)}`,
      { signal },
    )
    return inlineImageReference(text)?.src || ''
  }

  const tokenParam = await mediaTokenParam(reference.chatId)
  if (!tokenParam) return ''
  const encodedFilename = reference.filename
    .split('/')
    .map(encodeURIComponent)
    .join('/')
  const path = reference.kind === 'scratch'
    ? `/api/chats/${encodeURIComponent(reference.chatId)}/scratch-images/${encodedFilename}`
    : `/api/chats/${encodeURIComponent(reference.chatId)}/${reference.collection}/${encodedFilename}`
  const generatedPreview = reference.kind === 'generated'
    ? `&preview=true${reference.expectedSha256 ? `&expected_sha256=${reference.expectedSha256}` : ''}`
    : ''
  return `${apiUrl(path)}${tokenParam}${generatedPreview}`
}

export async function decodeImage(src, assignImage) {
  if (!src) throw new Error('Image source unavailable')
  const image = new window.Image()
  assignImage(image)
  image.decoding = 'async'
  image.src = src

  if (typeof image.decode === 'function') {
    try {
      await image.decode()
    } catch (error) {
      // Chromium can reject decode after a successful load during cache
      // turnover. Natural dimensions are the honest readiness signal.
      if (!image.naturalWidth || !image.naturalHeight) throw error
    }
  } else if (!image.complete) {
    await new Promise((resolve, reject) => {
      image.onload = resolve
      image.onerror = () => reject(new Error('Image decode failed'))
    })
  }

  if (!image.naturalWidth || !image.naturalHeight) {
    throw new Error('Image dimensions unavailable')
  }
  return {
    src,
    width: image.naturalWidth,
    height: image.naturalHeight,
  }
}

/** Keep one reference object per picture. Preview state below is keyed by
 * identity, and transcript re-renders rebuild equal references; treating each
 * rebuild as a new image hid the open disclosure, re-decoded it, and re-pinned
 * the reader's scroll. */
export function useStableImageReference(reference) {
  const stableRef = useRef(reference)
  if (!sameImageReference(stableRef.current, reference)) stableRef.current = reference
  return stableRef.current
}

/** Prepare one picture for display. `fallback` names a second source of the
 * same picture, loaded only when the first cannot be shown. A failed preview
 * is `expired` when the step's stored result, its last source, is gone for
 * good; any other failure is tried again once `retry` changes or it is next
 * enabled. */
export function useToolImagePreview(reference, {
  enabled = false,
  fallback: fallbackSource = null,
  retry = null,
  onSettled,
} = {}) {
  const fallback = useStableImageReference(fallbackSource)
  const [preview, setPreview] = useState(EMPTY_PREVIEW)
  const onSettledRef = useRef(onSettled)
  onSettledRef.current = onSettled
  // Only a failed picture is asked for again; one still loading carries on.
  const [attempt, setAttempt] = useState(0)
  const retryRef = useRef(retry)
  useEffect(() => {
    if (retryRef.current === retry) return
    retryRef.current = retry
    if (preview.status === 'failed') setAttempt(value => value + 1)
  }, [retry, preview.status])

  useEffect(() => {
    if (!reference) {
      setPreview(EMPTY_PREVIEW)
      return undefined
    }
    if (!enabled) {
      if (preview.status === 'failed') setPreview(EMPTY_PREVIEW)
      return undefined
    }
    if (
      preview.reference === reference
      && (preview.status === 'ready' || (
        preview.status === 'failed' && preview.fallback === fallback && preview.attempt === attempt
      ))
    ) return undefined

    const controller = new AbortController()
    const { signal } = controller
    let image = null
    setPreview({
      reference,
      status: 'loading',
      src: '',
      width: 0,
      height: 0,
      fallback,
    })

    const load = source => sourceForReference(source, signal)
      .then(src => decodeImage(src, value => { image = value }))
    load(reference)
      .catch(error => {
        if (signal.aborted || !fallback) throw error
        return load(fallback)
      })
      .then(({ src, width, height }) => {
        if (signal.aborted) return
        onSettledRef.current?.()
        setPreview({
          reference,
          status: 'ready',
          src,
          width,
          height,
          fallback,
        })
      })
      .catch(error => {
        if (signal.aborted) return
        onSettledRef.current?.()
        setPreview({
          reference,
          status: 'failed',
          src: '',
          width: 0,
          height: 0,
          expired: error?.status === 404,
          fallback,
          attempt,
        })
      })

    return () => {
      controller.abort()
      if (image && !image.complete) image.src = ''
    }
  }, [enabled, reference, fallback, attempt])

  return preview.reference === reference
    ? preview
    : { ...EMPTY_PREVIEW, reference }
}
