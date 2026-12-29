/* A reply owns continuous prose and saved/live sources. The reply ending a
   complete answer stretch holds its time, Copy, Branch and References. */
import { Fragment, memo, useCallback, useContext, useLayoutEffect, useMemo, useRef } from 'react'
import MsgContent from './MsgContent.jsx'
import ReplyFoldLine from './ReplyFoldLine.jsx'
import MessageSources from './MessageSources.jsx'
import MessageMetaRow from './MessageMetaRow.jsx'
import { carryDurableBlockState, streamItemsToAssistantPayload } from './streamPromotion.js'
import { projectSteerContinuationMessage } from './steerContinuity.js'
import { mergeProjectedActivity } from './peerTimeline.js'
import { presentAssistantReply, presentAssistantActivity, replyOpening, replyQuestionSuppression } from './assistantReplies.js'
import { PeerTimelineRows } from './PeerTimeline.jsx'
import { PeerTimelineContext } from './peerTimelineContext.js'
import { foldFinishedReply, foldsIntoReplyLine } from './activityGrouping.js'
import { REVEAL_FOLDED_EVENT } from './replyFoldContext.js'
import { useDisclosureState } from './disclosureState.js'
import { searchTextMatches } from '../../lib/searchTermHighlight.js'
import ReplyExtras, { ReplyMenu } from '../AppExtras/ReplyExtras.jsx'
import { part } from '../AppExtras/part.jsx'
import { replySlot } from '../../lib/openedExtras.js'

const EMPTY_LEAD = <div className="chat__reply-lead" />

// Whether a row of a finished reply puts anything in its block of work.
const holdsFoldedWork = (message, positions) => !message.hidden && (!!positions.get(message.id)?.length
  || !!message.blocks?.some(block => block.reply_folded || foldsIntoReplyLine(block)))

