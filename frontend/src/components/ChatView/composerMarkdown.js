/** Inline Markdown presentation: decorate source without changing the message or fetching its URLs. */
import { Decoration, ViewPlugin, WidgetType } from '@codemirror/view'
import { findClusterBreak } from '@codemirror/state'
import { LanguageSupport, ensureSyntaxTree, syntaxTree } from '@codemirror/language'
import { deleteMarkupBackward, insertNewlineContinueMarkupCommand, markdownLanguage } from '@codemirror/lang-markdown'

// The composer only reads the Markdown syntax tree. `markdown()` would also
// bundle HTML/CSS/JavaScript language support and tag autocompletion, none of
// which the composer shows: it has no completion UI, its paste handler links
// URLs itself, and embedded HTML is never presented. Using the language
// directly keeps those grammars out of the download.
export const composerMarkdownLanguage = new LanguageSupport(markdownLanguage)

/** A rendered list marker: the bullet for the item's depth (disc, circle,
 * square, as the transcript nests them) or the ordered marker as typed. */
class ListMarker extends WidgetType {
  constructor(label, ordered) {
    super()
    this.label = label
    this.ordered = ordered
  }
  eq(other) { return other.label === this.label && other.ordered === this.ordered }
  toDOM() {
    const span = document.createElement('span')
    span.className = `cm-md-list-marker${this.ordered ? ' cm-md-list-marker--ordered' : ''}`
    span.textContent = this.label
    // A bullet glyph is decoration; an ordered label is content screen readers announce.
    if (!this.ordered) span.setAttribute('aria-hidden', 'true')
    return span
  }
}
const BULLETS = ['•', '◦', '▪']

const inlineClasses = {
  StrongEmphasis: 'cm-md-strong', Emphasis: 'cm-md-emphasis',
  Strikethrough: 'cm-md-strike', InlineCode: 'cm-md-code',
  Link: 'cm-md-link', Autolink: 'cm-md-link',
}
const syntaxMarks = new Set(['EmphasisMark', 'StrikethroughMark', 'CodeMark', 'HeaderMark', 'QuoteMark', 'LinkMark'])

/**
 * Whether the owner is editing a construct, so its syntax shows as source.
 * Inline constructs (bold, code, links) render as soon as they close: a caret
 * resting on their boundary, where typing simply continues the sentence, keeps
 * them rendered; only a caret strictly inside or a selection crossing them
 * reveals the marks. Block constructs (headings, lists, quotes, fences) reveal
 * while the caret is anywhere on them, because a just-typed `#` or `-` is
 * already a complete block and hiding it would erase what was typed.
 */
export function markdownRangeIsActive(selection, from, to, focused, { inline = false } = {}) {
  if (!focused) return false
  return selection.ranges.some(range => {
    if (!inline) return range.from <= to && range.to >= from
    return range.empty ? range.from > from && range.from < to : range.from < to && range.to > from
  })
}

/**
 * The text an input method may be composing: the whitespace-delimited token
 * at the caret. Keyboards can claim a whole word, punctuation included, as
 * their composition region, and concealing characters inside it breaks their
 * replacement. CodeMirror does not expose the exact region, so use this bound.
 */
function compositionToken(state) {
  const caret = state.selection.main.head
  const line = state.doc.lineAt(caret)
  let start = caret - line.from
  let end = start
  while (start > 0 && !/\s/.test(line.text[start - 1])) start--
  while (end < line.text.length && !/\s/.test(line.text[end])) end++
  return { from: line.from + start, to: line.from + end }
}

const inlineConstructs = new Set([...Object.keys(inlineClasses), 'Escape'])

