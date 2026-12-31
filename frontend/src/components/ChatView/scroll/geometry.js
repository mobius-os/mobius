/** DOM geometry and scroll commands for the chat scroll controller. */

import { PIN_BOTTOM_ROOM, PIN_OFFSET } from '../chatContract.js'
import { captureLayoutSpace, clientLengthToLayout } from '../../../lib/layoutSpace.js'

/** Returns the topmost intersecting message, or the last real row while the
 * viewport is inside the dynamic reservation below the transcript.
 *
 * That fallback is load-bearing for LIVE reader ownership: a gesture through
 * reserved room still needs an anchor so streaming/layout work cannot move the
 * viewport underneath the reader. Lifecycle save/restore validates that the
 * anchor intersects real content and normalizes this live-only negative offset
 * to the real transcript tail before persistence. */
export function _topmostVisibleMsg(scrollEl, scrollTop = scrollEl.scrollTop) {
  const items = scrollEl.querySelectorAll('.chat__msg[data-key]')
  const top = scrollTop
  const bottom = top + scrollEl.clientHeight
  for (const el of items) {
    const itemTop = el.offsetTop
    if (itemTop + el.offsetHeight > top && itemTop < bottom) return el
  }
  return items[items.length - 1] || null
}


/** Container geometry captured ONCE per anchor pass and threaded through every
 * `_scrollTopOf` in that pass. The nested-part descent probes dozens of
 * children inside a 70k-px turn, and re-reading the container's scrollTop for
 * each probe is a forced-reflow hazard on chat open (the browser must
 * re-layout the whole unvirtualized transcript for any read that follows a
 * layout write). Nothing writes scroll geometry between capture and use, so
 * the captured value is exactly what each probe would have read. */
function _captureScrollMeasurement(scrollEl) {
  return {
    space: captureLayoutSpace(scrollEl),
    borderClientTop: scrollEl.getBoundingClientRect().top,
    scrollTop: scrollEl.scrollTop,
  }
}


/** Position of `el` in the scroll container's coordinate space. */
export function _scrollTopOf(scrollEl, el, measurement = null) {
  // Rects are the only measurement that is correct for BOTH a message row and
  // an arbitrarily nested part of one: a part's offsetParent is whatever
  // happens to be positioned around it, which is not reliably the row or the
  // scroll container, so an offsetTop walk silently produces a wrong (often
  // zero) part position. Both call sites already force layout.
  //
  // Every real element has a rect, so this is the only path that runs in a
  // browser. The `offsetTop` branch exists purely so plain object fixtures
  // (which have no rect) still measure row-level anchors the old way.
  if (typeof el?.getBoundingClientRect === 'function'
      && typeof scrollEl?.getBoundingClientRect === 'function') {
    const captured = measurement || _captureScrollMeasurement(scrollEl)
    const clientTopDelta = el.getBoundingClientRect().top
      - captured.borderClientTop
    return clientLengthToLayout(clientTopDelta, captured.space) + captured.scrollTop
  }
  return el?.offsetTop || 0
}


/** Index of the row's topmost child intersecting the viewport, or null.
 *
 * WHY a message needs sub-message resolution at all: one settled Möbius
 * assistant turn is routinely tens of thousands of pixels tall — a measured
 * turn in the owner's "Fixing urgent Möbius tech debt" chat renders 73,721px,
 * 77 viewport heights, 82% of that entire conversation — because agentic turns
 * interleave a few hundred text/tool worklog parts into ONE message row.
 *
 * A whole-message anchor therefore has no resolution inside the message the
 * reader is actually reading: `offset` becomes a five-digit negative number
 * that only restores correctly if the row re-renders to a byte-identical
 * height. It does not. Collapsed-then-expanded tool blocks, asynchronous
 * syntax highlighting, KaTeX, swapped webfonts and the sliced cold render each
 * move it, and every pixel of that drift lands the reader somewhere else
 * entirely — the reported "random super high up position" that then takes tens
 * of screens of scrolling to escape.
 *
 * The parts are already discrete, ordered DOM children, so addressing the Nth
 * one needs no extra markup and bounds the restore error by that part's own
 * height (tens of pixels for a worklog line) instead of the whole turn's. */
function _firstIntersectingLayoutChild(
  scrollEl,
  node,
  scrollTop,
  bottom,
  measurement,
) {
  for (let index = 0; index < (node?.children?.length || 0); index += 1) {
    const kid = node.children[index]
    const kidHeight = kid.offsetHeight || 0
    // A zero-height child can never intersect, so its rect is not read at all;
    // the shared `measurement` keeps every other probe to one rect read.
    if (kidHeight > 0) {
      const kidTop = _scrollTopOf(scrollEl, kid, measurement)
      if (kidTop + kidHeight > scrollTop && kidTop < bottom) {
        return { node: kid, path: [index] }
      }
    }
    // `display: contents` is deliberately used by the assistant copy surface:
    // it owns the copy event without creating a layout box. Its offsetHeight
    // and rect are therefore both zero even though its children make up the
    // entire visible turn. Walk through any such transparent wrapper instead
    // of treating the enormous message row as the only addressable element.
    if (kidHeight === 0 && kid.children?.length) {
      const nested = _firstIntersectingLayoutChild(
        scrollEl, kid, scrollTop, bottom, measurement,
      )
      if (nested) return { node: nested.node, path: [index, ...nested.path] }
    }
  }
  return null
}


function _partPathAt(scrollEl, row, scrollTop, measurement) {
  const viewportH = scrollEl.clientHeight || 0
  const bottom = scrollTop + viewportH
  const path = []
  let node = row
  // Descend while the addressed element is still taller than the viewport:
  // a top-level worklog part can itself be thousands of pixels, so one level
  // of resolution is not enough to say where the reader was. Stop as soon as
  // the target fits, which is when its own height bounds the restore error.
  while (node?.children?.length && node.offsetHeight > viewportH) {
    const next = _firstIntersectingLayoutChild(
      scrollEl, node, scrollTop, bottom, measurement,
    )
    if (!next) break
    path.push(...next.path)
    node = next.node
  }
  return path.length ? path : null
}


/** Child-index address of `target` within `row`, including layout-transparent
 * wrappers. Unlike `_partPathAt`, this captures the semantic element supplied
 * by the caller rather than whichever block happens to touch the viewport top. */
function _partPathToElement(row, target) {
  if (!row || !target || row === target) return null
  const path = []
  let node = target
  while (node && node !== row) {
    const parent = node.parentElement
    if (!parent?.children) return null
    const index = Array.prototype.indexOf.call(parent.children, node)
    if (index < 0) return null
    path.unshift(index)
    node = parent
  }
  return node === row && path.length ? path : null
}


/** The element a mode addresses within a row already in hand: a semantic
 * target when supplied, otherwise its structural `part` path. */
function _rowPartTarget(row, mode) {
  if (!row) return null
  const targetKey = mode?.targetKey
  if (typeof targetKey === 'string' && targetKey) {
    // A question card can move to a different sibling index while the active
    // stream reconciles into its durable message row. Prefer its semantic DOM
    // identity over the captured structural address: a still-resolving index
    // path that now points at another block is worse than an unresolved hold.
    const targets = row.querySelectorAll?.('[data-scroll-anchor-key]') || []
    for (const target of targets) {
      if (target.dataset?.scrollAnchorKey === targetKey) return target
    }
    return null
  }
  const path = Array.isArray(mode?.part) ? mode.part : null
  if (!path?.length) return row
  let node = row
  for (const index of path) {
    const next = node.children?.[index]
    // A path that only partially resolves is an UNRESOLVED location, not a
    // clamp: the caller's `offset` is measured from the addressed part, so
    // returning a shallower origin (at the top level, the row itself) would
    // teleport the reader to the top of a turn that can be tens of thousands
    // of pixels tall. Failing here lets the retention flag keep the stored
    // position instead of overwriting it with a bogus one.
    if (!next) return null
    node = next
  }
  return node
}


