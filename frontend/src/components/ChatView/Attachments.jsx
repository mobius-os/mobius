import { useCallback, useContext, useEffect, useState, useSyncExternalStore } from 'react'
import { FileDocument } from '@openai/apps-sdk-ui/components/Icon'
import { apiUrl, chatPath } from '../../api/client.js'
import { followFreshMediaLink, mediaTokenParam } from '../../api/mediaToken.js'
import ImagePreviewButton from './ImagePreviewButton.jsx'
import DocumentAttachment from './DocumentAttachment.jsx'
import { markAttachmentThumbFit } from './attachmentThumbFit.js'
import { ExpandableImage } from './markdown/InlineContent.jsx'
import { isPlainLeftClick } from './internalLink.js'
import { SentAttachmentPreviews } from './sentAttachmentPreviews.js'

const noPreviewSubscription = () => () => {}

export function generatedFileCanPreview(file) {
  return file?.kind === 'generated'
    && file.previewable === true
}

export function attachmentIsGalleryImage(file) {
  return file?.mime_type?.startsWith('image/')
    && (file.kind !== 'generated' || file.previewable === true)
}

export function generatedFileIsMarkdown(file) {
  return file?.kind === 'generated' && file.mime_type === 'text/markdown'
}

export function generatedFileIsPdf(file) {
  return generatedFileCanPreview(file) && file.mime_type === 'application/pdf'
}

export function generatedImageHref(chatId, name) {
  return `/api/chats/${encodeURIComponent(chatId)}/generated-files/${encodeURIComponent(name)}`
}

/** A native picture's size recorded at capture, keyed like the server's
 * media-dimension map, so its frame is final before any byte loads. */
function generatedImageDimensions(file, chatId) {
  const { width, height } = file
  if (![width, height].every(side => Number.isInteger(side) && side > 0)) return null
  return { [generatedImageHref(chatId, file.name)]: { width, height } }
}

export function documentAttachmentIdentity(file, chatId) {
  return `${chatId}:${file.name}:${file.sha256 || ''}`
}

// `pending` (a queued message) names a file before its link is ready.
export default function Attachments({ attachments, chatId, messageCid, mediaDimensions, pending = false }) {
  // The composer's previews of the images this message sent (ChatView.jsx).
  const previews = useContext(SentAttachmentPreviews)
  const readPreviews = useCallback(() => previews?.get(messageCid), [previews, messageCid])
  const localFiles = useSyncExternalStore(
    messageCid && previews ? previews.subscribe : noPreviewSubscription, readPreviews, readPreviews,
  )
  const hasAttachments = Array.isArray(attachments) && attachments.length > 0

  // Fetch a short-lived media token for this chat. Owner JWTs must not appear
  // in ?token= query params (they leak into access logs/history/Referer).
  const [tokenParam, setTokenParam] = useState(null)
  const [expandedNames, setExpandedNames] = useState(() => new Set())
  useEffect(() => {
    if (!hasAttachments) return undefined
    setTokenParam(null)
    let cancelled = false
    mediaTokenParam(chatId).then(p => {
      if (!cancelled) setTokenParam(p || null)
    })
    return () => { cancelled = true }
  }, [chatId, hasAttachments])

  // The cache hands out a new token once the old one nears expiry, so a
  // thumbnail that first loads late re-asks instead of reusing a dead one.
  function refreshTokenParam() {
    return mediaTokenParam(chatId).then(p => {
      if (p) setTokenParam(p)
    })
  }

  if (!hasAttachments) return null
  const images = attachments.filter(attachmentIsGalleryImage)
  const files = attachments.filter(a => !attachmentIsGalleryImage(a))
  const hasDocuments = files.some(f => generatedFileIsMarkdown(f) || generatedFileIsPdf(f))

  return (
    <div className={`chat__attachments${hasDocuments ? ' chat__attachments--documents' : ''}`}>
      {images.length > 0 && (
        <div className="chat__attach-images">
          {images.map((img, i) => img.kind === 'generated' ? (
            <span key={img.name} className="chat__generated-image">
              <ExpandableImage
                href={generatedImageHref(chatId, img.name)}
                alt={img.alt || 'Generated image'}
                mediaDimensions={generatedImageDimensions(img, chatId) || mediaDimensions}
              />
            </span>
          ) : (
            <AttachImage
              key={i}
              src={tokenParam
                ? `${apiUrl(`/api${chatPath(chatId)}`)}/${
                  img.kind === 'generated' ? 'generated-files' : 'uploads'
                }/${encodeURIComponent(img.name)}${tokenParam}${
                  img.kind === 'generated' ? '&preview=true' : ''
                }`
                : ''}
              localSrc={localFiles?.find(file => file.name === img.name && file.size === img.size)?.objectUrl}
              alt={img.name}
              onError={refreshTokenParam}
            />
          ))}
        </div>
      )}
      {files.length > 0 && <div className="chat__attach-files">{files.map((f, i) => {
        const isGenerated = f.kind === 'generated'
        const isMarkdown = generatedFileIsMarkdown(f)
        const hasChatPreview = isMarkdown || generatedFileIsPdf(f)
        const identity = documentAttachmentIdentity(f, chatId)
        const previewOpen = expandedNames.has(identity)
        const canPreview = generatedFileCanPreview(f)
        const hrefFor = param => `${apiUrl(`/api/chats/${encodeURIComponent(chatId)}`)}/${
          isGenerated ? 'generated-files' : 'uploads'
        }/${encodeURIComponent(f.name)}${param}${canPreview && !hasChatPreview ? '&preview=true' : ''}`
        const content = (
          <>
            <FileDocument width={12} height={12} aria-hidden="true" />
            <span className="chat__attach-file-name">{f.name}</span>
            <span className="chat__attach-file-size">{Math.round(f.size / 1024)}KB</span>
          </>
        )
        if (hasChatPreview) return <DocumentAttachment
          key={identity}
          file={f}
          chatId={chatId}
          expanded={previewOpen}
          onToggle={() => setExpandedNames(current => {
            const next = new Set(current)
            if (next.has(identity)) next.delete(identity)
            else next.add(identity)
            return next
          })}
        />
        if (!tokenParam) return isGenerated || pending ? (
          <span key={i} className="chat__attach-file" aria-disabled="true">
            {content}
          </span>
        ) : null
        return (
          <FileLink
            key={i}
            chatId={chatId}
            hrefFor={hrefFor}
            tokenParam={tokenParam}
            download={isGenerated && !canPreview ? f.name : undefined}
          >
            {content}
          </FileLink>
        )
      })}</div>}
    </div>
  )
}