export function composerMarkdownDecorations(state, { focused = true, composing = false, from = 0, to = state.doc.length } = {}) {
  const ranges = []
  const doc = state.doc
  const token = composing ? compositionToken(state) : null
  const active = node => (token && token.from <= node.to && token.to >= node.from)
    || markdownRangeIsActive(state.selection, node.from, node.to, focused, { inline: inlineConstructs.has(node.name) })
  const mark = (node, className) => {
    if (node.to > node.from) ranges.push(Decoration.mark({ class: className }).range(node.from, node.to))
  }
  const hide = node => {
    // View-plugin replacements cannot cross line breaks. Keeping line structure
    // also keeps source navigation stable while a fence or heading is revealed.
    if (node.to > node.from && !doc.sliceString(node.from, node.to).includes('\n')) {
      ranges.push(Decoration.replace({}).range(node.from, node.to))
    }
  }
  const lineStyles = (first, last, style) => {
    const start = Math.max(first.from, from)
    const end = Math.min(last.to, to)
    if (start > end) return
    let line = doc.lineAt(start)
    for (;;) {
      ranges.push(Decoration.line({ class: style(line) }).range(line.from))
      if (line.to >= end || line.number === doc.lines) break
      line = doc.line(line.number + 1)
    }
  }
  /** A list item's marker renders as a fixed-width marker box with a hanging
   * indent: its indentation, marker and space become one widget and the line
   * is indented by nesting depth, so wrapped lines align with the item's text.
   * Typing in the item keeps it rendered, as in other editors; the source
   * returns only while the caret or a selection is inside the marker itself,
   * or, for a marker not yet followed by a space (a just-typed `-` that may
   * still become `-5`), while the caret is anywhere on the item. */
  const listMarker = node => {
    const line = doc.lineAt(node.from)
    const spaced = /[ \t]/.test(doc.sliceString(node.to, node.to + 1))
    const hanging = /^[ \t]*$/.test(doc.sliceString(line.from, node.from))
    const marker = { from: hanging ? line.from : node.from, to: spaced ? node.to + 1 : node.to }
    const revealed = spaced
      ? (token && token.from < marker.to && token.to > marker.from)
        || markdownRangeIsActive(state.selection, marker.from, marker.to, focused, { inline: true })
      : active(node.parent)
    if (revealed) return mark(node, 'cm-md-syntax')
    const list = node.parent.parent
    const ordered = list.name === 'OrderedList'
    const source = doc.sliceString(node.from, node.to)
    let depth = 0
    for (let parent = list.parent; parent; parent = parent.parent) {
      if (parent.name === 'BulletList' || parent.name === 'OrderedList') depth++
    }
    ranges.push(Decoration.replace({
      widget: new ListMarker(ordered ? source : BULLETS[depth % BULLETS.length], ordered),
    }).range(marker.from, marker.to))
    if (!hanging) return
    // Sibling markers share one width so a list's text starts in one column.
    let longest = source.length
    if (ordered) {
      for (let item = list.firstChild; item; item = item.nextSibling) {
        const itemMark = item.getChild('ListMark')
        if (itemMark) longest = Math.max(longest, itemMark.to - itemMark.from)
      }
    }
    const width = ordered ? `${(longest * 0.6 + 0.5).toFixed(2)}em` : '1.25em'
    ranges.push(Decoration.line({
      class: 'cm-md-list-line',
      attributes: { style: `--cm-md-list-depth: ${depth}; --cm-md-list-marker: ${width}` },
    }).range(line.from))
  }
  const lineStyle = (node, className) => lineStyles(doc.lineAt(node.from), doc.lineAt(node.to), () => className)
  const codeStyle = node => {
    const first = doc.lineAt(node.from)
    const last = doc.lineAt(node.to)
    const closingFence = node.lastChild
    // Keep fence rows in the editor so caret navigation can reveal the source.
    // Outside quotes/lists the hidden rows just provide space around the code.
    const preview = node.name === 'FencedCode' && node.parent?.name === 'Document' && !active(node)
    const bodyStart = first.number + Number(preview)
    const bodyEnd = last.number - Number(preview && closingFence?.name === 'CodeMark' && closingFence.from !== node.firstChild.from)
    lineStyles(first, last, line => {
      if (line.number < bodyStart || line.number > bodyEnd) return 'cm-md-code-fence'
      return `cm-md-code-line${line.number === bodyStart ? ' cm-md-code-start' : ''}${line.number === bodyEnd ? ' cm-md-code-end' : ''}`
    })
  }
  syntaxTree(state).iterate({ from, to, enter(ref) {
    const node = ref.node
    const name = node.name
    if (inlineClasses[name]) mark(node, inlineClasses[name])
    // A line over a lone `-` or `=` parses as a Setext heading, but in a draft
    // it is almost always a list being started: present only `#` headings.
    if (/^ATXHeading/.test(name)) lineStyle(node, `cm-md-heading cm-md-heading-${name.at(-1)}`)
    if (name === 'FencedCode' || name === 'CodeBlock') codeStyle(node)
    if (name === 'Blockquote') lineStyle(node, 'cm-md-quote')
    if (name === 'TaskMarker') mark(node, 'cm-md-task')
    if (syntaxMarks.has(name) && !(name === 'HeaderMark' && /^SetextHeading/.test(node.parent.name))) {
      if (active(node.parent)) mark(node, 'cm-md-syntax')
      else if (name === 'HeaderMark' && /^ATXHeading/.test(node.parent.name) && node.from === node.parent.from) {
        const separator = /^[\t ]*/.exec(doc.sliceString(node.to, doc.lineAt(node.to).to))[0]
        hide({ from: node.from, to: node.to + separator.length })
      } else hide(node)
    }
    if (name === 'ListMark') listMarker(node)
    // A backslash escape shows only its character, as the sent message will.
    if (name === 'Escape' && !active(node)) hide({ from: node.from, to: node.from + 1 })
    if (name === 'URL') {
      const parent = node.parent
      if (parent?.name === 'LinkReference') return
      const link = parent?.name === 'Link' || parent?.name === 'Autolink' ? parent : node
      if (link === node) {
        // A bare URL may stop before @, escapes, or an invalid port. Don't
        // style a recognized prefix of an address pointing somewhere else.
        if (/[\\@%\p{L}\p{N}]/u.test(doc.sliceString(node.to, node.to + 1))) return
        mark(node, 'cm-md-link')
      }
      // The label of `[address](address)` is a URL of the same link: hide only
      // the target, or nothing of the link would be left to see.
      const opener = node.prevSibling
      const isTarget = opener?.name === 'LinkMark' && doc.sliceString(opener.from, opener.to) === '('
      if (parent?.name === 'Link' && isTarget && !active(link)) hide(node)
    }
    if (name === 'LinkTitle' && node.parent?.name === 'Link' && !active(node.parent)) hide(node)
    if (name === 'CodeInfo' && !active(node.parent)) hide(node)
    // Images remain source text: drafts must never load remote resources or
    // conceal an image destination that the owner has not sent yet.
    if (name === 'Image') return false
  } })
  return Decoration.set(ranges, true)
}