/** The entry of an entries row that holds the reader's place: the first one
 * starting inside the viewport (the one being read, and the least likely to
 * be the one settled away above it), else the one under the viewport top. */
function _entryAnchorAt(scrollEl, row, scrollTop, measurement, partTarget) {
  const bottom = scrollTop + (scrollEl.clientHeight || 0)
  for (const node of row.querySelectorAll?.('[data-scroll-anchor-key]') || []) {
    const top = _scrollTopOf(scrollEl, node, measurement)
    if (top >= scrollTop && top < bottom) return node
  }
  return partTarget?.closest?.('[data-scroll-anchor-key]') || null
}


/** Build an ANCHOR_AT for `row` describing the viewport at `scrollTop`. */
function _anchorModeForRow(scrollEl, row, scrollTop, extra = null) {
  if (!row?.dataset?.key) return null
  // Real DOM anchors share one rect measurement. Plain row-level fixtures use
  // the offset fallback without having to imitate browser geometry.
  const measurement = typeof scrollEl?.getBoundingClientRect === 'function'
    ? _captureScrollMeasurement(scrollEl)
    : null
  const part = _partPathAt(scrollEl, row, scrollTop, measurement)
  let target = _rowPartTarget(row, { part })
  // A row of independent entries (`data-anchor-entries`, the owner-requests
  // panel) addresses an entry by its key: entries come and go around it, so
  // a child index would land on a neighbour.
  const entry = row.hasAttribute?.('data-anchor-entries')
    ? _entryAnchorAt(scrollEl, row, scrollTop, measurement, target)
    : null
  const targetKey = entry && entry !== row && row.contains?.(entry)
    ? entry.dataset.scrollAnchorKey
    : null
  if (targetKey) target = entry
  return {
    kind: 'ANCHOR_AT',
    key: row.dataset.key,
    offset: _scrollTopOf(scrollEl, target, measurement) - scrollTop,
    ...(targetKey
      ? { part: _partPathToElement(row, entry), targetKey, neighbours: _entryNeighbours(scrollEl, row, entry, scrollTop, measurement) }
      : part == null ? {} : { part }),
    ...(extra || {}),
  }
}


/** Where an entries row's other entries sit now, nearest first after the
 * anchored one, then before it: the place to hold if the anchored entry is
 * settled away (an answer sent with it leaves when its turn ends). */
function _entryNeighbours(scrollEl, row, entry, scrollTop, measurement) {
  const all = [...(row.querySelectorAll?.('[data-scroll-anchor-key]') || [])]
  const at = all.indexOf(entry)
  if (at < 0) return []
  const order = [...all.slice(at + 1), ...all.slice(0, at).reverse()]
  return order.map(node => ({
    targetKey: node.dataset.scrollAnchorKey,
    offset: _scrollTopOf(scrollEl, node, measurement) - scrollTop,
  }))
}


/** The one element drawing a request's entry: in the open block, or in the
 * record of its answer once sent. */
function _requestEntryEl(scrollEl, targetKey) {
  return [...(scrollEl?.querySelectorAll?.('[data-scroll-anchor-key]') || [])]
    .find(node => node.dataset.scrollAnchorKey === targetKey) || null
}


/** The place an answer keeps from its Submit: the first answered entry in
 * view, or below it, where it is on screen; with every answered entry above
 * the view, the last one brought to the top as a sent message is. The reservation keeps that
 * place reachable (_computeSpacerH), so neither the block going nor a row
 * leaving the foot slides the conversation down. */
export function answerPlaceFromScroll(scrollEl, requestIds = []) {
  const entries = requestIds.map(id => _requestEntryEl(scrollEl, `request:${id}`)).filter(Boolean)
  if (!entries.length) return null
  const placed = entries
    .map(node => ({ targetKey: node.dataset.scrollAnchorKey, offset: _scrollTopOf(scrollEl, node) - scrollEl.scrollTop, height: node.offsetHeight }))
    .sort((a, b) => a.offset - b.offset)
  const shown = placed.find(({ offset, height }) => offset + height > 0)
  return shown
    ? { targetKey: shown.targetKey, offset: shown.offset }
    : { targetKey: placed.at(-1).targetKey, offset: PIN_OFFSET }
}


/** The place the conversation keeps when the open questions step aside while a
 * turn runs: where the row being read is on screen (the last one above the
 * questions when only those show), or the latest sent message when it is below
 * that row, since only a later message ends a place (_reservedTop). With the
 * questions filling the view, holding the row far above it would leave the
 * view empty: its end is brought into the top half instead. Kept reachable like an answer's place, so what the turn writes
 * fills the room the questions leave before anything moves. */
export function conversationPlaceFromScroll(scrollEl) {
  if (!scrollEl) return null
  const { scrollTop } = scrollEl
  const visible = _topmostVisibleMsg(scrollEl)
  const read = visible?.hasAttribute?.('data-anchor-entries') ? _lastConversationRow(scrollEl) : visible
  const sent = _lastUserRowEl(scrollEl)
  const row = sent && read && _scrollTopOf(scrollEl, sent) > _scrollTopOf(scrollEl, read) ? sent : read
  if (!row?.dataset?.key) return null
  const offset = _scrollTopOf(scrollEl, row) - scrollTop
  const inset = PIN_OFFSET
  return {
    key: row.dataset.key,
    offset: offset + row.offsetHeight > inset ? offset : inset - Math.max(0, row.offsetHeight - scrollEl.clientHeight / 2),
  }
}


/** The element a held tail place (answerPlaceFromScroll,
 * conversationPlaceFromScroll) is measured on; null once it is gone. */
function _tailPlaceEl(scrollEl, place) {
  if (!place) return null
  return place.targetKey ? _requestEntryEl(scrollEl, place.targetKey) : _anchorRow(scrollEl, place.key)
}


/** How many pieces of text a reading place remembers, from the end up: a view's
 * worth, so one of them outlives a turn folding the ones around it. */
const READ_PLACE_TEXTS = 8
// What was written: message text and the questions already answered.
const READ_PLACE_SELECTOR = '.chat__text, [data-scroll-anchor-key]'


/** Where the text on screen is: each written piece in view
 * (READ_PLACE_SELECTOR), lowest first, with where it starts and ends from the
 * top of the view at `scrollTop`. Not what comes and goes below the text (the
 * Thinking row, a checklist, rows above the composer). The open questions count
 * only while they are all there is in view: they come and go below the text.
 * Null with nothing written in view. */
