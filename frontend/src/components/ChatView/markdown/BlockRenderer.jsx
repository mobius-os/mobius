import { lazy, Suspense, useMemo, useState } from 'react'
import { MemoBlock } from './blocks.jsx'
import InlineContent from './InlineContent.jsx'
import { createAppendTokenizer, inlineTokens } from './markdownParser.js'
import { groupMarkdownImages, paragraphImages } from './imageGallery.js'
import ImageGallery from './ImageGallery.jsx'
import AppLinkCard from './AppLinkCard.jsx'
import { appLinkCardFromParagraph } from './appLinkCard.js'
import { markdownRangeTokens } from './steerMarkdownRange.js'
import { terrainFromToken } from './terrainBlock.js'
import { nativeSceneFromToken } from './nativeScene.js'
import { speechFromToken } from './speechCarrier.js'
import '../markdown.css'

// A scene whose code cannot download (offline, or a deploy replaced this
// build) becomes a notice in its reply instead of failing the transcript.
// Chromium keeps a failed module download for the life of the page, so only a
// reload can fetch it again.
function nativeScene(load, name, className = '') {
  const Block = lazy(() => load().catch(() => ({
    default: () => (
      <figure className={`md-orbit ${className}`}>
        <p className="md-orbit__notice" role="status">Couldn’t load the {name}. Reload the page to try again.</p>
      </figure>
    ),
  })))
  return { Block, name, className }
}

const terrainScene = nativeScene(() => import('./TerrainBlock.jsx'), 'terrain')
const scenes = {
  'christmas-tree': nativeScene(() => import('./ChristmasTreeBlock.jsx'), 'Christmas tree', 'md-orbit--tree'),
  ball: nativeScene(() => import('./BallBlock.jsx'), 'ball', 'md-orbit--ball'),
}

// Most replies have nothing to read aloud, so the control loads with the first
// one that does. It keeps its height meanwhile.
const SpokenReply = lazy(() => import('../spokenReply/SpokenReply.jsx').catch(() => ({
  default: () => <p className="md-orbit__notice" role="status">Couldn’t load Listen. Reload the page to try again.</p>,
})))

/**
 * InlineMarkdown — one-line agent text such as a choice label: emphasis, code
 * and math only. `1. Fast` or `# Plan` stay text rather than becoming a list or
 * heading, tag-like text stays literal, and a link or image shows as its text,
 * so the result never holds a control and can sit inside one (a radio).
 */
export function InlineMarkdown({ text }) {
  const tokens = useMemo(() => inlineTokens(text), [text])
  return <InlineContent tokens={tokens} />
}

// Render typed blank lines at their full height. A single blank line between
// image-only paragraphs still joins them into the usual image gallery.
function ownerBlankLineBlocks(tokens) {
  return tokens.map((token, i) => {
    if (token.type !== 'space' || i === 0 || i === tokens.length - 1) return token
    const blankLines = (token.raw.match(/\n/g)?.length ?? 0) - 1
    if (blankLines < 1) return token
    if (blankLines === 1 && paragraphImages(tokens[i - 1]) && paragraphImages(tokens[i + 1])) return token
    return { type: 'ownerBlankLines', blankLines }
  })
}

/**
 * Saved and live content share a tree so liveness changes preserve existing DOM.
 * Cold history can reveal token prefixes with renderFraction; owner text and
 * literal tags use the markdownParser rules, and math=false disables TeX.
 */
export function StandardMarkdown({
  text,
  markdownRange,
  isStreaming = false,
  // The whole reply is still being written, even when this text is not its
  // live tail (a tool call can follow it). Native visuals wait for it.
  replyStreaming = isStreaming,
  renderFraction,
  writtenByOwner = false,
  literalTags = false,
  onInternalNav,
  mediaDimensions,
  allowAppBlocks = false,
  math = true,
}) {
  // Cursor and liveness changes reuse the already-tokenized content, and a
  // streamed answer's growing text re-lexes only its unfinished tail.
  const [tokenizeAppended] = useState(createAppendTokenizer)
  const tokens = useMemo(() => {
    const blocks = markdownRange
      ? markdownRangeTokens(markdownRange)
      : tokenizeAppended(text, { writtenByOwner, literalTags, math })
    return groupMarkdownImages(writtenByOwner ? ownerBlankLineBlocks(blocks) : blocks)
  }, [text, markdownRange, writtenByOwner, literalTags, math, tokenizeAppended])
  const fraction = Number(renderFraction)
  const visibleTokens = Number.isFinite(fraction) && fraction > 0 && fraction < 1
    ? tokens.slice(0, Math.max(1, Math.ceil(tokens.length * fraction)))
    : tokens

  return (
    <div
      className="standard-markdown md-blocks"
      data-is-streaming={isStreaming ? 'true' : undefined}
      aria-live={isStreaming ? 'polite' : undefined}
      aria-atomic={isStreaming ? 'false' : undefined}
    >
      {visibleTokens.map((token, i) => {
        if (token.type === 'ownerBlankLines') {
          return <div key={i} className="md-owner-blank-lines" aria-hidden="true"
            style={{ '--md-blank-lines': token.blankLines }} />
        }
        const nativeScenes = allowAppBlocks && !writtenByOwner && !isStreaming
        const terrain = nativeScenes ? terrainFromToken(token) : null
        const scene = terrain ? terrainScene : nativeScenes && scenes[nativeSceneFromToken(token)]
        if (scene) {
          const { Block, name, className } = scene
          return (
            <Suspense key={i} fallback={<div className={`md-orbit ${className} md-orbit--loading`} role="status" aria-label={`Drawing ${name}`} />}>
              <Block {...terrain} />
            </Suspense>
          )
        }
        const speech = nativeScenes ? speechFromToken(token) : null
        if (speech) {
          return (
            <Suspense key={i} fallback={<div style={{ height: 50 }} />}>
              <SpokenReply document={speech} onInternalNav={onInternalNav} />
            </Suspense>
          )
        }
        const appCard = appLinkCardFromParagraph(token, globalThis.window?.location?.href)
        if (appCard) {
          return <AppLinkCard key={i} card={appCard} onInternalNav={onInternalNav} />
        }
        if (token.type === 'imageGallery') {
          return (
            <ImageGallery
              key={i}
              images={token.images}
              mediaDimensions={mediaDimensions}
            />
          )
        }
        return (
          <MemoBlock
            key={i}
            token={token}
            onInternalNav={onInternalNav}
            mediaDimensions={mediaDimensions}
            allowAppBlocks={allowAppBlocks}
            allowVisuals={token.type === 'code' && allowAppBlocks && !writtenByOwner && !isStreaming && !replyStreaming}
          />
        )
      })}
      {isStreaming && (
        <span className="chat__cursor" aria-hidden="true" />
      )}
    </div>
  )
}