export const composerMarkdown = ViewPlugin.fromClass(class {
  constructor(view) { this.decorations = this.build(view) }
  build(view) {
    this.builtComposing = view.composing
    return composerMarkdownDecorations(view.state, {
      focused: view.hasFocus, composing: view.composing,
      from: view.viewport.from, to: view.viewport.to,
    })
  }
  update(update) {
    if (update.docChanged || update.selectionSet || update.viewportChanged || update.focusChanged
      || syntaxTree(update.startState) !== syntaxTree(update.state)
      || update.view.composing !== this.builtComposing) {
      this.decorations = this.build(update.view)
    }
  }
  destroy() { clearTimeout(this.concealAfterComposition) }
}, {
  decorations: instance => instance.decorations,
  eventObservers: {
    // CodeMirror tells view plugins nothing when a composition ends, so a word
    // committed without a further keystroke would keep its token revealed.
    // Refresh once the editor's own end-of-composition flush window (a
    // microtask, an Android frame, or its 50ms cleanup) has passed; an empty
    // transaction earlier could discard the input method's pending DOM text.
    // Remove when ViewUpdate reports composition changes.
    compositionend(event, view) {
      clearTimeout(this.concealAfterComposition)
      this.concealAfterComposition = setTimeout(() => {
        if (this.builtComposing && !view.compositionStarted) view.dispatch({})
      }, 60)
    },
  },
})

