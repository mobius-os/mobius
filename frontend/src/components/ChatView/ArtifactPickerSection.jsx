/* Chat artifacts: a compact icon strip with a named list on expansion. */
import { useId, useLayoutEffect, useRef } from 'react'
import { FileDocument, Grid } from '@openai/apps-sdk-ui/components/Icon'
import AppIcon from '../AppIcon.jsx'
import { appInitials } from '../appIcon.js'
import {
  IconStripToggle, updateIconStripEdges, useIconStripTooltip,
} from '../ui/IconStrip.jsx'
import useIconStripScroll from '../ui/useIconStripScroll.js'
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

function ArtifactIcon({ artifact }) {
  if (artifact.kind === 'app') {
    return <AppIcon item={artifact.app} label={artifact.title} className="icon-strip__icon" />
  }
  return (
    <span className="icon-strip__icon composer-popover__document-tile" aria-hidden="true">
      <FileDocument width={16} height={16} />
      {appInitials(artifact.title)}
    </span>
  )
}

function ArtifactStrip({ artifacts, expanded, onToggle, onOpenArtifact }) {
  const sectionRef = useRef(null)
  const rowRef = useRef(null)
  const headingId = useId()
  const rowId = useId()
  const { showTip, hideTip, tooltip } = useIconStripTooltip(sectionRef, rowRef)
  const { rowProps, rollToStart } = useIconStripScroll(rowRef, { expanded })

  useLayoutEffect(() => {
    if (expanded) return
    const row = rowRef.current
    const measure = () => updateIconStripEdges(row)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(row)
    return () => observer.disconnect()
  }, [artifacts.length, expanded])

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
        <IconStripToggle
          expanded={expanded}
          controls={rowId}
          itemsLabel="artifacts"
          onToggle={() => {
            hideTip()
            if (expanded) onToggle()
            else rollToStart(onToggle)
          }}
        />
      </div>
      <ul
        ref={rowRef}
        id={rowId}
        className={expanded ? 'composer-popover__artifact-list' : 'icon-strip__grid icon-strip__grid--row'}
        onScroll={expanded ? undefined : () => {
          hideTip()
          updateIconStripEdges(rowRef.current)
        }}
        {...rowProps}
      >
        {artifacts.map(artifact => (
          <li key={artifact.key}>
            <button
              type="button"
              className={expanded ? 'composer-popover__row composer-popover__artifact-list-row' : 'icon-strip__tile'}
              aria-label={expanded
                ? (artifact.unseen ? `${artifact.title}, new app update. Open app.` : undefined)
                : artifactLabel(artifact)}
              onMouseEnter={event => { if (!expanded) showTip(event.currentTarget, artifact.title) }}
              onMouseLeave={hideTip}
              onFocus={event => {
                if (!expanded && event.currentTarget.matches(':focus-visible')) {
                  showTip(event.currentTarget, artifact.title)
                }
              }}
              onBlur={hideTip}
              onClick={() => onOpenArtifact(artifact)}
            >
              <span className="composer-popover__artifact-slot">
                <ArtifactIcon artifact={artifact} />
              </span>
              {expanded && <span className="composer-popover__row-main">
                <span className="composer-popover__row-title">{artifact.title}</span>
                <span className="composer-popover__row-sub">{artifactSubtitle(artifact)}</span>
              </span>}
              {artifact.unseen && !expanded && (
                <span className="icon-strip__dot composer-popover__artifact-tile-dot" aria-hidden="true" />
              )}
              {artifact.unseen && expanded && <span className="composer-popover__artifact-update-dot" aria-hidden="true" />}
            </button>
          </li>
        ))}
      </ul>
      {tooltip}
    </section>
  )
}

function ArtifactRow({ artifact, onOpenArtifact }) {
  return (
    <button
      type="button"
      className="composer-popover__row"
      onClick={() => onOpenArtifact(artifact)}
      aria-label={artifact.unseen ? `${artifact.title}, new app update. Open app.` : undefined}
    >
      <ArtifactIcon artifact={artifact} />
      <span className="composer-popover__row-main">
        <span className="composer-popover__row-title">{artifact.title}</span>
        <span className="composer-popover__row-sub">{artifactSubtitle(artifact)}</span>
      </span>
      {artifact.unseen && <span className="composer-popover__artifact-update-dot" aria-hidden="true" />}
    </button>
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
        <ArtifactRow artifact={artifact} onOpenArtifact={onOpenArtifact} />
      )}
    </div>
  )
}
