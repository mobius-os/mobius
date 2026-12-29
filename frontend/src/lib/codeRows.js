/* Turns highlighted code into one element per line, so each line can carry its
   number, wrap under itself and be pointed at. */

/** Where line `line` (from 1) sits in `text`, as [start, end] with its line
 *  break, so that an empty line still has a place; null past the end. */
export function lineOffsets(text, line) {
  let start = 0
  for (let number = 1; number < line; number += 1) {
    start = text.indexOf('\n', start) + 1
    if (!start) return null
  }
  if (start >= text.length) return null
  const end = text.indexOf('\n', start)
  return [start, end < 0 ? text.length : end + 1]
}

/** `html` is escaped or highlight.js output: text and balanced <span>s only.
 *  A span crossing a line break is closed there and reopened on the next.
 *  `--indent` is how far in a line starts, for wrapping it under itself. */
export function codeRowsHtml(html) {
  const open = []
  return html.split('\n').map((line, index) => {
    const before = open.join('')
    for (const [tag] of line.matchAll(/<span[^>]*>|<\/span>/g)) {
      if (tag === '</span>') open.pop()
      else open.push(tag)
    }
    const indent = line.replace(/<[^>]*>/g, '').match(/^[ \t]*/)[0].replace(/\t/g, '  ').length
    const hang = indent ? ` style="--indent:${indent}"` : ''
    return `<div class="code-row" data-line="${index + 1}"><code${hang}>${before}${line || '<br>'}${'</span>'.repeat(open.length)}</code></div>`
  }).join('')
}