function caretInListItem(state) {
  for (let node = syntaxTree(state).resolveInner(state.selection.main.head, -1); node; node = node.parent) {
    if (node.name === 'ListItem') return true
  }
  return false
}

// Always end the list on an empty item; CodeMirror's default would instead
// loosen a two-item list by inserting a blank line.
const continueMarkup = insertNewlineContinueMarkupCommand({ nonTightLists: false })

/** An empty last item of a top-level list ends the list with a blank line.
 * Removing only its marker would leave the next typed line directly under the
 * previous item, which Markdown reads as that item's continuation: the sent
 * message would show it inside the list. */
function endListAtEmptyLastItem({ state, dispatch }) {
  const range = state.selection.main
  if (state.selection.ranges.length > 1 || !range.empty) return false
  const line = state.doc.lineAt(range.head)
  if (line.number === 1 || !/^([-+*]|\d{1,9}[.)])([ \t]+\[[ xX]\])?[ \t]*$/.test(line.text)) return false
  let item = syntaxTree(state).resolveInner(line.from, 1)
  while (item && item.name !== 'ListItem') item = item.parent
  if (!item || item.nextSibling?.name === 'ListItem') return false
  dispatch(state.update({
    changes: { from: line.from, to: line.to, insert: state.lineBreak },
    selection: { anchor: line.from + state.lineBreak.length },
    scrollIntoView: true, userEvent: 'input',
  }))
  return true
}

const continueList = view => caretInListItem(view.state) && (endListAtEmptyLastItem(view) || continueMarkup(view))

const LIST_LINE = /^(\s*)([-+*]|(\d{1,9})([.)]))([ \t]+|$)/

function listItemNode(state, line) {
  let node = syntaxTree(state).resolveInner(line.from + (line.text.length - line.text.trimStart().length), 1)
  while (node && node.name !== 'ListItem') node = node.parent
  return node
}

/** Rewrite one list line's indentation and, for numbered items, its number. */
function relistLine(line, indent, number) {
  const match = LIST_LINE.exec(line.text)
  const marker = match[3] !== undefined && number !== undefined ? `${number}${match[4]}` : match[2]
  return { from: line.from, to: line.from + match[1].length + match[2].length, insert: `${indent}${marker}` }
}

/** Renumber the ordered lists that contain any of `positions` so their items
 * count up from the first item's number, as a new line in a list already
 * does. The returned changes apply to `state`. */
function renumberOrderedLists(state, positions) {
  const tree = ensureSyntaxTree(state, state.doc.length, 50)
  if (!tree) return []
  const lists = new Map()
  for (const pos of positions) {
    for (let node = tree.resolveInner(pos, 1); node; node = node.parent) {
      if (node.name === 'OrderedList') lists.set(node.from, node)
    }
  }
  const changes = []
  for (const list of lists.values()) {
    let number = null
    for (let item = list.firstChild; item; item = item.nextSibling) {
      const mark = item.name === 'ListItem' && item.getChild('ListMark')
      const match = mark && /^(\d+)([.)])$/.exec(state.sliceDoc(mark.from, mark.to))
      if (!match) continue
      number = number === null ? Number(match[1]) : number + 1
      if (Number(match[1]) !== number) changes.push({ from: mark.from, to: mark.to, insert: `${number}${match[2]}` })
    }
  }
  return changes
}

/** Tab nests the caret's list item, with its own nested items, under the item
 * above it; Shift+Tab moves it out one level. Numbered lists the item leaves
 * or joins are renumbered. Inside a list item Tab is always claimed, even when
 * the item cannot move (the first item, or already top level), so it never
 * jumps focus mid-list; outside lists both decline and Tab keeps moving focus. */
