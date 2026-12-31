/* App block parts. A static block is a conversation-authored snapshot with
   links into the app; nothing app-owned runs until the reader explicitly
   opens the embedded view. */
import { lazy, Suspense, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import { ArrowDown, ArrowUpRight, Check, ChevronDown, ChevronRight } from '@openai/apps-sdk-ui/components/Icon'
import { appFrameVersion } from '../../../lib/appVersion.js'
import { sharedBrowserShellHref } from '../../../lib/sharedBrowserWorkspace.js'
import { ChatSurfaceHiddenContext } from '../chatSurfaceHiddenContext.js'
import { openInternalLink } from '../internalLink.js'
import { openExistingChat } from '../../../lib/appChatNavigation.js'
import { appBlockHref, transcriptHostRequest } from './appBlock.js'
import Spinner from '../../ui/Spinner.jsx'
import './AppBlock.css'

export const AppCanvas = lazy(() => import('../../AppCanvas/AppCanvas.jsx'))

export function installedApp(apps, slug) {
  return (apps || []).find(app => app.slug === slug && !app.deleted_at) || null
}

/** Navigation the embedded view may request, through the shell's navigator.
 *  `composer` carries an unsent draft already staged for the opened chat. */
export function useTranscriptNavigation(onInternalNav) {
  return useCallback((target, composer) => {
    const url = new URL(sharedBrowserShellHref(target), window.location.href)
    if (onInternalNav) onInternalNav(url, composer)
    else window.location.assign(url.href)
  }, [onInternalNav])
}

/** What an app shown in a transcript may ask of the shell. */
export function useTranscriptHostRequest(onInternalNav) {
  const navigate = useTranscriptNavigation(onInternalNav)
  return useCallback((_, request) => {
    // Only the strict request may leave a draft from a transcript; it reports
    // its outcome to the app instead of falling back.
    if (request?.type === 'moebius:open-chat' && request.requireExisting) {
      const target = `/shell/?${new URLSearchParams({ chat: request.chatId })}`
      return openExistingChat(request, draft => navigate(target, draft === undefined ? undefined : { draft }))
    }
    return transcriptHostRequest(request, { navigate })
  }, [navigate])
}

export function AppLink({ href, onInternalNav, className, children }) {
  const target = sharedBrowserShellHref(href)
  return <a className={className} href={target}
    onClick={event => openInternalLink(event, target, onInternalNav)}>{children}</a>
}

export function Badges({ badges }) {
  if (!badges.length) return null
  return <span className="md-app-block__badges">{badges.map((badge, i) =>
    <span key={i} className={`md-app-block__badge is-${badge.tone}`}>{badge.label}</span>)}</span>
}

/** A change size: "+a −r" in the theme's addition and deletion colours. The
 *  signs stay, so colour is never the only cue, and assistive technology
 *  hears "64 lines added, 12 removed". */
export function LineCounts({ lines }) {
  return <span className="md-app-block__lines">
    <span className="md-app-block__sr-only">{`${lines.added} ${lines.added === 1 ? 'line' : 'lines'} added, ${lines.removed} removed`}</span>
    <span aria-hidden="true"><span className="is-added">+{lines.added}</span>{'\u00a0'}<span className="is-removed">−{lines.removed}</span></span>
  </span>
}

export function Facts({ facts }) {
  if (!facts.length) return null
  return <dl className="md-app-block__facts">{facts.map((fact, i) => {
    // The value (plain, or a coloured change size), then its source link.
    const value = fact.lines ? <LineCounts lines={fact.lines} /> : fact.value
    return <div key={i}>
      <dt>{fact.label}</dt>
      <dd>{fact.href ? <a href={fact.href} target="_blank" rel="noopener noreferrer">{value}</a> : value}</dd>
    </div>
  })}</dl>
}

/** App-reported links open outside Möbius, marked by an arrow. */
export function ExternalLinks({ links, context = '' }) {
  if (!links.length) return null
  // A short label such as "#42" names its row for assistive technology.
  return <span className="md-app-block__links">{links.map(link =>
    <a key={link.url} className="md-app-block__link" href={link.url} target="_blank" rel="noopener noreferrer"
      aria-label={`${link.label}${context ? `, ${context}` : ''}, opens in a new tab`}>
      {link.label}<ArrowUpRight width={14} height={14} aria-hidden="true" /></a>)}</span>
}

/** A short app-reported status as a pill; `busy` adds a small spinner. */
export function StatusPill({ status, tone = 'neutral', busy = false }) {
  if (!status && !busy) return null
  return <span className={`md-app-block__pill is-${tone}`}>
    {busy ? <Spinner size={12} /> : null}
    {status || <span className="md-app-block__sr-only">Working</span>}</span>
}

/** A row's live state from a passive session (appBlockSession.js sessionItems). */
function ItemState({ live, title = '', linksInFooter = false }) {
  if (!live) return null
  return <span className="md-app-block__item-state">
    {linksInFooter ? null : <ExternalLinks links={live.links} context={title} />}
    <StatusPill status={live.status} tone={live.statusTone} busy={live.busy} />
  </span>
}

/** A live title's state mark (`titleTone`, `titleBusy`): a spinner, a check
 *  for success or accent, an exclamation mark for attention or danger, and
 *  nothing for neutral. The title's words carry the meaning; this only marks
 *  it. */
export function TitleMark({ tone = 'neutral', busy = false }) {
  if (!busy && !['success', 'accent', 'attention', 'danger'].includes(tone)) return null
  return <span className={`md-app-block__title-mark is-${busy ? 'neutral is-busy' : tone}`} aria-hidden="true">
    {busy ? <Spinner size={14} />
      : tone === 'success' || tone === 'accent' ? <Check width={14} height={14} />
        : <span className="md-app-block__title-mark-alert">!</span>}</span>
}

/** Every shape says why it offers no app view when its app is missing. */
export function UnavailableNotice({ slug, loading }) {
  return <p className="md-app-block__notice" role="status">
    {loading ? 'Checking installed apps…' : `The ${slug} app is not installed. The saved snapshot remains here.`}</p>
}

/** The block's rows. A passive session's confirmation rows (sessionSnapshot)
 *  come from the app and link nowhere; `listEdgeRefs` marks their first and
 *  last row so Confirm can require both ends to have been on screen. */
export function BlockItems({ items, onInternalNav, actionFor, listEdgeRefs = null, linksInFooter = false }) {
  if (!items.length) return null
  const first = items.findIndex(item => item.confirmation)
  const last = items.findLastIndex(item => item.confirmation)
  return <ul className="md-app-block__items">{items.map((item, i) => <li key={i} className={item.confirmation ? 'is-confirmation' : undefined}>
    {i === first ? <span ref={listEdgeRefs?.start} className="md-app-block__list-edge is-start" aria-hidden="true" /> : null}
    <div className="md-app-block__item-main">
      {item.confirmation || (item.appRow && !item.href)
        ? <span className="md-app-block__item-title">{item.title}</span>
        : <AppLink className="md-app-block__item-title" href={item.href} onInternalNav={onInternalNav}>{item.title}</AppLink>}
      <Badges badges={item.badges} />
      <Facts facts={item.facts} />
      {item.appRow && (item.meta || item.lines) ? <p className="md-app-block__item-meta">
        {item.meta}{item.meta && item.lines ? <span className="md-app-block__item-meta-divider" aria-hidden="true">·</span> : null}
        {item.lines ? <LineCounts lines={item.lines} /> : null}</p> : null}
      {item.live?.note ? <p className="md-app-block__item-note">{item.live.note}</p> : null}
    </div>
    <ItemState live={item.live} title={item.title} linksInFooter={linksInFooter} />
    {actionFor(item.action)}
    {i === last ? <span ref={listEdgeRefs?.end} className="md-app-block__list-edge is-end" aria-hidden="true" /> : null}
  </li>)}</ul>
}

/** The app's ordinary visible view, mounted only after the reader asks, with
 *  one pending intent delivered exactly once. A chat kept off screen hides it,
 *  so it lets go of the microphone and the screen. */
export function AppBlockView({ app, intent, height, onHostRequest }) {
  const hidden = useContext(ChatSurfaceHiddenContext)
  const pending = useMemo(() => ({ intent, nonce: crypto.randomUUID() }), [intent])
  const [delivered, setDelivered] = useState(false)
  return <div className="md-app-block__view" style={{ height }}>
    <Suspense fallback={<p role="status">Opening {app.name}…</p>}>
      <AppCanvas appId={app.id} appName={app.name} appSlug={app.slug} version={appFrameVersion(app)}
        storageGeneration={app.storage_generation} offlineCapable={app.offline_capable === true}
        capabilityContract={app.capability_contract || null} active={false} visible={!hidden} interactive
        navigationTarget={false} pendingIntent={delivered ? null : pending} onIntentDelivered={() => setDelivered(true)}
        onHostRequest={onHostRequest} />
    </Suspense>
  </div>
}

/** Shared block chrome. `actionFor` renders the control for one app action;
 *  `summary` is optional app-reported text shown under the saved title. */
export function AppBlockLayout({ block, app, appsLoading, onInternalNav, actionFor, toggle = null,
  summary = '', sectionRef = null, listEdgeRefs = null, onJump = null, ask = null, children = null }) {
  // A host-drawn ask (PassiveAppBlock.jsx) takes the place of the block's own
  // action, so the block still offers one action.
  const action = ask || actionFor(block.action)
  const valueFacts = (block.itemFacts === 'values' ? ' md-app-block--value-facts' : '')
    + (block.confirmFacts === 'values' ? ' md-app-block--confirm-values' : '')
  // An app that reports no rows and shows no control folds its block to one
  // quiet line (for example "Continued below" on an earlier card).
  const folded = block.appRows && !block.items.length && !action && !toggle && !summary
  // `status_placement: footer` is the block's own opt-in (appBlock.js), never
  // an app report, and applies only to an inline session block with an action
  // and no inline view (building-apps.md). Such a compact block keeps one
  // action lane throughout its lifecycle: hiding a control must not collapse
  // it, and row results take the same place.
  const footerStatus = block.statusPlacement === 'footer' && block.session && !block.expand && Boolean(block.action)
  const actionLane = footerStatus && !folded
  const linksInFooter = actionLane && block.appRows
  const results = linksInFooter ? block.items.filter(item => item.live?.links.length) : []
  const status = <>
      <TitleMark tone={block.titleTone} busy={block.titleBusy} />
      <strong>{block.title}</strong>
      <Badges badges={block.badges} />
    </>
  const jump = folded && onJump ? <button type="button" className="md-app-block__jump" onClick={onJump}>
    Jump to latest<ArrowDown width={14} height={14} aria-hidden="true" /></button> : null
  return <section ref={sectionRef} className={`md-app-block${valueFacts}${folded ? ' md-app-block--folded' : ''}${actionLane ? ' md-app-block--action-lane' : ''}${footerStatus ? ' md-app-block--footer-status' : ''}`} aria-label={block.title}>
    {footerStatus ? null : <header>
      {status}{jump}
      {/* A folded line that jumps to its newest sibling needs no second link. */}
      {folded && onJump ? null : <AppLink className="md-app-block__open" href={block.href} onInternalNav={onInternalNav}>
        {app ? <><span className="md-app-block__sr-only">Open in </span>{app.name}</> : 'Open'}
        <ChevronRight width={16} height={16} aria-hidden="true" /></AppLink>}
    </header>}
    {/* While the rows are the app's confirmation or its own rows, nothing is
        added around them. A live title is the app's; saved rows are still the
        conversation's. */}
    {block.confirmation || block.appRows ? null
      : <p className={`md-app-block__source${actionLane ? ' md-app-block__sr-only' : ''}`}>{block.liveTitle ? 'Rows from this conversation' : 'From this conversation'}</p>}
    {summary ? <p className="md-app-block__summary" role="status">{summary}</p> : null}
    <Facts facts={block.facts} />
    <BlockItems items={block.items} onInternalNav={onInternalNav} actionFor={actionFor} listEdgeRefs={listEdgeRefs} linksInFooter={linksInFooter} />
    {footerStatus || actionLane || action || toggle ? <footer>
      {/* With no header, the host still names the app beside the app's own
          title, so Confirm is never labelled only by app-chosen text. */}
      {footerStatus ? <div className="md-app-block__footer-status">
        <span className="md-app-block__footer-app">{app ? app.name : block.app}</span>
        <span className="md-app-block__footer-line">{status}</span></div> : null}
      {footerStatus ? jump : null}
      {results.length ? <div className="md-app-block__results">{results.map((item, i) =>
        <ExternalLinks key={i} links={item.live.links} context={item.title} />)}</div> : null}
      {toggle}{action}
    </footer> : null}
    {app ? null : <UnavailableNotice slug={block.app} loading={appsLoading} />}
    {children}
  </section>
}

export function StaticAppBlock({ block, app, appsLoading, onInternalNav, sectionRef = null, onOpenChange = null }) {
  const [viewIntent, setViewIntent] = useState(null)
  // A passive host keeps this block static while the reader has a view open.
  const open = viewIntent !== null
  useEffect(() => { onOpenChange?.(open) }, [onOpenChange, open])
  const onHostRequest = useTranscriptHostRequest(onInternalNav)
  const actionable = block.inline && app
  // `expand: false`: no inline view at all; an action is a link into the app.
  const openable = actionable && block.expand
  const toggleView = intent => setViewIntent(current => current === intent ? null : intent)
  const actionFor = target => {
    if (!actionable || !target) return null
    if (!openable) {
      return <AppLink className="md-app-block__action" href={appBlockHref(block.app, target.intent)}
        onInternalNav={onInternalNav}>{target.label}</AppLink>
    }
    return <button type="button" className="md-app-block__action" aria-pressed={viewIntent === target.intent}
      onClick={() => toggleView(target.intent)}>{target.label}</button>
  }
  const toggle = openable
    ? <button type="button" className="md-app-block__toggle" aria-expanded={viewIntent !== null}
      onClick={() => setViewIntent(current => current === null ? block.intent : null)}>
      <ChevronDown width={16} height={16} aria-hidden="true" />
      {viewIntent !== null ? 'Hide details' : block.expandLabel || 'Show details here'}</button>
    : null
  return <AppBlockLayout block={block} app={app} appsLoading={appsLoading} onInternalNav={onInternalNav}
    actionFor={actionFor} toggle={toggle} sectionRef={sectionRef}>
    {openable && viewIntent !== null
      ? <AppBlockView key={viewIntent} app={app} intent={viewIntent} height={block.height} onHostRequest={onHostRequest} />
      : null}
  </AppBlockLayout>
}
