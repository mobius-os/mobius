/** Controlled Markdown editor; the source stays plain Markdown while its presentation follows the caret. */
import { useLayoutEffect, useRef } from 'react'
import { Annotation, EditorState, Prec, Compartment, Transaction } from '@codemirror/state'
import { EditorView, keymap, placeholder } from '@codemirror/view'
import { defaultKeymap, history, historyKeymap, isolateHistory } from '@codemirror/commands'
import { composerEditingKeymap, composerMarkdown, composerMarkdownLanguage } from './composerMarkdown.js'
import { syncComposerTallState } from './composerTextareaSizing.js'
import { attachMarkdownEditor } from './textEditor.js'
import './MarkdownComposer.css'

// Marks a value set from outside (send, history, restored draft, voice) so
// it is not reported back as typing.
const controlledValue = Annotation.define()

/**
 * Scroll only the editor's own scroller so the caret is visible.
 *
 * CodeMirror reveals the caret for typing, but a value or caret placed from
 * outside (a restored draft on return to a chat, a sent message cleared, a
 * caret moved to the end) and a box that shrinks under it (the keyboard
 * opening halves the room) leave the scroller where it was: the box showed
 * the top of a long draft while the caret sat below its fold. Its own
 * scrollIntoView effect would also scroll the shell's fixed layers, so only
 * the editor scroller moves here.
 */
export function revealComposerCaret(view, isWanted) {
  if (!view || view.destroyed) return
  view.requestMeasure({
    key: 'composer-reveal-caret',
    read(editor) {
      // This measure is deferred, and reveals share one key so only the last
      // is pending. A resize queues one while the caret is being followed, but
      // the reader can scroll away before it runs; re-check that intent here,
      // at write time, so a stale reveal never overrides a fresh reader scroll.
      if (isWanted && !isWanted()) return null
      const scroller = editor.scrollDOM
      if (!scroller.clientHeight) return null
      const head = editor.state.selection.main.head
      return {
        atEnd: head === editor.state.doc.length,
        caret: editor.coordsAtPos(head),
        box: scroller.getBoundingClientRect(),
        top: scroller.scrollTop,
        // The content's own padding stays visible below the last line.
        pad: parseFloat(getComputedStyle(editor.contentDOM).paddingBottom) || 0,
      }
    },
    write(measured, editor) {
      if (!measured) return
      const scroller = editor.scrollDOM
      const { atEnd, caret, box, top, pad } = measured
      // The final line may still have estimated coordinates while CodeMirror
      // measures a newly mounted or replaced long document. The scroller's
      // actual extent is authoritative for a caret at the end.
      if (atEnd) { scroller.scrollTop = scroller.scrollHeight; return }
      if (!caret) {
        return
      }
      if (caret.bottom + pad > box.bottom) scroller.scrollTop = top + caret.bottom + pad - box.bottom
      else if (caret.top < box.top) scroller.scrollTop = top - (box.top - caret.top)
    },
  })
}