function shiftListItem(outdent) {
  return ({ state, dispatch }) => {
    if (!caretInListItem(state) || state.selection.ranges.length > 1) return false
    const line = state.doc.lineAt(state.selection.main.head)
    const item = listItemNode(state, line)
    if (!item || !LIST_LINE.test(line.text)) return true
    let change = null
    if (outdent) {
      const parentItem = item.parent?.parent
      if (parentItem?.name === 'ListItem') {
        const parentLine = state.doc.lineAt(parentItem.from)
        const parent = LIST_LINE.exec(parentLine.text)
        change = relistLine(line, parent[1], parent[3] !== undefined ? Number(parent[3]) + 1 : undefined)
      }
    } else {
      const previous = item.prevSibling
      if (previous?.name === 'ListItem') {
        const previousLine = state.doc.lineAt(previous.from)
        const above = LIST_LINE.exec(previousLine.text)
        // Markdown nests an item at its parent's content column.
        const column = above[1].length + above[2].length + Math.max(1, above[5].length)
        const children = previous.getChild('BulletList') || previous.getChild('OrderedList')
        const lastChild = children?.lastChild
        const lastNumber = lastChild?.name === 'ListItem'
          ? Number(LIST_LINE.exec(state.doc.lineAt(lastChild.from).text)?.[3])
          : NaN
        change = relistLine(line, ' '.repeat(column), Number.isFinite(lastNumber) ? lastNumber + 1 : 1)
      }
    }
    if (!change) return true
    // The item's own continuation lines and nested items move with it.
    const shift = change.insert.length - (change.to - change.from)
      - (LIST_LINE.exec(change.insert)[2].length - LIST_LINE.exec(line.text)[2].length)
    const changes = [change]
    const last = state.doc.lineAt(item.to).number
    for (let number = line.number + 1; number <= last; number++) {
      const below = state.doc.line(number)
      const indent = /^[ \t]*/.exec(below.text)[0].length
      if (indent === below.text.length) continue
      if (shift > 0) changes.push({ from: below.from, insert: ' '.repeat(shift) })
      else if (shift < 0) changes.push({ from: below.from, to: below.from + Math.min(-shift, indent) })
    }
    // Outdenting turns the item's later siblings into its own nested list,
    // which starts again at 1.
    const siblingMark = outdent && item.parent.name === 'OrderedList' && item.nextSibling?.getChild('ListMark')
    const siblingNumber = siblingMark && /^\d+([.)])$/.exec(state.sliceDoc(siblingMark.from, siblingMark.to))
    if (siblingNumber) changes.push({ from: siblingMark.from, to: siblingMark.to, insert: `1${siblingNumber[1]}` })
    const moved = state.changes(changes)
    const next = state.update({ changes: moved }).state
    const touched = [moved.mapPos(line.from, 1)]
    if (item.nextSibling) touched.push(moved.mapPos(item.nextSibling.from, 1))
    const renumbered = moved.compose(next.changes(renumberOrderedLists(next, touched)))
    dispatch(state.update({
      changes: renumbered,
      selection: { anchor: Math.max(renumbered.mapPos(line.from, -1), renumbered.mapPos(state.selection.main.head, 1)) },
      userEvent: 'input',
    }))
    return true
  }
}

/** The extent of hidden Markdown syntax (a concealed `**`, a link's target)
 * that touches `pos` on the side being deleted, or null. */
function hiddenSyntaxAt(state, pos, forward) {
  const line = state.doc.lineAt(pos)
  let edge = pos
  for (let moved = true; moved;) {
    moved = false
    composerMarkdownDecorations(state, { from: line.from, to: line.to }).between(line.from, line.to, (from, to, value) => {
      if (from === to || value.spec.class || value.spec.widget || value.spec.attributes) return
      if (forward ? from === edge : to === edge) {
        edge = forward ? to : from
        moved = true
      }
    })
  }
  return edge === pos ? null : edge
}

/** The outermost inline construct around `from`..`to` whose only visible
 * text is that range, or null. Hidden syntax of neighbouring constructs is
 * never counted, so removing it cannot reach into them. */
