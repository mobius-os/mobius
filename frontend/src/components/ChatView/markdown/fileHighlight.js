/* Syntax colours for a whole file, chosen by its extension.
   It shares the chat's highlighter and adds the languages only files need.
   Those opt out of auto-detection: an untagged code block in a chat must keep
   being guessed from the same languages as before. */
import DOMPurify from 'dompurify'
import { fileExtension } from '../../../lib/workspaceFile.js'
import { whenHighlighterReady } from './highlight.js'

const LANGUAGES = {
  js: 'javascript', jsx: 'javascript', mjs: 'javascript', cjs: 'javascript',
  ts: 'typescript', tsx: 'typescript', py: 'python', sh: 'bash', bash: 'bash',
  json: 'json', jsonl: 'json', ndjson: 'json', ipynb: 'json', webmanifest: 'json',
  html: 'xml', htm: 'xml', svg: 'xml', xml: 'xml', css: 'css', sql: 'sql',
  md: 'markdown', markdown: 'markdown', yml: 'yaml', yaml: 'yaml',
}

const FILE_ONLY = {
  markdown: () => import('highlight.js/lib/languages/markdown'),
  yaml: () => import('highlight.js/lib/languages/yaml'),
}

/** Python writes its documentation as bare strings. Alone at the start of a
 *  line, a triple-quoted string is commentary and reads as such. */
export function docstringsAsComments(html) {
  return html.replace(/(^|\n)([ \t]*)<span class="hljs-string">(?=[rRuU]?(?:"{3}|(?:&quot;){3}|'{3}|(?:&#x27;){3}))/g, '$1$2<span class="hljs-comment">')
}

const escapeHtml = text => text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')

export function fileLanguage(path) {
  return LANGUAGES[fileExtension(path)] || null
}

/** Sanitised HTML for `text` in a named language; plain escaped text when the
 *  language is unknown or the highlighter could not load. */
export async function highlightFileText(text, language) {
  const hljs = language ? await whenHighlighterReady() : null
  if (!hljs) return escapeHtml(text)
  try {
    if (!hljs.getLanguage(language)) {
      if (!FILE_ONLY[language]) return escapeHtml(text)
      const { default: grammar } = await FILE_ONLY[language]()
      hljs.registerLanguage(language, h => ({ ...grammar(h), disableAutodetect: true }))
    }
    const html = hljs.highlight(text, { language, ignoreIllegals: true }).value
    return DOMPurify.sanitize(language === 'python' ? docstringsAsComments(html) : html)
  } catch {
    return escapeHtml(text)
  }
}