export function readPlaceFromScroll(scrollEl, listEl, scrollTop = scrollEl?.scrollTop, mode = null) {
  const viewH = scrollEl?.clientHeight
  if (!(viewH > 0) || !listEl) return null
  const measurement = _captureScrollMeasurement(scrollEl)
  const offsetOf = el => _scrollTopOf(scrollEl, el, measurement) - scrollTop
  const place = []
  const questions = []
  const found = () => (place.length ? place : questions.length ? questions : null)
  for (let row = listEl.lastElementChild; row; row = row.previousElementSibling) {
    if (!row.offsetHeight) continue
    const asks = row.hasAttribute('data-anchor-entries')
    const rowOffset = offsetOf(row)
    if (rowOffset >= viewH) continue
    if (rowOffset + row.offsetHeight <= 0) break
    const watchingReply = mode?.kind === 'ANCHOR_AT' && mode.part && !mode.targetKey
      && !isQuestionSubmissionMode(mode) && !mode.submissionLayoutHold && row.matches('[data-current-response]')
    const pieces = row.querySelectorAll(READ_PLACE_SELECTOR)
    for (let i = pieces.length - 1; i >= 0; i -= 1) {
      const el = pieces[i]
      if (!el.offsetHeight) continue
      const offset = offsetOf(el)
      if (offset >= viewH) continue
      const end = offset + el.offsetHeight
      if (end <= 0) return found()
      // The compact transcript may replace even the text nodes. MsgContent
      // keeps the slots, not the live tool indices, stable through a fold.
      const piece = { el, offset, end }
      if (watchingReply && el.matches('.chat__text')) {
        const owner = el.closest('.chat__msg--assistant[data-key]')
        if (owner) {
          piece.fold = { hold: mode, reply: row, key: owner.dataset.key, part: _partPathToElement(owner, el) }
        }
      }
      if (asks) questions.push(piece)
      else if (place.push(piece) === READ_PLACE_TEXTS) return place
    }
  }
  return found()
}


// A tall step may have been held by a descendant which no longer exists.
function partFolded(row, path) {
  let node = row
  for (const index of path) {
    node = node.children[index]
    if (!node) return false
    if (node.matches('.chat__reply-fold-part:empty')) return true
  }
  return false
}


/** If work at the top of the view has folded, keep the lowest surviving
 * text the reader saw in that reply. A hidden interruption can put the
 * answer in a later row; a different reply cannot inherit this hold. */
export function replyHoldAfterFold(scrollEl, mode, place) {
  const live = place?.find(piece => piece.fold?.hold === mode)?.fold.reply
  if (!live || (live.isConnected && live.hasAttribute('data-current-response'))) return mode
  const row = _anchorRow(scrollEl, mode.key)
  const reply = row?.closest('.chat__reply')
  if (!reply || !partFolded(row, mode.part)) return mode
  for (const { fold, offset } of place) {
    if (fold?.hold !== mode || fold.reply !== live) continue
    const target = _anchorRow(reply, fold.key)
    const text = _rowPartTarget(target, fold)
    if (text?.matches('.chat__text') && text.offsetHeight) {
      return { ...mode, key: fold.key, part: fold.part, offset }
    }
  }
  return mode
}


/** The scrollTop at which the text a reading place remembers is where it was;
 * null once none of it is shown. The least any remembered piece asks for, so
 * the room kept is only what was below the lowest one: what appears between two
 * pieces uses it up, and what leaves between them (a turn folding its steps)
 * adds none. When the lowest piece itself got shorter it is held only while it
 * still reaches the middle of the view, or as far as it did. */
export function readPlaceTop(scrollEl, place) {
  const shown = place?.filter(({ el }) => el.isConnected && el.offsetHeight)
  if (!shown?.length) return null
  const tops = shown.map(({ el }) => _scrollTopOf(scrollEl, el))
  const top = Math.min(...shown.map(({ offset }, i) => tops[i] - offset))
  const end = tops[0] + shown[0].el.offsetHeight - top
  return Math.max(0, top - Math.max(0, Math.min(shown[0].end, scrollEl.clientHeight / 2) - end))
}


/** Whether the answered entry a tail place holds is still drawn by the open
 * block, its record yet to come. */
export function answerRecordPending(scrollEl, listEl, place) {
  const entry = place?.targetKey ? _tailPlaceEl(scrollEl, place) : null
  return Boolean(entry && questionAtTail(listEl)?.contains(entry))
}


/** An entry hold whose entry left: the same entry in its answer's record, or
 * else the same place on the nearest entry still shown, where it was when the
 * hold was taken. The mode itself when its entry is still there, or when it is
 * not an entry hold. */
export function entryHoldAfterRemoval(scrollEl, mode) {
  if (mode?.kind !== 'ANCHOR_AT' || !mode.targetKey || !Array.isArray(mode.neighbours)) return mode
  const row = _anchorRow(scrollEl, mode.key)
  if (row && _rowPartTarget(row, mode)) return mode
  // Answered: the entry is drawn by its answers' record, in the same place.
  const { neighbours: _live, ...settled } = mode
  const recorded = _requestEntryEl(scrollEl, mode.targetKey)
  const record = recorded?.closest?.('.chat__msg[data-key]')
  if (record) return { ...settled, key: record.dataset.key, part: _partPathToElement(record, recorded) }
  if (!row) return mode
  const keyed = new Map([...(row.querySelectorAll?.('[data-scroll-anchor-key]') || [])]
    .map(node => [node.dataset.scrollAnchorKey, node]))
  const at = mode.neighbours.findIndex(n => keyed.has(n.targetKey))
  if (at < 0) return mode
  const next = mode.neighbours[at]
  return {
    ...mode,
    targetKey: next.targetKey,
    offset: next.offset,
    part: _partPathToElement(row, keyed.get(next.targetKey)),
    neighbours: mode.neighbours.slice(at + 1),
  }
}


/** Snapshot the reader's current scroll position as an ANCHOR_AT mode
 *  (the same {key, offset} the gesture-gated scroll handler stamps when
 *  the user scrolls up). Returns null when there's no scroll element or
 *  no anchorable message.
 *
 *  Why this exists: a non-pinning send must not leave a stale PIN_USER_MSG
 *  behind. The send sites call this to convert a stale PIN into the reader's
 *  actual position. Reservation then follows whether that held viewport still
 *  shows the latest user row; mode alone neither grants nor retires it. */
export function anchorModeFromScroll(scrollEl) {
  if (!scrollEl) return null
  return focusAnchorModeFromScroll(scrollEl) || _anchorModeForRow(
    scrollEl,
    _topmostVisibleMsg(scrollEl),
    scrollEl.scrollTop,
  )
}


/** The reader's place while they work in a row of entries
 * (`data-anchor-entries`, the owner-requests block): the visible
 * `data-scroll-anchor-key` element holding focus, addressed by that key. Text
 * streamed above the row, and entries added or settled around the focused one,
 * then never move it on screen: the anchor is the entry, not the topmost row
 * (above the block, where new rows can be inserted). Null otherwise. */
export function focusAnchorModeFromScroll(
  scrollEl,
  active = globalThis.document?.activeElement,
) {
  const target = active?.closest?.('[data-anchor-entries] [data-scroll-anchor-key]')
  if (!scrollEl || !target || scrollEl.contains?.(target) !== true) return null
  const top = _scrollTopOf(scrollEl, target)
  const height = target.offsetHeight || 0
  const scrollTop = scrollEl.scrollTop
  if (!(top + height > scrollTop && top < scrollTop + scrollEl.clientHeight)) return null
  return anchorModeForElement(scrollEl, target)
}


const NOT_TEXT_INPUTS = new Set(['button', 'checkbox', 'color', 'file', 'hidden', 'radio', 'range', 'reset', 'submit'])

function _isTextField(target) {
  const tag = typeof target?.tagName === 'string' ? target.tagName.toLowerCase() : ''
  if (tag === 'input') return !NOT_TEXT_INPUTS.has(String(target.type || 'text').toLowerCase())
  return tag === 'textarea' || target?.isContentEditable === true
}


/** The mode a press or focus on `target` leads to while the reader holds
 * `mode`: an ordinary hold is rebased onto the owner-requests entry worked
 * in. So is following once the owner works in an entry's text box, which must
 * stay put while they type; and once they open or close an entry's
 * details, which they are reading. A press on a choice, a file input or
 * the rest of the entry keeps following (it goes on to follow the reply the
 * answers start), and a send pin and a question submission keep theirs. Null
 * when nothing changes. */