// Both the component and payload stay memoized: a composer edit must not
// recreate the expensive answer tree or its live-to-saved disclosure identities.
function AssistantReply({
  replyGroup,
  activeRowIndex = 0,
  activeMirrorMsg,
  useDbActivePayload,
  hasLivePayload,
  streamItems,
  activitySourceBlocks,
  sealedSteerAssistant,
  chatId,
  isStreaming = false,
  // The run writing this reply still works, though a message the owner sent
  // meanwhile may have closed this section of it (then not `isStreaming`).
  running = isStreaming,
  isLastMsg = true,
  liveTail = false,
  footer = null,
  copy,
  copyPending = false,
  metaVisible = false,
  onRevealMeta,
  onFooterIntent,
  stretchSourceRows = [],
  onBranch,
  pendingQuestionRef,
  resumeCardRef,
  footerPart = 'inside',
  ...messageProps
}) {
  const timeline = useContext(PeerTimelineContext)
  const positions = timeline?.positions
  const presentationRows = replyGroup.presentationRows
  const msg = useMemo(() => {
    let source = null
    if (useDbActivePayload) {
      source = activeMirrorMsg
    } else if (hasLivePayload) {
      const livePayload = streamItemsToAssistantPayload(streamItems, { finalize: false })
      const blocks = mergeProjectedActivity(
        livePayload.blocks, activeMirrorMsg?.blocks || [], activitySourceBlocks || [],
      )
      source = {
        ...(activeMirrorMsg || presentationRows[activeRowIndex]?.message || {}),
        ...livePayload,
        role: 'assistant',
        blocks: carryDurableBlockState(blocks, activeMirrorMsg?.blocks || []),
      }
    }
    return presentationRows.length > 1 ? source : projectSteerContinuationMessage(
      sealedSteerAssistant, source, { active: isStreaming },
    )
  }, [activeMirrorMsg, activitySourceBlocks, hasLivePayload, isStreaming,
    sealedSteerAssistant, streamItems, useDbActivePayload, presentationRows, activeRowIndex])

  const sourceRows = useMemo(() => presentationRows.map((row, index) => (
    index === (activeRowIndex >= 0 ? activeRowIndex : presentationRows.length - 1)
      ? { ...row, message: msg || row.message } : row
  )), [presentationRows, activeRowIndex, msg])
  const proseRows = useMemo(() => presentAssistantReply(sourceRows, {
    activeIndex: isStreaming ? activeRowIndex : -1, positions,
  }), [sourceRows, activeRowIndex, isStreaming, positions])
  // With no streaming row yet (liveTail), the reply's last row holds the
  // live stretch the next segment's first event extends.
  const liveActivityIndex = !isStreaming ? -1
    : activeRowIndex >= 0 ? activeRowIndex : liveTail ? proseRows.length - 1 : -1
  const activity = useMemo(() => presentAssistantActivity(proseRows, {
    activeIndex: liveActivityIndex, positions,
  }), [proseRows, liveActivityIndex, positions])
  // Everything shows while the agent works; once its run ends, the work folds
  // into one block above the answer (see foldFinishedReply).
  const plan = useMemo(() => (running ? null : foldFinishedReply(activity.rows)),
    [activity.rows, running])
  const rows = plan ? plan.rows : activity.rows
  const openingRows = useMemo(() => replyOpening(activity.rows.map(row => row.message)), [activity.rows])
  // Copy names this answer to ChatView's one handler, which builds the text
  // only when pressed.
  const answerKey = presentationRows[0].key
  const [foldOpen, setFoldOpen] = useDisclosureState(chatId, `${answerKey}:reply-fold`)
  const setFoldOpenRef = useRef(setFoldOpen)
  setFoldOpenRef.current = setFoldOpen
  const toggleFold = useCallback(() => setFoldOpenRef.current(open => !open), [])
  // A search result whose words are only in a folded note opens the block
  // (ChatView's search reveal asks with this event, then highlights them).
  const planRef = useRef(plan)
  planRef.current = plan
  const replyRef = useRef(null)
  const revealFolded = useCallback(node => {
    replyRef.current = node
    if (!node) return undefined
    const reveal = event => {
      const terms = event.detail?.terms || []
      const folded = planRef.current?.rows.some(row => (row.message.blocks || [])
        .some(block => block.reply_folded && searchTextMatches(block.content, terms).length))
      if (!folded) return
      event.detail.opened = true
      setFoldOpenRef.current(true)
    }
    node.addEventListener(REVEAL_FOLDED_EVENT, reveal)
    return () => node.removeEventListener(REVEAL_FOLDED_EVENT, reveal)
  }, [])
  const readCopy = useCallback(button => copy(button, answerKey), [copy, answerKey])
  // What an app is given of this reply: its own text, not what is drawn on screen.
  const messageId = presentationRows.at(-1).message.id
  const readItem = useCallback(() => {
    const { plainText = '', markdown = '' } = copy(null, answerKey) || {}
    return { kind: 'message', chatId, messageId: String(messageId ?? ''), text: plainText, markdown }
  }, [copy, answerKey, chatId, messageId])
  const displayTimeline = useMemo(() => ({ tools: timeline?.tools, positions: activity.positions }), [timeline?.tools, activity.positions])
  // The block leads the reply's first row. Its slot is there while the agent
  // works too, so the rest of that row keeps the positions a reader's place is
  // saved by.
  const { onInternalNav } = messageProps
  const sourceBlocksAt = useCallback(index => (
    index === activeRowIndex ? activitySourceBlocks : presentationRows[index].message.blocks
  ), [activeRowIndex, activitySourceBlocks, presentationRows])
  const { positions: drawnPositions } = activity
  const lead = useMemo(() => plan ? <div className="chat__reply-lead">
    <ReplyFoldLine plan={plan} open={foldOpen} onToggle={toggleFold}>
      {plan.rows.map((row, index) => <Fragment key={row.key}>
        <PeerTimelineRows notes={row.notes} chatId={chatId} onInternalNav={onInternalNav} folded />
        {holdsFoldedWork(row.message, drawnPositions) && <li className="chat__reply-fold-row">
          <MsgContent
            foldPart="work"
            msg={row.message}
            chatId={chatId}
            messageKey={row.key}
            activityMessageId={row.message.id}
            activitySourceBlocks={sourceBlocksAt(index)}
            onInternalNav={onInternalNav}
          />
        </li>}
      </Fragment>)}
    </ReplyFoldLine>
  </div> : EMPTY_LEAD, [plan, foldOpen, toggleFold, chatId, onInternalNav, drawnPositions, sourceBlocksAt])
  // A step the reader had focused folds away with the rest: the block's line
  // takes the focus, so the keyboard keeps its place.
  const focusedRef = useRef(null)
  const folded = !!plan
  useLayoutEffect(() => {
    if (!folded || !focusedRef.current || focusedRef.current.isConnected || document.activeElement !== document.body) return
    replyRef.current?.querySelector('.chat__reply-fold .chat__activity-header')?.focus({ preventScroll: true })
  }, [folded])
  if (!msg) return null

  const firstVisibleRow = rows.findIndex(row => !row.message.hidden)
  const lastVisibleRow = rows.findLastIndex(row => !row.message.hidden)
  // A working answer that has shown only its opening rows: below the block it
  // takes the slot its footer held, its own footer line folded until its
  // first text.
  const opening = footer === 'working' && openingRows
  const branchThroughId = rows[rows.length - 1].message.id
  const settled = footer === 'settled' && !isStreaming
  const endedAt = presentationRows.at(-1).message.run_ended_ts
  // A stretch lists its References once, in its last reply's footer, after
  // time, Copy and Branch, so References never show without a footer. While
  // the answer continues they keep their place but are held, like the other
  // controls: the line does not change size when the answer settles.
  const referenceRows = stretchSourceRows
    && [...stretchSourceRows, ...sourceRows.map(row => row.message)]
  const references = footer && referenceRows && <MessageSources
    chatId={chatId}
    groups={referenceRows.map(message => message.blocks)}
    refs={referenceRows.flatMap(message => message.source_ref ? [message.source_ref] : [])}
    disclosureKey={`${rows[lastVisibleRow].key}:references`}
    held={!settled}
  />
  // One footer per complete answer stretch, never per internal run. A
  // working stretch reserves its line so settling does not jump.
  const extrasSlot = replySlot(chatId, answerKey)
  const metaRow = footer && <MessageMetaRow
    // When the reply settled: when the run that wrote its last row ended.
    // Until the server reports that, its start, and the row says so (a
    // row's own time is when it began).
    timestamp={settled ? (endedAt ?? presentationRows[0].message.ts) : null}
    timeIsStart={endedAt == null}
    copyPending={settled && copyPending}
    copy={settled && copy ? readCopy : undefined}
    // Branching continues from the whole settled reply: its last row, named
    // by the id the server stored it under.
    branch={settled && onBranch && branchThroughId != null
      ? () => onBranch(String(branchThroughId)) : undefined}
    more={settled && copy ? <ReplyMenu slot={extrasSlot} read={readItem} /> : null}
    side="start"
    visible={metaVisible}
  >
    {references}
  </MessageMetaRow>
  const extras = footer && <ReplyExtras slot={extrasSlot} onInternalNav={messageProps.onInternalNav} />
  // A tap on the reply reveals its footer for a moment, as on owner rows.
  const reveal = settled && onRevealMeta ? event => onRevealMeta(event, answerKey) : undefined
  // The footer apart (footerPart 'only'): the asking message's own footer,
  // drawn by the chat after what it placed in that message (the block of
  // open requests, an answered block, the line one left), so its time and
  // References read below them, as part of that message.
  if (footerPart === 'only') {
    return metaRow ? <li className="chat__reply chat__reply--foot" onClick={reveal}
      onPointerEnter={settled ? onFooterIntent : undefined} onFocus={settled ? onFooterIntent : undefined}>
      {metaRow}
      {extras}
    </li> : null
  }
  return <PeerTimelineContext.Provider value={displayTimeline}><li
    ref={revealFolded}
    className={`chat__reply${footerPart === 'apart' ? ' chat__reply--split' : ''}${opening ? ' chat__reply--opening' : ''}`}
    onClick={reveal}
    // Pointing at or focusing the footer's reply readies what it copies.
    onPointerEnter={settled ? onFooterIntent : undefined}
    onFocus={event => {
      focusedRef.current = event.target
      if (settled) onFooterIntent?.(event)
    }}
    onBlur={() => { focusedRef.current = null }}
    // The whole active reply is the current response: activity presentation may
    // move its live tools into an earlier row than the streaming one.
    data-current-response={activeRowIndex >= 0 ? 'true' : undefined}
  >
    <ul className="chat__reply-rows" role="presentation">
      {rows.map((row, index) => {
        const active = index === activeRowIndex
        const tail = index === lastVisibleRow
        return <Fragment key={row.key}>
          {!plan && <PeerTimelineRows notes={row.notes} chatId={chatId} onInternalNav={onInternalNav} />}
          {!row.message.hidden && <li
            className="chat__msg chat__msg--assistant"
            data-key={row.key}
            data-source-key={row.message.id !== row.key ? row.message.id : undefined}
            data-text-owner-key={row.message.reply_text_owner_key}
            data-anchor-key={row.anchorKey !== row.key ? row.anchorKey : undefined}
            data-active-assistant={active ? 'true' : undefined}
            tabIndex={-1}
          >
            <MsgContent
              {...messageProps}
              foldPart={plan ? 'rest' : undefined}
              lead={index === firstVisibleRow ? lead : undefined}
              msg={row.message}
              chatId={chatId}
              messageKey={row.key}
              activityMessageId={row.message.id}
              activitySourceBlocks={sourceBlocksAt(index)}
              isStreaming={active && isStreaming}
              replyStreaming={isStreaming}
              isActiveAnswer={active}
              isLastMsg={tail && isLastMsg}
              previousMsg={tail ? messageProps.previousMsg : null}
              onResume={tail ? messageProps.onResume : undefined}
              autoResumeEnabled={tail && messageProps.autoResumeEnabled}
              autoResumeAvailable={tail && messageProps.autoResumeAvailable}
              autoResumeSaving={tail && messageProps.autoResumeSaving}
              autoResumeError={tail ? messageProps.autoResumeError : ''}
              onAutoResumeChange={tail ? messageProps.onAutoResumeChange : undefined}
              limitResetElapsed={tail && messageProps.limitResetElapsed}
              handoff={tail ? messageProps.handoff : null}
              recoveryCredit={tail ? messageProps.recoveryCredit : null}
              pendingQuestionRef={pendingQuestionRef}
              resumeCardRef={resumeCardRef}
              // The selected row already owns the live/DB question source.
              // Suppressing its key would remove its only card on acceptance.
              suppressedQuestionKeys={replyQuestionSuppression(messageProps.suppressedQuestionKeys, activeRowIndex, index)}
            />
          </li>}
        </Fragment>
      })}
    </ul>
    {footerPart === 'inside' && metaRow}
    {footerPart === 'inside' && extras}
  </li></PeerTimelineContext.Provider>
}

/** The footer drawn apart (`footerPart="only"`): Möbius's own, since an app's
 *  `reply` part draws the answer and this is a second piece of the same one. */
export const ReplyFooter = memo(AssistantReply)

export default part('reply', memo(AssistantReply))
