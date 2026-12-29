/* Resolve image-view tool results without handing their base64 payload to the generic text renderer. */

const CHAT_IMAGE_PATH = /^\/data\/chats\/([A-Za-z0-9_-]+)\/(uploads|media)\/([^/]+)$/
const GENERATED_IMAGE_PATH = /^\/data\/chats\/([A-Za-z0-9_-]+)\/deliverables\/inbox\/([^/]+)$/
export const VIEWED_SNAPSHOT_NAME = /^viewed-[a-f0-9]{64}\.(?:png|jpg|gif|webp)$/
const SCRATCH_IMAGE_PATH = /^\/data\/agent-scratch\/([^/]+)\/(.+)$/
const INLINE_IMAGE_TYPES = new Set([
  'image/png',
  'image/jpeg',
  'image/gif',
  'image/webp',
  'image/bmp',
  'image/avif',
])
const MAX_INLINE_RESULT_CHARS = 32 * 1024 * 1024

/** The path comes from a tool call and becomes part of a request address, where
 * the browser resolves `.` and `..` even when they are encoded separately. Only
 * a path that names a file below its folder may become one. */
function staysInFolder(path) {
  return path.split('/').every(segment => segment && segment !== '.' && segment !== '..')
}

/** Claude's Read activity carries a bare path; Codex dynamic tools carry their
 * arguments as a JSON string. Collapse both into the same path contract. */
export function imagePathFromInput(input) {
  if (input && typeof input === 'object') {
    return input.path || input.file_path || ''
  }
  if (typeof input !== 'string') return ''
  const trimmed = input.trim()
  if (!trimmed.startsWith('{')) return trimmed
  try {
    const parsed = JSON.parse(trimmed)
    return parsed?.path || parsed?.file_path || ''
  } catch {
    return trimmed
  }
}

/** Prefer the original chat file: it is smaller than the tool's base64 result
 * and keeps the browser URL behind the existing short-lived media token. */
export function chatImageReference(input) {
  const match = imagePathFromInput(input).match(CHAT_IMAGE_PATH)
  if (!match || !staysInFolder(match[3])) return null
  return {
    kind: 'chat',
    chatId: match[1],
    collection: match[2],
    filename: match[3],
  }
}

/** A view bound to a chat-owned snapshot previews exactly the bytes the
 * provider received, however the viewed path changes afterwards. Unbound views
 * of shared paths such as /tmp have no served preview. */
export function viewedSnapshotReference(chatId, name) {
  if (!chatId || typeof name !== 'string' || !VIEWED_SNAPSHOT_NAME.test(name)) return null
  return { kind: 'chat', chatId, collection: 'media', filename: name }
}

/** A viewed deliverable previews through its final same-turn attachment.
 * Only fingerprinted views can claim a content-matched preview. */
export function generatedInboxImageName(input, chatId) {
  if (!chatId) return null
  const match = imagePathFromInput(input).match(GENERATED_IMAGE_PATH)
  return match?.[1] === chatId ? match[2] : null
}

export function generatedImageReference(input, chatId, {
  files = [], viewedDigest, completed = false,
} = {}) {
  if (!completed) return null
  const name = generatedInboxImageName(input, chatId)
  if (!name) return null
  if (typeof viewedDigest !== 'string' || !/^[a-f0-9]{64}$/.test(viewedDigest)) return null
  const file = files.find(candidate => (
    candidate?.previewable === true
    && INLINE_IMAGE_TYPES.has(candidate.mime_type)
    && (candidate.sha256 === viewedDigest
      || (candidate.sha256 == null && candidate.name === name))
  ))
  if (!file) return null
  return {
    kind: 'generated', chatId, collection: 'generated-files', filename: file.name,
    expectedSha256: viewedDigest,
  }
}

/** A scratch path names whatever the agent last wrote there: it may not exist
 * yet while the step runs, and a later step often reuses the name. Only a
 * finished step with no recorded picture of its own previews it (see
 * storedImageReference). */
