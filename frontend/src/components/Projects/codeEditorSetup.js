/* CodeMirror setup for the Projects editor, loaded on demand the first time a
   file is edited so the shell never pays for the editor up front. Token colors
   come from the same --syn-* theme variables as the read view, so reading and
   editing a file look alike in light and dark mode. */
import { EditorState, Compartment, Transaction } from '@codemirror/state'
import {
  EditorView, keymap, lineNumbers, highlightActiveLine, highlightActiveLineGutter,
  drawSelection, highlightSpecialChars, rectangularSelection, crosshairCursor,
} from '@codemirror/view'
import { defaultKeymap, history, historyKeymap, indentWithTab } from '@codemirror/commands'
import { searchKeymap, highlightSelectionMatches } from '@codemirror/search'
import { closeBrackets, closeBracketsKeymap } from '@codemirror/autocomplete'
import {
  HighlightStyle, syntaxHighlighting, bracketMatching, indentOnInput, foldGutter, foldKeymap,
  indentUnit,
} from '@codemirror/language'
import { tags as t } from '@lezer/highlight'
import { lineEdits } from '../../lib/textMerge.js'
import { exactLines, lineBreakOf, toEditorText, toFileText } from '../../lib/lineBreaks.js'
import { peerCursors, showPeers } from './peerCursors.js'

const syntax = HighlightStyle.define([
  { tag: [t.keyword, t.operatorKeyword, t.modifier, t.controlKeyword, t.definitionKeyword, t.moduleKeyword, t.bool, t.null, t.self], color: 'var(--syn-keyword)' },
  { tag: [t.string, t.special(t.string), t.regexp, t.inserted], color: 'var(--syn-string)' },
  { tag: [t.function(t.variableName), t.function(t.propertyName), t.heading], color: 'var(--syn-function)' },
  { tag: [t.className, t.typeName, t.namespace, t.standard(t.variableName)], color: 'var(--syn-type)' },
  { tag: [t.number, t.integer, t.float, t.atom, t.unit, t.color, t.url, t.link], color: 'var(--syn-number)' },
  { tag: [t.tagName, t.deleted, t.special(t.variableName)], color: 'var(--syn-tag)' },
  { tag: [t.attributeName], color: 'var(--syn-attr)' },
  { tag: [t.propertyName, t.labelName], color: 'var(--syn-property)' },
  { tag: [t.comment, t.lineComment, t.blockComment, t.docComment, t.meta, t.quote], color: 'var(--syn-comment)', fontStyle: 'italic' },
  { tag: t.emphasis, fontStyle: 'italic' },
  { tag: t.strong, fontWeight: '700' },
  { tag: t.invalid, color: 'var(--danger, #e5484d)' },
])

const theme = EditorView.theme({
  '&': { height: '100%', color: 'var(--text)', backgroundColor: 'var(--bg)', fontSize: '13px' },
  '&.cm-focused': { outline: 'none' },
  '.cm-scroller': { fontFamily: 'var(--mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace)', lineHeight: '1.6', fontVariantLigatures: 'none' },
  '.cm-content': { padding: '12px 0', caretColor: 'var(--accent)' },
  '.cm-line': { padding: '0 16px 0 6px' },
  '.cm-cursor, .cm-dropCursor': { borderLeftColor: 'var(--accent)', borderLeftWidth: '2px' },
  '&.cm-focused .cm-selectionBackground, .cm-selectionBackground, .cm-content ::selection': {
    backgroundColor: 'color-mix(in srgb, var(--accent) 28%, transparent)',
  },
  '.cm-activeLine': { backgroundColor: 'color-mix(in srgb, var(--text) 4%, transparent)' },
  '.cm-gutters': { color: 'var(--muted)', backgroundColor: 'var(--bg)', border: 'none', borderRight: '1px solid var(--border-light)' },
  '.cm-lineNumbers .cm-gutterElement': { padding: '0 10px 0 14px', minWidth: '36px' },
  '.cm-activeLineGutter': { color: 'var(--text)', backgroundColor: 'transparent' },
  '.cm-foldGutter .cm-gutterElement': { padding: '0 4px', cursor: 'pointer' },
  '.cm-matchingBracket, &.cm-focused .cm-matchingBracket': {
    backgroundColor: 'color-mix(in srgb, var(--accent) 22%, transparent)', outline: '1px solid color-mix(in srgb, var(--accent) 50%, transparent)',
  },
  '.cm-selectionMatch': { backgroundColor: 'color-mix(in srgb, var(--accent) 14%, transparent)' },
  '.cm-searchMatch': { backgroundColor: 'color-mix(in srgb, var(--syn-type) 30%, transparent)' },
  '.cm-searchMatch.cm-searchMatch-selected': { backgroundColor: 'color-mix(in srgb, var(--syn-type) 55%, transparent)' },
  '.cm-panels': { color: 'var(--text)', backgroundColor: 'var(--surface)' },
  '.cm-panels.cm-panels-bottom': { borderTop: '1px solid var(--border-light)' },
  '.cm-panel.cm-search': { padding: '6px 10px', fontFamily: 'inherit' },
  '.cm-panel.cm-search input, .cm-panel.cm-search button': { font: 'inherit', fontSize: '12px' },
  '.cm-textfield': { color: 'var(--text)', backgroundColor: 'var(--bg)', border: '1px solid var(--border)', borderRadius: '5px' },
  '.cm-button': { color: 'var(--text)', backgroundImage: 'none', backgroundColor: 'var(--bg)', border: '1px solid var(--border)', borderRadius: '5px' },
})

