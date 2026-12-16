/* A file's line breaks, kept as they are. CodeMirror (and a textarea) holds
   lines joined by "\n"; a file that uses one style
   (Windows "\r\n", old Mac "\r", or "\n") is shown that way and written back
   in its own style. A file mixing styles is never normalized: its editor
   splits lines at "\n" only and keeps every "\r" exactly where it was. */

const BREAKS = { lf: '\n', crlf: '\r\n', cr: '\r' }

/** 'lf' | 'crlf' | 'cr' | 'mixed' (text without line breaks counts as lf). */
export function lineBreakOf(text) {
  let crlf = 0, cr = 0, lf = 0
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i)
    if (code === 13) {
      if (text.charCodeAt(i + 1) === 10) { crlf++; i++ } else cr++
    } else if (code === 10) lf++
  }
  const styles = [crlf && 'crlf', cr && 'cr', lf && 'lf'].filter(Boolean)
  return styles.length > 1 ? 'mixed' : (styles[0] || 'lf')
}

/** The editor's form of a file's text. */
export function toEditorText(text, style) {
  if (style === 'crlf') return text.replace(/\r\n/g, '\n')
  if (style === 'cr') return text.replace(/\r/g, '\n')
  return text
}

/** The file's form of the editor's text, in the file's own style. */
export function toFileText(text, style) {
  return style === 'crlf' || style === 'cr' ? text.replace(/\n/g, BREAKS[style]) : text
}

/** Whether CodeMirror must split lines at "\n" only (keeping "\r" as text). */
export function exactLines(style) { return style === 'mixed' }