export function scratchImageReference(input, chatId) {
  if (!chatId) return null
  const match = imagePathFromInput(input).match(SCRATCH_IMAGE_PATH)
  if (!match || match[1] !== chatId || !staysInFolder(match[2])) return null
  return { kind: 'scratch', chatId, filename: match[2] }
}

const SAVED_IMAGE_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]*$/

/** A screenshot step's input is a route or app id, never a path. The server
 * records the picture it saved in this chat's media as the step's
 * `saved_image` (backend/app/screenshot_steps.py), so the step renders from
 * chat media instead of downloading its much larger stored result. */
export function savedStepImageReference(savedImage, chatId) {
  if (!chatId || typeof savedImage !== 'string' || !SAVED_IMAGE_NAME.test(savedImage)) {
    return null
  }
  return { kind: 'chat', chatId, collection: 'media', filename: savedImage }
}

/** References that can render through an existing protected route without
 * loading the image tool's much larger base64 sidecar. `step` carries what
 * the transcript records about this step's picture: a screenshot's
 * `savedImage`, a viewed image's recorded snapshot `viewedMedia`, and a
 * viewed deliverable's `files`, `viewedDigest`, and `completed` (see
 * generatedImageReference). */
export function servedImageReference(input, chatId, step = {}) {
  return savedStepImageReference(step.savedImage, chatId)
    || viewedSnapshotReference(chatId, step.viewedMedia)
    || chatImageReference(input)
    || generatedImageReference(input, chatId, step)
}

/** The picture a finished step holds by itself, for a viewed file this chat
 * cannot serve or that has since been deleted. Claude's Read keeps the exact
 * picture the agent saw in its stored result; it expires with the chat's other
 * full tool outputs. Codex keeps none, so until its snapshot is bound a
 * scratch view shows the file itself. */
export function storedImageReference(step, chatId) {
  if (step?.status !== 'done') return null
  if (!step.output && !step.output_truncated) return scratchImageReference(step.input, chatId)
  if (!step.output_truncated) return inlineImageReference(step.output)
  if (!chatId || !step.tool_use_id) return null
  // A saved chat loads without the inline excerpt; one that is present must
  // open as an image result.
  if (step.output && !/^\{"type": ?"image"/.test(step.output)) return null
  return { kind: 'stored', chatId, filename: step.tool_use_id }
}

/** The picture inside an image tool's complete result. Callers load that
 * result only for a step whose picture has no smaller served file. */
export function inlineImageReference(output) {
  if (
    typeof output !== 'string'
    || output.length === 0
    || output.length > MAX_INLINE_RESULT_CHARS
  ) return null

  try {
    const value = JSON.parse(output)
    const source = value?.type === 'image' ? value.source : null
    if (
      source?.type !== 'base64'
      || typeof source.data !== 'string'
      || !INLINE_IMAGE_TYPES.has(source.media_type)
    ) return null
    return {
      kind: 'inline',
      src: `data:${source.media_type};base64,${source.data}`,
    }
  } catch {
    return null
  }
}

const IMAGE_REFERENCE_FIELDS = ['kind', 'chatId', 'collection', 'filename', 'expectedSha256', 'src']

/** Two references name the same picture when every identifying field matches. */
export function sameImageReference(a, b) {
  if (a === b) return true
  if (!a || !b) return false
  return IMAGE_REFERENCE_FIELDS.every(field => a[field] === b[field])
}

/** One name for a picture wherever it appears. A step's own copy is named by
 * the step: the same picture is inline while the turn runs and stored once it
 * is saved. */
export function pictureKey(reference, stepId) {
  if (reference.kind === 'url' || reference.kind === 'file') return reference.src
  if (reference.kind === 'inline' || reference.kind === 'stored') {
    return `step:${stepId || reference.filename || reference.src}`
  }
  return `${reference.chatId}/${reference.collection || reference.kind}/${reference.filename}`
}