export function entryHoldOnWork(scrollEl, mode, target) {
  if (isQuestionSubmissionMode(mode)) return null
  const works = _isTextField(target) || Boolean(target?.closest?.('[aria-expanded]'))
  if (mode?.kind !== 'ANCHOR_AT' && !(mode?.kind === 'FOLLOW_BOTTOM' && works)) return null
  const hold = focusAnchorModeFromScroll(scrollEl, target)
  if (!hold || (hold.key === mode.key && hold.targetKey === mode.targetKey
      && Math.abs(hold.offset - mode.offset) <= 0.5)) return null
  return hold
}


/** Snapshot one exact rendered element as an ANCHOR_AT. The element must live
 * inside a keyed message row so the ordinary row + nested-part resolver can
 * follow it across the active/durable assistant surface handoff. */
export function anchorModeForElement(scrollEl, target) {
  const row = target?.closest?.('.chat__msg[data-key]')
  const part = _partPathToElement(row, target)
  if (!scrollEl || !row?.dataset?.key || !part) return null
  const measurement = typeof scrollEl.getBoundingClientRect === 'function'
    ? _captureScrollMeasurement(scrollEl)
    : null
  return {
    kind: 'ANCHOR_AT',
    key: row.dataset.key,
    part,
    ...(target.dataset?.scrollAnchorKey
      ? { targetKey: target.dataset.scrollAnchorKey }
      : {}),
    ...(target.dataset?.scrollAnchorKey && row.hasAttribute?.('data-anchor-entries')
      ? { neighbours: _entryNeighbours(scrollEl, row, target, scrollEl.scrollTop, measurement) }
      : {}),
    offset: _scrollTopOf(scrollEl, target, measurement) - scrollEl.scrollTop,
  }
}


/** Return the exact settled hold that makes a focused editor fully visible in
 * the usable chat viewport. The browser does not know that the composer is an
 * overlay, so its native caret reveal can stop underneath it. This derives the
 * required scrollTop without writing it; the controller still commits through
 * its ordinary mode funnel. If the editor is taller than the usable region,
 * its caret-bearing bottom edge wins; with `fromTop`, its first line stays. */
export function modeForInlineEditorReveal({
  scrollEl,
  editor,
  visibleTop,
  visibleBottom,
  gap = 8,
  beforeTypingScrollTop = null,
  fromTop = false,
}) {
  if (!scrollEl || !editor
      || !Number.isFinite(visibleTop)
      || !Number.isFinite(visibleBottom)) return null
  const rect = editor.getBoundingClientRect?.()
  if (!Number.isFinite(rect?.top)
      || !Number.isFinite(rect?.bottom)
      || visibleBottom <= visibleTop) return null

  const topLimit = visibleTop + gap
  const bottomLimit = visibleBottom - gap
  const usableHeight = Math.max(0, bottomLimit - topLimit)
  const maxScrollTop = Math.max(0, scrollEl.scrollHeight - scrollEl.clientHeight)
  const space = captureLayoutSpace(scrollEl)
  // A native caret scroll is not a request to move the card. If the editor
  // still fits at the pre-keystroke position, keep that position. Focus and
  // keyboard-driven viewport changes do not supply a pre-keystroke position.
  if (Number.isFinite(beforeTypingScrollTop) && beforeTypingScrollTop <= maxScrollTop) {
    const shift = (scrollEl.scrollTop - beforeTypingScrollTop) * space.zoom
    // Hold the field itself there, not the topmost row: a row above it that
    // grows later must not push the field the owner is typing in.
    if (rect.top + shift >= topLimit && rect.bottom + shift <= bottomLimit) {
      return _editorHoldAt(scrollEl, editor, beforeTypingScrollTop, { ownField: true })
    }
  }

  const editorHeight = rect.bottom - rect.top
  let clientDelta = 0
  if (rect.bottom > bottomLimit) {
    clientDelta = rect.bottom - bottomLimit
    if (fromTop) clientDelta = Math.max(0, Math.min(clientDelta, rect.top - topLimit))
  } else if (editorHeight <= usableHeight && rect.top < topLimit) {
    clientDelta = rect.top - topLimit
  }
  if (Math.abs(clientDelta) <= 0.5) return null

  const layoutDelta = clientLengthToLayout(clientDelta, space)
  if (!Number.isFinite(layoutDelta)) return null
  const targetScrollTop = Math.min(
    maxScrollTop,
    Math.max(0, scrollEl.scrollTop + layoutDelta),
  )
  if (Math.abs(targetScrollTop - scrollEl.scrollTop) <= 0.5) return null
  return _editorHoldAt(scrollEl, editor, targetScrollTop)
}


/** The hold for a focused editor's view at `targetScrollTop`: on its entry
 * when it is in a row of entries (the owner-requests block), so a reply
 * streamed above the block after the keyboard opened does not push it down;
 * with `ownField`, on the field's own keyed card (or the field) wherever it
 * is; otherwise on the topmost row in view. */
function _editorHoldAt(scrollEl, editor, targetScrollTop, { ownField = false } = {}) {
  const entry = editor?.closest?.('[data-anchor-entries] [data-scroll-anchor-key]')
    || (ownField ? editor?.closest?.('[data-scroll-anchor-key]') || editor : null)
  const mode = entry && scrollEl.contains?.(entry) ? anchorModeForElement(scrollEl, entry) : null
  if (mode) {
    const shift = scrollEl.scrollTop - targetScrollTop
    return {
      ...mode,
      offset: mode.offset + shift,
      ...(mode.neighbours ? { neighbours: mode.neighbours.map(n => ({ ...n, offset: n.offset + shift })) } : {}),
    }
  }
  return _anchorModeForRow(
    scrollEl,
    _topmostVisibleMsg(scrollEl, targetScrollTop),
    targetScrollTop,
  )
}


/** When opening the keyboard from the physical tail, keep the Submit end of
 * the card in reach if the focused editor still fits there. Do not follow new
 * output or scroll away from an earlier entry in a tall panel. An
 * owner-requests entry hold (entryHoldOnWork) stays on its entry, only moved
 * to the tail, so removal repair and following after its answer still apply. */
export function modeForInlineEditorTailResize({ scrollEl, editor, visibleTop, visibleBottom, mode = null }) {
  const rect = editor.getBoundingClientRect?.()
  if (!Number.isFinite(rect?.top) || !Number.isFinite(rect?.bottom)) return null
  const scrollTop = Math.max(0, scrollEl.scrollHeight - scrollEl.clientHeight)
  const shift = (scrollEl.scrollTop - scrollTop) * captureLayoutSpace(scrollEl).zoom
  if (rect.top + shift < visibleTop || rect.bottom + shift > visibleBottom) return null
  const row = mode?.targetKey ? _anchorRow(scrollEl, mode.key) : null
  const entry = row?.hasAttribute?.('data-anchor-entries') ? _rowPartTarget(row, mode) : null
  if (entry) {
    const measurement = typeof scrollEl.getBoundingClientRect === 'function'
      ? _captureScrollMeasurement(scrollEl)
      : null
    return {
      ...mode,
      offset: _scrollTopOf(scrollEl, entry, measurement) - scrollTop,
      neighbours: _entryNeighbours(scrollEl, row, entry, scrollTop, measurement),
    }
  }
  return physicalBottomAnchorModeFromScroll(scrollEl)
}