/**
 * Mount an editor into `parent`. Returns a small handle the React wrapper uses
 * to keep the document in step with outside changes and to switch language.
 * `languageFor(ext)` resolves a file extension's language support
 * (codeEditorLanguages.js).
 */
export function createCodeEditor({ parent, doc, ext, label, spellCheck, wrap = false, onChange, onSave, onUpdate, languageFor, lineBreak = 'lf' }) {
  const language = new Compartment()
  // Long lines wrap (CodeEditor.jsx decides when); the choice outlives a
  // fresh start from new text, which builds a new state.
  const wrapping = new Compartment()
  let wrapped = wrap
  const wrapExtension = () => wrapping.of(wrapped ? EditorView.lineWrapping : [])
  // Co-editing adds CodeMirror's collaboration extension here (liveDocument.js).
  const live = new Compartment()
  let applyingOutside = false
  let currentExt = ext
  // The file's line breaks (lineBreaks.js): the editor holds "\n" lines and
  // hands text back in the file's own style; a mixed file is held exactly.
  let style = lineBreak
  const separator = () => (exactLines(style) ? [EditorState.lineSeparator.of('\n')] : [])
  const emit = text => onChange?.(toFileText(text, style))
  const extensions = [
    lineNumbers(), highlightActiveLineGutter(), foldGutter(), highlightSpecialChars(),
    history(), drawSelection(), EditorState.allowMultipleSelections.of(true),
    indentOnInput(), bracketMatching(), closeBrackets(), rectangularSelection(), crosshairCursor(),
    highlightActiveLine(), highlightSelectionMatches(), indentUnit.of('  '), EditorState.tabSize.of(2),
    syntaxHighlighting(syntax), theme, language.of([]),
    keymap.of([
      { key: 'Mod-s', preventDefault: true, run: () => { onSave?.(); return true } },
      ...closeBracketsKeymap, ...defaultKeymap, ...searchKeymap, ...historyKeymap, ...foldKeymap, indentWithTab,
    ]),
    EditorView.contentAttributes.of({ 'aria-label': label, spellcheck: spellCheck ? 'true' : 'false', autocapitalize: 'off', autocorrect: 'off' }),
    EditorView.updateListener.of(update => {
      if (update.docChanged && !applyingOutside) emit(update.state.doc.toString())
      if (update.transactions.length) onUpdate?.(update)
    }),
    live.of([]),
    peerCursors,
  ]
  const stateFor = (text, more = {}) => EditorState.create({ doc: toEditorText(text, style), extensions: [...extensions, wrapExtension(), separator()], ...more })
  const view = new EditorView({ parent, state: stateFor(doc) })
  // CodeMirror reads a selection the browser made itself (touch handles, the
  // context menu's Select all, assistive technology) only when the browser's
  // selectionchange event arrives, a task later, and an update dispatched in
  // between drops that pending read and puts the old selection back. Before
  // applying someone else's edit or cursor, read it the way that event would
  // (CodeMirror's DOM observer; no public API does this).
  const readInput = () => view.observer?.flush?.()
  const setLanguage = async nextExt => {
    currentExt = nextExt
    const support = await languageFor(nextExt)
    if (!view.dom.isConnected) return
    view.dispatch({ effects: language.reconfigure(support) })
  }
  void setLanguage(ext)
  return {
    view,
    setLanguage,
    setWrap(next) {
      if (next === wrapped) return
      wrapped = next
      view.dispatch({ effects: wrapping.reconfigure(next ? EditorView.lineWrapping : []) })
    },
    // Replace the text when it changed outside the editor (reload, merge,
    // another tab), without echoing the change back as an edit.
    setDoc(next) {
      const nextStyle = lineBreakOf(next)
      if (exactLines(nextStyle) !== exactLines(style)) {
        // From one line-break style to a mixed one, or back: the editor
        // splits lines differently, so it starts again from the text.
        style = nextStyle
        const anchor = Math.min(view.state.selection.main.head, next.length)
        applyingOutside = true
        try { view.setState(stateFor(next, { selection: { anchor } })) } finally { applyingOutside = false }
        void setLanguage(currentExt)
        return
      }
      style = nextStyle
      next = toEditorText(next, style)
      readInput()
      const current = view.state.doc.toString()
      if (next === current) return
      applyingOutside = true
      // Only the lines that differ change, so the caret and selection stay
      // where they were when someone else's edit arrives.
      try {
        view.dispatch({ changes: lineEdits(current, next), annotations: Transaction.addToHistory.of(false) })
      } finally { applyingOutside = false }
    },
    // The host interface liveDocument.js drives.
    lineBreak: () => style,
    liveHost: {
      state: () => view.state,
      dispatch: spec => view.dispatch(spec),
      enable: extension => view.dispatch({ effects: live.reconfigure(extension) }),
      showPeers: peers => { readInput(); showPeers(view, peers) },
      readInput,
      // The session's style: true when the editor must start again from
      // the session's text (it splits lines differently).
      lineBreakChanges(next) {
        if (!next) return false
        const differs = exactLines(next) !== exactLines(style)
        if (!differs) style = next
        return differs
      },
      replace(text, extension, nextStyle) {
        if (nextStyle) style = nextStyle
        const anchor = Math.min(view.state.selection.main.head, text.length)
        view.setState(EditorState.create({ doc: text, extensions: [...extensions, wrapExtension(), separator()], selection: { anchor } }))
        emit(text)
        view.dispatch({ effects: live.reconfigure(extension) })
        void setLanguage(currentExt)
      },
    },
    destroy() { view.destroy() },
  }
}