// `initialSelection` and `takeFocus` let the plain textarea that stands in
// while this editor loads hand over its caret and focus (ComposerEditor.jsx).
export default function MarkdownComposer({ inputRef, value, onChange, onInputIntent, onKeyDown, onKeyUp,
  onPaste, onFocus, onBlur, spellCheck, initialSelection, takeFocus, ...attributes }) {
  const hostRef = useRef(null)
  const viewRef = useRef(null)
  const attributesRef = useRef(new Compartment())
  const historyRef = useRef(new Compartment())
  const followCaretRef = useRef(true)
  const props = useRef(null)
  props.current = { value, onChange, onInputIntent, onKeyDown, onKeyUp, onPaste, onFocus, onBlur }
  const makeAttributes = () => ({
    class: 'chat__editor-content', role: 'textbox', 'aria-multiline': 'true',
    'aria-label': 'Message Möbius…', spellcheck: String(spellCheck), autocapitalize: 'sentences',
    ...Object.fromEntries(Object.entries(attributes).filter(([name, val]) => name.startsWith('aria-') && val != null)),
    ...(attributes.role ? { role: attributes.role } : {}),
  })
  const contentAttributes = JSON.stringify(makeAttributes())

  useLayoutEffect(() => {
    const handlers = {}
    for (const [name, prop] of Object.entries({ keydown: 'onKeyDown', keyup: 'onKeyUp', paste: 'onPaste', focus: 'onFocus', blur: 'onBlur' })) {
      handlers[name] = event => {
        props.current[prop]?.(event)
        return event.defaultPrevented
      }
    }
    const extensions = [
      composerMarkdownLanguage,
      historyRef.current.of(history()), keymap.of([...composerEditingKeymap, ...historyKeymap, ...defaultKeymap]),
      EditorView.lineWrapping, placeholder('Message Möbius…'), composerMarkdown,
      Prec.highest(EditorView.domEventHandlers(handlers)),
      attributesRef.current.of(EditorView.contentAttributes.of(JSON.parse(contentAttributes))),
    ]
    const initial = props.current.value
    const clamp = position => Math.max(0, Math.min(Number.isInteger(position) ? position : initial.length, initial.length))
    const selection = initialSelection
      ? { anchor: clamp(initialSelection.anchor), head: clamp(initialSelection.head) }
      : { anchor: initial.length }
    const view = new EditorView({
      state: EditorState.create({ doc: initial, selection, extensions }),
      parent: hostRef.current,
      dispatchTransactions(transactions, editor) {
        // Paste/formatting/undo can be editor transactions without a DOM input
        // event. Renew follow-bottom before their layout reaches the footer.
        if (transactions.some(transaction => transaction.docChanged && !transaction.annotation(controlledValue))) {
          // Commit the controlled draft (including the voice baseline) before
          // handing scroll ownership over, and before the editor's DOM grows.
          props.current.onChange?.(transactions.at(-1).state.doc.toString())
          props.current.onInputIntent?.({ type: 'input', target: editor.contentDOM })
        }
        editor.update(transactions)
        // Editing or moving the caret means the owner is working at it again.
        // A value or caret set from outside carries no user event and no
        // scroll request of its own, so reveal it here.
        if (transactions.some(transaction => transaction.selection || transaction.docChanged)) {
          followCaretRef.current = true
          if (transactions.some(transaction => (transaction.selection || transaction.docChanged)
              && !transaction.scrollIntoView && !transaction.annotation(Transaction.userEvent))) {
            revealComposerCaret(editor)
          }
        }
        if (typeof ResizeObserver === 'undefined') {
          editor.requestMeasure({
            read: () => editor.dom.offsetHeight,
            write: height => syncComposerTallState(editor.contentDOM, height),
          })
        }
      },
    })
    viewRef.current = view
    inputRef.current = view.contentDOM
    const detach = attachMarkdownEditor(view.contentDOM, {
      view,
      replaceSelection: text => view.dispatch({
        ...view.state.replaceSelection(text),
        annotations: isolateHistory.of('full'),
        userEvent: 'input.paste',
        scrollIntoView: true,
      }),
    })
    if (takeFocus) view.focus()
    // A remount (returning to this chat) starts at the end of the draft; show
    // that end rather than the top of a long draft. An editor taking over from
    // the stand-in textarea starts at the caret handed over instead; reveal
    // and follow that the same way: CodeMirror keeps the selection's line
    // rendered wherever it sits, and the content observer below re-reveals it
    // as estimated line heights settle.
    followCaretRef.current = true
    revealComposerCaret(view)
    // The keyboard opening or closing, an attachment, or a split pane resizes
    // the box under the caret. Keep the caret in view when the owner was at
    // it; a scroll they made away from it, up or down, to read is respected.
    let boxHeight = view.scrollDOM.clientHeight
    let lastScrollTop = view.scrollDOM.scrollTop
    // Keep following only while the caret is in view. Reading its coordinates
    // makes CodeMirror run its pending measurements first, among them a reveal
    // queued before the reader's scroll; stop following before that read, or
    // the reveal undoes the very scroll being checked.
    const followWhileCaretVisible = () => {
      followCaretRef.current = false
      const caret = view.coordsAtPos(view.state.selection.main.head)
      if (!caret) return
      const box = view.scrollDOM.getBoundingClientRect()
      followCaretRef.current = caret.bottom <= box.bottom + 1 && caret.top >= box.top - 1
    }
    const onScroll = event => {
      const scroller = view.scrollDOM
      if (event.target !== scroller) return
      // Resize can move the viewport without reader input, but a reader scroll
      // and a resize can land in the same frame. A resize only clamps the
      // scroller up as the box grows and never moves it on its own while the
      // box shrinks, so treat any move past the 1px tolerance as the reader's
      // whether they scrolled up to earlier text or down past the caret. The
      // caret-visibility check below then keeps following only when it holds.
      if (scroller.clientHeight === boxHeight || Math.abs(scroller.scrollTop - lastScrollTop) > 1) {
        followWhileCaretVisible()
      }
      lastScrollTop = scroller.scrollTop
    }
    // Capture on the editor's root so this runs before CodeMirror's own scroll
    // listener on the scroller, which measures at once and so would run a
    // pending reveal before this scroll is seen.
    view.dom.addEventListener('scroll', onScroll, { capture: true, passive: true })
    const observer = typeof ResizeObserver === 'undefined' ? null
      : new ResizeObserver(() => {
        syncComposerTallState(view.contentDOM, view.dom.offsetHeight)
        const height = view.scrollDOM.clientHeight
        // ResizeObserver may run before the queued scroll event. Check the
        // position here as well so a deliberate same-frame scroll in either
        // direction wins; a grow that merely clamps the scroller leaves the
        // caret in view, so that guard keeps the follow.
        if (followCaretRef.current && Math.abs(view.scrollDOM.scrollTop - lastScrollTop) > 1) {
          followWhileCaretVisible()
        }
        if (height === boxHeight && !followCaretRef.current) return
        boxHeight = height
        if (followCaretRef.current) revealComposerCaret(view, () => followCaretRef.current)
      })
    observer?.observe(view.dom)
    // CodeMirror can refine a long document's estimated height after the
    // initial reveal. Follow its measured content size, not a retry timer.
    observer?.observe(view.contentDOM)
    return () => {
      view.dom.removeEventListener('scroll', onScroll, { capture: true })
      observer?.disconnect()
      detach()
      if (inputRef.current === view.contentDOM) inputRef.current = null
      viewRef.current = null
      view.destroy()
    }
    // The editor lives as long as this chat. Current callbacks come through props.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inputRef])

  useLayoutEffect(() => {
    const view = viewRef.current
    if (!view || view.state.doc.toString() === value) return
    // A send, history entry, restored draft, or voice replacement is a new
    // editing context. Old undo entries must never resurrect a sent message,
    // so the edit lands with undo history switched off and then a fresh one.
    // It must be an ordinary transaction, never EditorView.setState: Android
    // Chrome types through an EditContext that only transactions keep in
    // sync, and after setState every keystroke targets the old text and is
    // dropped until the box is refocused.
    view.dispatch({
      changes: { from: 0, to: view.state.doc.length, insert: value },
      selection: { anchor: value.length },
      effects: historyRef.current.reconfigure([]),
      annotations: controlledValue.of(true),
    })
    view.dispatch({ effects: historyRef.current.reconfigure(history()), annotations: controlledValue.of(true) })
    // An Android keyboard usually still has the last word open (composing)
    // when Send is tapped. The replacement does not end that composition, so
    // the next word is merged into stale positions. Reattaching the
    // EditContext ends it, as refocusing would, without hiding the keyboard.
    const context = view.contentDOM.editContext
    if (context && view.compositionStarted) {
      view.contentDOM.editContext = null
      view.contentDOM.editContext = context
    }
  }, [value])

  useLayoutEffect(() => {
    viewRef.current?.dispatch({ effects: attributesRef.current.reconfigure(EditorView.contentAttributes.of(JSON.parse(contentAttributes))) })
  }, [contentAttributes])

  return <div ref={hostRef} className="chat__input chat__markdown-input" spellCheck={spellCheck} />
}