/** Return the hold that makes a question answer grow UPWARD, like the
 * composer: when the answer's card sat at the bottom of the usable viewport,
 * the editor's bottom edge ends where it was on screen before the edit, and
 * the conversation above it moves.
 *
 * `editorBottomBefore` is the editor's client bottom edge read before the
 * edit. Whatever else moved the viewport in the same pass (a deletion at the
 * physical tail clamping scrollTop, a native caret reveal, an anchor repair
 * for content above), the edge's remaining displacement is exactly what is
 * still owed, so the target is the current scrollTop plus that displacement.
 * Without a pre-edit edge (a resize no input drove) no hold applies.
 *
 * "At the bottom" means the card's lower edge was within `bottomBand` of the
 * usable bottom, or beneath the overlaid composer (an open phone keyboard)
 * but still inside the scroller, and the editor's own bottom edge was
 * visible. A card higher up still grows down into the room below it, as does
 * a card taller than the view whose lower edge is below the scroller (a
 * grouped card answered from its top), and a reader holding the card out of
 * view is not moved; all keep the ordinary caret reveal. Returns null when no
 * hold applies. Like `modeForInlineEditorReveal`, it derives the target
 * without writing it. */
export function modeForInlineEditorGrowth({
  scrollEl,
  editor,
  editorBottomBefore,
  visibleTop,
  visibleBottom,
  bottomBand,
}) {
  if (!scrollEl || !editor
      || !Number.isFinite(editorBottomBefore)
      || !Number.isFinite(visibleTop)
      || !Number.isFinite(visibleBottom)
      || visibleBottom <= visibleTop) return null
  const card = editor.closest?.('[data-question-id]')
  const editorRect = editor.getBoundingClientRect?.()
  const cardRect = card?.getBoundingClientRect?.()
  if (!Number.isFinite(editorRect?.bottom) || !Number.isFinite(cardRect?.bottom)) {
    return null
  }
  // The card's lower edge moves with the field's: the rows under the field
  // keep their size.
  const shift = editorRect.bottom - editorBottomBefore
  if (Math.abs(shift) <= 0.5) return null
  const cardBottomBefore = cardRect.bottom - shift
  const scrollerBottom = scrollEl.getBoundingClientRect?.().bottom
  if (editorBottomBefore < visibleTop || editorBottomBefore > visibleBottom + 0.5
      || cardBottomBefore < visibleBottom - bottomBand
      || !(cardBottomBefore <= scrollerBottom + 0.5)) return null

  const layoutDelta = clientLengthToLayout(shift, captureLayoutSpace(scrollEl))
  if (!Number.isFinite(layoutDelta)) return null
  const maxScrollTop = Math.max(0, scrollEl.scrollHeight - scrollEl.clientHeight)
  const targetScrollTop = Math.min(
    maxScrollTop,
    Math.max(0, scrollEl.scrollTop + layoutDelta),
  )
  if (Math.abs(targetScrollTop - scrollEl.scrollTop) <= 0.5) return null
  return _editorHoldAt(scrollEl, editor, targetScrollTop)
}


/** The last keyed row that is conversation: a row of live entries (the
 * owner-requests block) is never a durable or tail location. */
function _lastConversationRow(scrollEl) {
  const items = [...scrollEl.querySelectorAll('.chat__msg[data-key]')]
  for (let index = items.length - 1; index >= 0; index -= 1) {
    if (!items[index].hasAttribute?.('data-anchor-entries')) return items[index]
  }
  return null
}


/** Create a settled anchor with the latest real conversation content at the
 * viewport bottom. This is a one-time restoration target, NOT FOLLOW_BOTTOM:
 * later streaming/layout growth cannot drag the reader after return. */
export function bottomAnchorModeFromScroll(scrollEl) {
  if (!scrollEl) return null
  const last = _lastConversationRow(scrollEl)
  const key = last?.dataset?.key
  if (!last || !key) return null
  // Exclude reservation from the anchor calculation. Whether the resulting
  // held viewport qualifies for latest-user room is decided separately.
  const spacerH = scrollEl.querySelector('.spacer-dynamic')?.offsetHeight || 0
  const realContentH = scrollEl.scrollHeight - spacerH
  const targetScrollTop = Math.max(0, realContentH - scrollEl.clientHeight)
  return _anchorModeForRow(
    scrollEl,
    last,
    targetScrollTop,
    { defaultTail: true },
  )
}


/** Create a settled hold anchor at the true physical scroll tail.
 *
 * This is deliberately different from `bottomAnchorModeFromScroll`, which
 * excludes the dynamic reservation for the automatic no-location restore.
 * An explicit attention-nudge tap asks to see everything after the question
 * or paused card too: composer clearance, any remaining reservation, and the
 * card's primary action. Keep that one-shot navigation as ANCHOR_AT rather
 * than FOLLOW_BOTTOM so revealing a control cannot manufacture live-follow
 * intent for a later answer or resume. Persistence independently rejects an
 * off-content physical anchor, so this live navigation cannot recreate a
 * blank viewport on reload.
 */
export function physicalBottomAnchorModeFromScroll(scrollEl) {
  if (!scrollEl) return null
  const last = _lastConversationRow(scrollEl)
  const key = last?.dataset?.key
  if (!last || !key) return null
  const targetScrollTop = Math.max(
    0,
    scrollEl.scrollHeight - scrollEl.clientHeight,
  )
  return _anchorModeForRow(scrollEl, last, targetScrollTop)
}


/** Create a settled hold that reveals `targetEl` FROM ITS TOP: its top edge
 * rests `topGap` px below the usable viewport top, so a tapped question card
 * is read from the first word of its prompt rather than scrolled until only
 * its tail (the submit action) clears the composer — the physical-tail hold
 * above. When the card is taller than the viewport this deliberately leaves
 * its action below the fold, one scroll away; when it fits, the whole card
 * (prompt and action) is visible.
 *
 * The anchor addresses the keyed row that OWNS `targetEl`, folding the
 * target-vs-row offset into the ANCHOR_AT so an inner card is positioned
 * exactly. Mirrors revealAnchor's exact-target math; returns null when no
 * scroll element or owning keyed row exists so the caller can fall back. */
export function topRevealAnchorMode(scrollEl, targetEl, topGap = 0) {
  const row = targetEl?.closest?.('.chat__msg[data-key]')
  if (!scrollEl || !row?.dataset?.key) return null
  let offset = topGap
  const targetRect = targetEl.getBoundingClientRect?.()
  const rowRect = row.getBoundingClientRect?.()
  if (Number.isFinite(targetRect?.top) && Number.isFinite(rowRect?.top)) {
    const delta = clientLengthToLayout(
      targetRect.top - rowRect.top,
      captureLayoutSpace(scrollEl),
    )
    if (Number.isFinite(delta)) offset -= delta
  }
  return { kind: 'ANCHOR_AT', key: row.dataset.key, offset }
}


/** Freeze a viewport to real conversation content.
 *
 * A reader can begin moving through latest-user reservation. There may be no
 * exact visible row in that region, but the gesture must still retire live
 * follow. Settle at the latest real-content tail; spacer is then recomputed
 * from whether the held viewport still shows the latest user row.
 *
 * `scrollTop` names the viewport top to describe; a same-chat mode switch
 * passes where the incoming view's top will fall. */