const FILE_LINK_NOTICES = {
  failed: 'Couldn’t open the file. Try again.',
  refreshed: 'The link was refreshed. Open it again to see the file.',
}

/** A file link whose token is renewed when it is followed, however long after
 * the message rendered; see `followFreshMediaLink`. */
function FileLink({ chatId, hrefFor, tokenParam, download, children }) {
  const [notice, setNotice] = useState(null)
  async function onClick(event) {
    if (!isPlainLeftClick(event)) return
    setNotice(null)
    const outcome = await followFreshMediaLink(event, chatId, hrefFor, { download })
    if (FILE_LINK_NOTICES[outcome]) setNotice(outcome)
  }
  return (
    <>
      <a
        className="chat__attach-file"
        href={hrefFor(tokenParam)}
        download={download}
        target="_blank"
        rel="noopener noreferrer"
        // Start fetching a token as the press begins: a slow click finds it
        // ready and the browser follows the link itself; a quick one shares
        // the request already under way.
        onPointerDown={() => { mediaTokenParam(chatId) }}
        onClick={onClick}
      >
        {children}
      </a>
      {notice && (
        <span className="chat__attach-file-status" role={notice === 'failed' ? 'alert' : 'status'}>
          {FILE_LINK_NOTICES[notice]}
        </span>
      )}
    </>
  )
}

function AttachImage({ src, localSrc, alt, onError }) {
  // A local preview that fails to draw falls back to the uploaded file.
  const [failedLocalSrc, setFailedLocalSrc] = useState(null)
  const showLocal = localSrc && localSrc !== failedLocalSrc
  const previewSrc = showLocal ? localSrc : src
  return (
    // Authorization controls when the image bytes can render, not when the
    // message gets its layout. Keeping this frame mounted transfers the fixed
    // attachment-card geometry from composer to transcript in one send paint.
    <span className="chat__attach-thumb-frame" aria-hidden={!previewSrc || undefined}>
      {previewSrc && (
        <ImagePreviewButton
          src={previewSrc}
          alt={alt || 'attached image'}
          buttonClassName="chat__attach-thumb-button"
          imageClassName="chat__attach-thumb"
          imageLoading={showLocal ? 'eager' : 'lazy'}
          onLoad={markAttachmentThumbFit}
          onError={showLocal ? () => setFailedLocalSrc(localSrc) : onError}
        />
      )}
    </span>
  )
}