function emptiedConstruct(state, from, to) {
  const line = state.doc.lineAt(from)
  const hidden = []
  composerMarkdownDecorations(state, { from: line.from, to: line.to }).between(line.from, line.to, (start, end, value) => {
    if (start < end && !value.spec.class && !value.spec.widget && !value.spec.attributes) hidden.push([start, end])
  })
  const hiddenWithin = (start, end) => hidden.reduce(
    (total, [a, b]) => total + Math.max(0, Math.min(b, end) - Math.max(a, start)), 0,
  )
  let whole = null
  for (let node = syntaxTree(state).resolveInner(from, 1); node; node = node.parent) {
    if (node.from > from || node.to < to) continue
    if (!inlineConstructs.has(node.name)) {
      if (whole || node.name === 'Paragraph' || /Heading|ListItem|Blockquote|Document/.test(node.name)) break
      continue
    }
    if (hiddenWithin(node.from, node.to) + (to - from) !== node.to - node.from) break
    whole = { from: node.from, to: node.to }
  }
  return whole
}

/** Backspace and Delete next to rendered formatting remove the neighbouring
 * visible character, never a concealed mark: deleting one hidden `*` of a
 * just-closed `**bold**` would silently turn it into italics. Removing the
 * construct's last visible character removes its marks with it, as familiar
 * editors drop the formatting, rather than leaving bare `****` behind. An
 * escaped character goes with its hidden backslash, so none is exposed. */
function deleteVisibleCharacter(forward) {
  return ({ state, dispatch }) => {
    const range = state.selection.main
    if (state.selection.ranges.length > 1 || !range.empty) return false
    const hiddenEdge = hiddenSyntaxAt(state, range.head, forward)
    // An escaped character's hidden backslash sits before it, not beside the
    // caret, so a deletion that only reaches the character still checks below.
    const edge = hiddenEdge ?? range.head
    const line = state.doc.lineAt(edge)
    let from, to
    if (forward) {
      if (edge >= state.doc.length) return hiddenEdge !== null
      from = edge
      to = edge === line.to ? edge + 1 : line.from + findClusterBreak(line.text, edge - line.from, true)
    } else {
      if (edge <= 0) return hiddenEdge !== null
      to = edge
      from = edge === line.from ? edge - 1 : line.from + findClusterBreak(line.text, edge - line.from, false)
    }
    // When the character is all that is visible of its construct (and of any
    // construct wrapping only it), remove that construct whole.
    const whole = emptiedConstruct(state, from, to)
    if (whole) ({ from, to } = whole)
    else if (hiddenEdge === null) return false
    const removed = to - from
    dispatch(state.update({
      changes: { from, to },
      selection: { anchor: whole ? from : forward ? range.head : range.head - removed },
      userEvent: forward ? 'delete.forward' : 'delete.backward',
    }))
    return true
  }
}

/** Editing as in familiar editors. A new line inside a list item starts the
 * next item with the same marker (numbers increment, later items renumber,
 * nesting is kept); on an empty item it removes the marker instead,
 * outdenting a nested item or ending the list. Backspace right after a marker
 * removes that marker, and Backspace or Delete beside rendered formatting
 * removes a visible character rather than a hidden mark. Tab nests an item
 * under the one above it and Shift+Tab moves it out a level. Otherwise these
 * return false, so a new line outside a list stays a plain newline. Enter
 * itself sends on desktop (ChatInputBar claims it first), so there the new
 * line comes from Shift+Enter; on touch, Enter is the new line. */
const deleteBackward = deleteVisibleCharacter(false)
export const composerEditingKeymap = [
  { key: 'Enter', shift: continueList, run: continueList },
  { key: 'Backspace', run: view => (caretInListItem(view.state) && deleteMarkupBackward(view)) || deleteBackward(view) },
  { key: 'Delete', run: deleteVisibleCharacter(true) },
  { key: 'Tab', run: shiftListItem(false), shift: shiftListItem(true) },
]