export function contentHoldModeFromScroll(scrollEl, scrollTop = scrollEl?.scrollTop) {
  if (!scrollEl) return null
  // Lifecycle anchors must describe visible conversation content. Live scroll
  // handling may temporarily anchor reserved room, but foreground/chat restore
  // must never recreate that blank viewport.
  //
  // The row walk and the nested-part descent run exactly once here. This is
  // the chat-exit path, synchronous on the switch tap, and the descent into a
  // 70k-px turn is the bulk of that tap's geometry reads; the positional
  // fallback below reuses this anchor rather than rebuilding it, since
  // `anchorModeFromScroll` would perform the identical walk over identical,
  // unwritten geometry and produce the identical mode.
  const row = _topmostVisibleMsg(scrollEl, scrollTop)
  const visibleAnchor = _anchorModeForRow(scrollEl, row, scrollTop)
  // The row is already in hand — validate against it directly rather than
  // re-resolving through the scroll container.
  if (visibleAnchor && _anchorModeIntersectsContent(
    _rowPartTarget(row, visibleAnchor), visibleAnchor, scrollEl.clientHeight,
  )) return visibleAnchor

  const spacerH = scrollEl.querySelector?.('.spacer-dynamic')?.offsetHeight || 0
  const realContentBottom = Math.max(
    0,
    (scrollEl.scrollHeight || 0) - spacerH - (scrollEl.clientHeight || 0),
  )
  // A transient/unkeyed descendant can fill the viewport even though no
  // canonical row intersects it. While the reader is still inside real
  // content, preserve the exact scrollTop with the nearest keyed row's offset.
  // Only reserved blank space settles to the real-content tail.
  if ((scrollTop || 0) <= realContentBottom + 1) {
    if (visibleAnchor) return visibleAnchor
  }
  return bottomAnchorModeFromScroll(scrollEl)
}


/** Resolve the DOM row a PIN_USER_MSG targets: the user row whose
 *  `data-cid` equals the mode's cid.
 *
 *  A strict exact match with NO last-row fallback. The pinned row carries its
 *  final `cid` from mint (the same value the optimistic row and the confirmed
 *  server row share), so the exact selector always resolves the just-sent row —
 *  the ts-swap that once broke the exact lookup (and forced a last-row
 *  fallback) cannot happen anymore. */
