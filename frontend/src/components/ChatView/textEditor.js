/** Text and selection operations shared by the Markdown composer and plain-text answer editors. */

// The Markdown composer loads on demand, so this module must not import the
// editor library: everything that edits the composer goes through these
// functions and works on a plain textarea until the editor arrives. The
// composer attaches itself to its content element under a realm-wide symbol,
// so a separately bundled copy of this module (the browser-test probe) finds
// the same editor without reaching into the editor library's internals.
const MARKDOWN_EDITOR = Symbol.for('mobius.composer.markdownEditor')

/**
 * Register a Markdown editor on its content element.
 * `editor.view` is the editor view; `editor.replaceSelection(text)` inserts
 * text as one undoable edit. Returns the matching detach function.
 */
export function attachMarkdownEditor(element, editor) {
  element[MARKDOWN_EDITOR] = editor
  return () => {
    if (element[MARKDOWN_EDITOR] === editor) delete element[MARKDOWN_EDITOR]
  }
}

function markdownEditor(element) {
  return element?.[MARKDOWN_EDITOR] ?? null
}

export function markdownEditorView(element) {
  return markdownEditor(element)?.view ?? null
}

export function editorText(element) {
  return markdownEditorView(element)?.state.doc.toString() ?? String(element?.value ?? '')
}

export function editorSelection(element) {
  const selection = markdownEditorView(element)?.state.selection.main
  return selection
    ? { start: selection.from, end: selection.to }
    : { start: element?.selectionStart, end: element?.selectionEnd }
}

export function selectEditorRange(element, anchor, head = anchor) {
  const view = markdownEditorView(element)
  if (view) {
    const limit = view.state.doc.length
    view.dispatch({ selection: {
      anchor: Math.max(0, Math.min(anchor, limit)),
      head: Math.max(0, Math.min(head, limit)),
    } })
    return true
  }
  if (typeof element?.setSelectionRange !== 'function') return false
  try { element.setSelectionRange(anchor, head); return true } catch { return false }
}

/** Keep converted Markdown paste and formatting shortcuts in the editor's undo history. */
export function replaceMarkdownSelection(element, text) {
  const editor = markdownEditor(element)
  if (!editor) return false
  editor.replaceSelection(String(text))
  return true
}
