/* Chat artifacts: one direct-open row, or the Apps-style strip for several. */
import { useId, useLayoutEffect, useRef, useState } from 'react'
import { FileDocument, Grid } from '@openai/apps-sdk-ui/components/Icon'
import AppIcon from '../AppIcon.jsx'
import { appInitials } from '../appIcon.js'
import {
  IconStripToggle, iconStripColumns, useIconStripTooltip,
} from '../ui/IconStrip.jsx'
import { formatRelativeTime } from '../../lib/relativeTime.js'

function artifactSubtitle(item) {
  const relativeTime = formatRelativeTime(item.touchedAt)
  if (item.kind === 'app') {
    if (item.unseen) {
      return relativeTime ? `App · Updated ${relativeTime} · New` : 'App · New update'
    }
    return relativeTime ? `App · Updated ${relativeTime}` : 'App · Open app'
  }
  return relativeTime
    ? `Edited here ${relativeTime} · v${item.version}`
    : `Edited in this chat · v${item.version}`
}

function artifactLabel(item) {
  return `${item.title}, ${item.kind === 'app'
    ? (item.unseen ? 'new app update' : 'app')
    : `document, version ${item.version}`}`
}

const ICON_STRIP_FADE = 40

function updateArtifactStripEdges(row) {
  const start = Math.max(0, Math.min(ICON_STRIP_FADE, row.scrollLeft))
  const end = Math.max(0, Math.min(ICON_STRIP_FADE, row.scrollWidth - row.clientWidth - row.scrollLeft))
  row.style.setProperty('--fade-start', `${start}px`)
  row.style.setProperty('--fade-end', `${end}px`)
}

function ArtifactStrip({ artifacts, expanded, onToggle, onOpenArtifact }) {
  const sectionRef = useRef(null)
  const rowRef = useRef(null)
  const headingId = useId()
  const rowId = useId()
  const [columns, setColumns] = useState(artifacts.length)
  const canExpand = artifacts.length > columns
  const isExpanded = canExpand && expanded
  const { showTip, hideTip, tooltip } = useIconStripTooltip(sectionRef, rowRef)

  useLayoutEffect(() => {
    const row = rowRef.current
    const measure = () => {
      setColumns(iconStripColumns(row.clientWidth))
      updateArtifactStripEdges(row)
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(row)
    return () => observer.disconnect()
  }, [artifacts.length, isExpanded])

  return (
    <section
      ref={sectionRef}
      className="composer-popover__artifact-strip"
      aria-labelledby={headingId}
    >
      <div className="icon-strip__header">
        <h2 className="icon-strip__title composer-popover__artifact-title" id={headingId}>
          <Grid className="icon-strip__title-icon" width={16} height={16} aria-hidden="true" />
          Artifacts <span className="icon-strip__count">{artifacts.length}</span>
        </h2>
        {canExpand && (
          <IconStripToggle
            expanded={isExpanded}
            controls={rowId}
            onToggle={() => {
              hideTip()
              onToggle()
            }}
          />
        )}
      </div>
      <ul
        ref={rowRef}
        id={rowId}
        className={`icon-strip__grid icon-strip__grid--${isExpanded ? 'expanded' : 'row'}`}
        onScroll={isExpanded ? undefined : () => {
          hideTip()
          updateArtifactStripEdges(rowRef.current)
        }}
      >
        {artifacts.map(artifact => (
          <li key={artifact.key}>
            <button
              type="button"
              className="icon-strip__tile"
              aria-label={artifactLabel(artifact)}
              onMouseEnter={event => showTip(event.currentTarget, artifact.title)}
              onMouseLeave={hideTip}
              onFocus={event => {
                if (event.currentTarget.matches(':focus-visible')) {
                  showTip(event.currentTarget, artifact.title)
                }
              }}
              onBlur={hideTip}
              onClick={() => onOpenArtifact(artifact)}
            >
              {artifact.kind === 'app' ? (
                <AppIcon item={artifact.app} label={artifact.title} className="icon-strip__icon" />
              ) : (
                <span className="icon-strip__icon composer-popover__document-tile" aria-hidden="true">
                  <FileDocument width={16} height={16} />
                  {appInitials(artifact.title)}
                </span>
              )}
              {artifact.unseen && (
                <span className="composer-popover__artifact-tile-dot" aria-hidden="true" />
              )}
            </button>
          </li>
        ))}
      </ul>
      {tooltip}
    </section>
  )
}

export default function ArtifactPickerSection({ artifacts, expanded, onToggle, onOpenArtifact }) {
  if (!artifacts.length) return null
  const [artifact] = artifacts
  return (
    <div className="composer-popover__section composer-popover__section--artifacts">
      {artifacts.length > 1 ? (
        <ArtifactStrip
          artifacts={artifacts}
          expanded={expanded}
          onToggle={onToggle}
          onOpenArtifact={onOpenArtifact}
        />
      ) : (
        <>
          <div className="composer-popover__artifact-heading">
            <span className="composer-popover__eyebrow">Latest artifacts</span>
            <span
              className="composer-popover__eyebrow composer-popover__artifact-count"
              aria-label="1 total artifact"
            >
              1
            </span>
          </div>
          <div className="composer-popover__artifact-featured">
            <button
              type="button"
              className="composer-popover__row composer-popover__artifact-latest"
              onClick={() => onOpenArtifact(artifact)}
              aria-label={artifact.kind === 'app' && artifact.unseen
                ? `${artifact.title}, new app update. Open app.`
                : undefined}
            >
              {artifact.kind === 'app' ? (
                <AppIcon item={artifact.app} label={artifact.title} className="composer-popover__app-icon" />
              ) : (
                <span className="composer-popover__row-icon" aria-hidden="true">
                  <FileDocument width={18} height={18} />
                </span>
              )}
              <span className="composer-popover__row-main">
                <span className="composer-popover__row-title">{artifact.title}</span>
                <span className="composer-popover__row-sub">{artifactSubtitle(artifact)}</span>
              </span>
              {artifact.kind === 'app' && artifact.unseen && (
                <span className="composer-popover__artifact-update-dot" aria-hidden="true" />
              )}
            </button>
            <span className="composer-popover__artifact-disclosure-slot" aria-hidden="true" />
          </div>
        </>
      )}
    </div>
  )
}