export function _pinnedUserEl(scrollEl, cid) {
  if (!scrollEl || cid == null) return null
  const esc = (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(cid) : cid
  return scrollEl.querySelector(`.chat__msg--user[data-cid="${esc}"]`)
}

/** The LAST user row in the DOM — for the one spacer-geometry caller that
 *  legitimately wants "the newest user row" independent of pin identity (a
 *  transiently-null lastUserMsgRef during a render swap). Kept separate from
 *  `_pinnedUserEl` so the pin selector stays strict. */
export function _lastUserRowEl(scrollEl) {
  if (!scrollEl) return null
  const rows = scrollEl.querySelectorAll('.chat__msg--user[data-cid]')
  return rows.length ? rows[rows.length - 1] : null
}

/** The open questions (the owner-requests block), which end the list below the
 *  conversation; null while none are drawn. */
export function questionAtTail(listEl) {
  for (let row = listEl?.lastElementChild; row; row = row.previousElementSibling) {
    if (row.hasAttribute?.('data-anchor-entries')) return row
    if (!row.matches?.('.chat__reply--foot')) return null
  }
  return null
}


export const openQuestionCount = listEl => questionAtTail(listEl)?.querySelectorAll('[data-request-id]').length || 0


/** The height of what follows the open questions (the reply's footer line):
 *  the room a followed reply keeps when none was kept yet. */
export function questionFootHeight(listEl) {
  let height = 0
  for (let row = questionAtTail(listEl)?.nextElementSibling; row; row = row.nextElementSibling) height += row.offsetHeight
  return height
}


/** Whether any of these requests' entries shows in the view. */
export function requestInView(scrollEl, requestIds = []) {
  return requestIds.some(id => {
    const node = _requestEntryEl(scrollEl, `request:${id}`)
    const offset = node ? _scrollTopOf(scrollEl, node) - scrollEl.scrollTop : 0
    return Boolean(node) && offset + node.offsetHeight > 0 && offset < scrollEl.clientHeight
  })
}


/** Where the conversation ends, before the questions at the tail: the bottom
 *  of its last row, without the reply's footer (it moves below the questions). */
function _conversationEnd(scrollEl, listEl) {
  for (let row = listEl?.lastElementChild; row; row = row.previousElementSibling) {
    if (row.matches?.('[data-anchor-entries], .chat__reply--foot')) continue
    const end = row.querySelector?.('.chat__reply-rows') || row
    return _scrollTopOf(scrollEl, end) + end.offsetHeight
  }
  return 0
}


/** The room between the end of the conversation and the composer at
 *  `scrollTop`: what a view following the tail keeps while questions wait
 *  below it (followTopAboveQuestion). */
export function conversationEndRoom(scrollEl, listEl) {
  return scrollEl.scrollTop + scrollEl.clientHeight - _clearance(listEl) - _conversationEnd(scrollEl, listEl)
}

function _clearance(listEl) {
  return parseFloat(getComputedStyle(listEl).paddingBottom) || 0
}


/** The scrollTop that follows the conversation but not the questions that
 *  arrived below it: its end keeps `room` above the composer, and the place a
 *  sent message or an answer holds is not scrolled past its reservation. */
export function followTopAboveQuestion(scrollEl, listEl, room, lastUserMsgEl, tailPlace, readPlace) {
  const followed = _conversationEnd(scrollEl, listEl) + room + _clearance(listEl) - scrollEl.clientHeight
  const reserved = _reservedTop(scrollEl, lastUserMsgEl, tailPlace, readPlace)
  return Math.max(0, followed, reserved == null ? 0 : _reservationMetrics(scrollEl, listEl).reachable(reserved))
}


/** Apply a scroll mode by setting scrollTop. Idempotent — call as
 *  often as layout changes happen. `followTop` replaces the physical tail for a
 *  view that follows the conversation above unread questions. */
export function applyMode(scrollEl, mode, { followTop = null } = {}) {
  if (!scrollEl || !mode) return
  switch (mode.kind) {
    case 'INITIAL':
      return
    case 'PIN_USER_MSG': {
      const el = _pinnedUserEl(scrollEl, mode.cid)
      if (el) scrollEl.scrollTop = Math.max(0, el.offsetTop - PIN_OFFSET)
      return
    }
    case 'FOLLOW_BOTTOM':
      // Follow the one physical tail. While reply reservation remains, real
      // output consumes it without changing this target; once it is exhausted,
      // the same target advances with the stream.
      //
      // The tail is the browser's own scroll clamp, so ask for the full
      // scrollHeight and let it clamp. `scrollHeight - clientHeight` is built
      // from two independently rounded integers: on a fractional layout (the
      // desktop shell runs at zoom 0.9) it can land up to a layout pixel short
      // of the real end, and every follow write then lifted a reader resting
      // at the true bottom by that much (two device pixels on a 2x display).
      scrollEl.scrollTop = followTop ?? scrollEl.scrollHeight
      return
    case 'ANCHOR_AT': {
      const el = _anchorEl(scrollEl, mode)
      if (el) {
        scrollEl.scrollTop = Math.max(
          0, _scrollTopOf(scrollEl, el) - mode.offset,
        )
      }
      return
    }
  }
}

export function _pinReapplyNeeded(scrollEl, mode, lastPinTop) {
  if (!scrollEl || mode?.kind !== 'PIN_USER_MSG') return false
  const el = _pinnedUserEl(scrollEl, mode.cid)
  if (!el) return false
  const target = Math.max(0, el.offsetTop - PIN_OFFSET)
  const maxScrollTop = scrollEl.scrollHeight - scrollEl.clientHeight
  const targetReachable = maxScrollTop >= target - 1
  const clampedShort = scrollEl.scrollTop < target - 1
    && targetReachable
  // Never repair an unchanged target by moving the viewport backward. A
  // scrollTop beyond the pin is indistinguishable from (and normally means) a
  // real downward reader gesture whose scroll event may still be queued behind
  // a busy renderer. Legitimate layout damage either moves the target itself
  // (offsetTop changed) or clamps the viewport short of it.
  return el.offsetTop !== lastPinTop || clampedShort
}

/** Resolve the row an ANCHOR_AT mode targets: the element whose `data-key`
 *  equals the mode's key. */
export function _anchorRow(scrollEl, key) {
  if (!scrollEl || key == null) return null
  const esc = (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(key) : key
  return scrollEl.querySelector(`[data-key="${esc}"]`)
    || scrollEl.querySelector(`[data-anchor-key="${esc}"]`)
    || scrollEl.querySelector(`[data-source-key="${esc}"]`)
    || scrollEl.querySelector(`[data-cid="${esc}"]`)
}


/** Resolve the exact element an ANCHOR_AT addresses: the message row, or the
 *  `part`-th child of that row when the anchor carries sub-message resolution.
 *  Null when the row is gone OR its part path no longer resolves; both are
 *  unresolved locations and neither may be applied. */
export function _anchorEl(scrollEl, mode) {
  return _rowPartTarget(_anchorRow(scrollEl, mode?.key), mode)
}

/** The defining ANCHOR_AT invariant: its row intersects the viewport encoded
 * by `offset`. Negative offsets are valid while the row remains partially
 * visible; an offset beyond either edge describes layout reservation, not a
 * readable conversation location. */
export function _anchorModeIntersectsContent(target, mode, viewportHeight) {
  const offset = Number(mode?.offset)
  return !!target
    && Number.isFinite(offset)
    && Number.isFinite(viewportHeight)
    && viewportHeight > 0
    && offset < viewportHeight
    && offset > -target.offsetHeight
}


export function _durableSubmissionMode(mode) {
  if (!isQuestionSubmissionMode(mode) && !mode?.submissionLayoutHold) return mode
  const {
    submissionLayoutHold: _transientLayoutHold,
    queuedOverPinCid: _transientPinCid,
    questionSubmitBaseMode: _transientBaseMode,
    questionPrepareCancelMode: _transientCancelMode,
    ...durable
  } = mode
  return durable
}


/** A submitted in-message question temporarily overlays the reader's prior
 * mode. The overlay is semantic rather than viewport-sized: keyboard, toolbar,
 * pane, and orientation geometry must all preserve it until visible response
 * activity or newer reader intent explicitly releases it. */
export function isQuestionSubmissionMode(mode) {
  return mode?.kind === 'ANCHOR_AT'
    && Object.hasOwn(mode, 'questionSubmitBaseMode')
}


/** A focused custom Q&A answer gives the browser one narrow exception to the
 * ordinary viewport-resize rule: native caret reveal becomes the new exact
 * reading hold instead of being overwritten by the pre-keyboard anchor, and so
 * does an answer's upward growth at the chat bottom. Stronger send pins, live following, and the question-submission overlay keep
 * their existing ownership contracts. */
export function modeForQuestionEditingViewportChange(mode, caretAnchor = null) {
  if (mode?.kind !== 'ANCHOR_AT'
      || isQuestionSubmissionMode(mode)
      || !caretAnchor) return mode
  if (mode.key === caretAnchor.key && mode.targetKey === caretAnchor.targetKey
      && Math.abs(mode.offset - caretAnchor.offset) <= 0.5) return mode
  return caretAnchor
}


/** The ANCHOR_AT twin of `_pinReapplyNeeded` — the SAME two-case repair. A
 *  settled anchor drifts off its reader-chosen position when either the anchor
 *  element's offsetTop SHIFTED (content grew above it) or scrollTop was CLAMPED
 *  short of the target and the target is now reachable again. Gating on
 *  those conditions (never "every layout tick") keeps steady-state streaming
 *  below the anchor a no-op, so the post-reveal repair this enables cannot
 *  reintroduce the May-2026 re-apply-every-RO-firing jitter. Background panes
 *  resize routinely once panes exist, which is why the anchor now needs the
 *  clamp-repair PIN already had (design §2 prerequisite). */
export function _anchorReapplyNeeded(scrollEl, mode, lastAnchorTop) {
  if (!scrollEl || mode?.kind !== 'ANCHOR_AT') return false
  const el = _anchorEl(scrollEl, mode)
  if (!el) return false
  const anchorTop = _scrollTopOf(scrollEl, el)
  const target = Math.max(0, anchorTop - mode.offset)
  const maxScrollTop = scrollEl.scrollHeight - scrollEl.clientHeight
  const targetReachable = maxScrollTop >= target - 1
  const clampedShort = scrollEl.scrollTop < target - 1 && targetReachable
  // As with a send pin, overshooting an unchanged anchor belongs to the
  // reader. Browser clamps only shorten scrollTop; target movement is already
  // represented by the anchor's container-space top changing.
  //
  // That top is rect-derived, so it is a float: compare with the same 0.5px
  // tolerance `writeMode` uses, or sub-pixel font-swap drift reads as a shift
  // and fires a repair write.
  // Deliberately only two cases: the anchor MOVED, or the browser clamped us
  // short of a target that is reachable again. An element merely changing its
  // own height is NOT a repair case — the reader's distance from that
  // element's top is what holds them, and re-deriving it on a height change
  // moves them off the content they were reading, which is the "it lands on
  // the right position and then scrolls to the wrong one" failure.
  // A null baseline means no recorded position to compare against, which is
  // itself a repair case (as it was under the previous strict !==).
  if (!Number.isFinite(lastAnchorTop)) return true
  return Math.abs(anchorTop - lastAnchorTop) >= 0.5 || clampedShort
}


/** Whether the viewport has physically moved off a settled ANCHOR_AT.
 *
 * A settled anchor is the controller's record of what the reader sees. The
 * reader can still move the viewport without an owned gesture — inertial
 * momentum that outlives the gesture's settle edge, or a touch that stops or
 * re-flicks momentum without reporting input — and those scrolls are
 * deliberately ignored as layout-owned. This compares the scrollTop the anchor
 * encodes (clamped to the reachable range) with the actual one. An anchor
 * whose target no longer resolves reports false: its semantic address is the
 * only location left and must not be replaced by a measurement. */
export function anchorModeDisplaced(scrollEl, mode) {
  if (!scrollEl || mode?.kind !== 'ANCHOR_AT') return false
  const el = _anchorEl(scrollEl, mode)
  if (!el) return false
  const target = Math.max(0, _scrollTopOf(scrollEl, el) - mode.offset)
  const maxScrollTop = Math.max(0, scrollEl.scrollHeight - scrollEl.clientHeight)
  return Math.abs(scrollEl.scrollTop - Math.min(target, maxScrollTop)) > 1
}



// The browser lays the transcript out in fractions of a pixel, then snaps
// offsetHeight and clientHeight to whole pixels and scroll offsets to device
// pixels. A reservation built from the snapped integers can end a fraction of a
// pixel short of the pin target (the list reads up to half a pixel taller than
// it is). The first pin then clamps one device pixel low, and the next
// legitimate reapply of the same pin (turn settle, keyboard, resize) finishes
// the move once growth has made the target reachable: the sent row visibly
// nudges after it landed. The reservation is therefore measured on the
// fractional layout boxes and reaches the device pixel the browser will
// actually scroll to. One layout unit absorbs the spacer's own snapping.
const LAYOUT_UNIT_PX = 1 / 64

function _reservationMetrics(scrollEl, listEl) {
  const scrollRect = typeof scrollEl.getBoundingClientRect === 'function'
    ? scrollEl.getBoundingClientRect()
    : null
  const listRect = typeof listEl.getBoundingClientRect === 'function'
    ? listEl.getBoundingClientRect()
    : null
  if (!(scrollRect?.height > 0) || !(listRect?.height > 0)) {
    return {
      viewH: scrollEl.clientHeight,
      listH: listEl.offsetHeight,
      reachable: target => target,
    }
  }
  const space = captureLayoutSpace(scrollEl)
  // Borders and a horizontal scrollbar are outside the scrollport.
  const chrome = Math.max(0, (scrollEl.offsetHeight || 0) - (scrollEl.clientHeight || 0))
  const view = scrollEl.ownerDocument?.defaultView || globalThis
  const devicePixelsPerLayoutPx = space.zoom * (Number(view?.devicePixelRatio) || 1)
  return {
    viewH: clientLengthToLayout(scrollRect.height, space) - chrome,
    listH: clientLengthToLayout(listRect.height, space),
    reachable: target => (
      Math.ceil(target * devicePixelsPerLayoutPx - 1e-6) / devicePixelsPerLayoutPx
      + LAYOUT_UNIT_PX
    ),
  }
}

/** Spacer height needed so the latest user message can sit near the
 *  top of the viewport, with the PIN_OFFSET breathing room above it, or so a
 *  held reading anchor remains reachable through composer/content reflow.
 *
 *  Tail geometry is the defining invariant. Reservation exists before a
 *  downward gesture reaches the latest row, so scrollHeight cannot grow at the
 *  old physical bottom after momentum settles. Turn completion does not retire
 *  room. Content growth consumes the exact deficit and content collapse
 *  restores it.
 *
 *  Formula:
 *    max(0, viewH + (lastUserMsgTop − PIN_OFFSET) − listH
 *           + PIN_BOTTOM_ROOM).
 *
 *  The (− PIN_OFFSET) must match applyMode's PIN_USER_MSG target so
 *  the target is reachable. PIN_BOTTOM_ROOM is extra reservable room BELOW
 *  the pin, ON TOP of what's needed to reach it. It defaults to 0: the
 *  spacer reserves *exactly* enough for the message to sit at the top, so
 *  maxScrollTop == pinTarget (rounded up to the device pixel the browser
 *  scrolls to, measured on fractional layout boxes; see
 *  `_reservationMetrics`) and the row rests with its top flush to the
 *  viewport top — "just enough for the message to be on top", with no extra
 *  blank the reader can scroll into below the last content. (This restores
 *  the pre-cushion behavior; a >0 value re-adds breathing room if the exact
 *  end-of-scroll rest ever feels cramped.)
 *
 *  PIN_USER_MSG and a prepared question submission calculate that exact
 *  deficit against a larger, already observed same-width viewport so
 *  software-keyboard close cannot make the target unreachable for one paint.
 *  FOLLOW and ordinary anchors remain based on the active viewport.
 *
 *  A queued-submission hold also reserves its exact reachability deficit when
 *  that exceeds the latest-user room. Its stable row can precede the visible
 *  active assistant (which may split on steer). This is transient submission
 *  authority, not permission for ordinary/restored off-content anchors to add
 *  blank space. Content growth consumes the deficit; no ceiling is retained.
 *
 *  An answer from the owner-requests block keeps its place (`tailPlace`,
 *  answerPlaceFromScroll) the same way a sent message keeps its pin: whatever
 *  mode is active, the reply consumes the exact deficit.
 *
 *  The text on screen keeps its place the same way (`readPlace`,
 *  readPlaceFromScroll): what leaves below it leaves its room.
 *
 *  A question-submit anchor instead reserves only its exact reachability
 *  deficit. Viewport changes recompute that deficit and reapply the same
 *  anchor, so submission remains visually fixed until response activity.
 */
export function _computeSpacerH(
  scrollEl,
  listEl,
  lastUserMsgEl,
  mode = null,
  { pinViewportHeight = 0, tailPlace = null, readPlace = null } = {},
) {
  if (!scrollEl || !listEl) return 0
  const { viewH: activeViewH, listH, reachable } = _reservationMetrics(scrollEl, listEl)
  // A fresh mobile send dismisses the software keyboard. The browser can grow
  // the scroll box (and clamp scrollTop) one frame before ResizeObserver can
  // enlarge the dynamic spacer. While a pin owns the row, reserve against the
  // largest same-width viewport already observed so that imminent growth is
  // reachable before it happens. FOLLOW_BOTTOM and ordinary anchors keep using
  // the active box and therefore retain their responsive keyboard behavior.
  // The ceiling is a pixel-snapped observation: it applies only while it is
  // larger than the active box, never as a rounding of the same box.
  const questionSubmission = isQuestionSubmissionMode(mode)
  const ceiling = Number(pinViewportHeight) || 0
  const viewH = (mode?.kind === 'PIN_USER_MSG' || questionSubmission)
      && ceiling > scrollEl.clientHeight
    ? Math.max(activeViewH, ceiling)
    : activeViewH
  const holdsSubmission = questionSubmission || mode?.submissionLayoutHold === true
  const anchorEl = holdsSubmission ? _anchorEl(scrollEl, mode) : null
  const anchorTarget = anchorEl
    ? Math.max(0, _scrollTopOf(scrollEl, anchorEl) - mode.offset)
    : 0
  const anchorRoom = anchorEl
    ? Math.max(0, viewH + reachable(anchorTarget) - listH)
    : 0
  if (questionSubmission) return anchorRoom
  const reservedTop = _reservedTop(scrollEl, lastUserMsgEl, tailPlace, readPlace)
  const reservedRoom = reservedTop == null
    ? 0
    : Math.max(0, viewH + reachable(reservedTop) - listH + PIN_BOTTOM_ROOM)
  return Math.max(anchorRoom, reservedRoom)
}


/** The scrollTop the tail keeps reachable: the latest sent message at its pin,
 *  or the held tail place (an answer's, or the conversation's when the open
 *  questions stepped aside), which counts until a message follows it (the
 *  latest turn may start at either), or the text on screen where the view last
 *  settled. Null with none. */
function _reservedTop(scrollEl, lastUserMsgEl, tailPlace, readPlace) {
  const placeEl = _tailPlaceEl(scrollEl, tailPlace)
  const placeTop = placeEl ? _scrollTopOf(scrollEl, placeEl) : 0
  const placeCounts = placeEl && !(lastUserMsgEl && _scrollTopOf(scrollEl, lastUserMsgEl) > placeTop)
  const readTop = readPlaceTop(scrollEl, readPlace)
  if (!lastUserMsgEl && !placeCounts && readTop == null) return null
  return Math.max(
    readTop ?? 0,
    lastUserMsgEl ? Math.max(0, lastUserMsgEl.offsetTop - PIN_OFFSET) : 0,
    placeCounts ? Math.max(0, placeTop - tailPlace.offset) : 0,
  )
}


/** Keep the pin's reservation ceiling across a same-width keyboard resize.
 * Width changes and explicit pane commits establish a new layout, so they
 * reset rather than carrying portrait/pane geometry into the new frame. */
export function nextPinViewportHeight({
  previousHeight = 0,
  previousWidth = 0,
  currentHeight = 0,
  currentWidth = 0,
  committedResize = false,
} = {}) {
  if (!(Number.isFinite(currentHeight) && currentHeight > 0)) {
    return Number.isFinite(previousHeight) ? Math.max(0, previousHeight) : 0
  }
  const widthChanged = Number.isFinite(previousWidth)
    && previousWidth > 0
    && Number.isFinite(currentWidth)
    && currentWidth > 0
    && Math.abs(currentWidth - previousWidth) >= 1
  if (committedResize || widthChanged || !(previousHeight > 0)) {
    return currentHeight
  }
  return Math.max(previousHeight, currentHeight)
}
