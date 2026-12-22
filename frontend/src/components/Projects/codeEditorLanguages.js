/* Language support for the Projects editor (CodeEditor.jsx), each loaded on
   first use. It lives beside the React wrapper rather than in
   codeEditorSetup.js: a dynamic import there would split Vite's preload
   helper out of the shell's API chunk into a chunk of its own, and the shell
   would pay for that extra chunk on its first paint. */

// Language support per file extension; anything else edits as plain text.
export async function languageFor(ext) {
  switch (ext) {
    case 'js': case 'mjs': case 'cjs':
      return (await import('@codemirror/lang-javascript')).javascript()
    case 'jsx':
      return (await import('@codemirror/lang-javascript')).javascript({ jsx: true })
    case 'ts':
      return (await import('@codemirror/lang-javascript')).javascript({ typescript: true })
    case 'tsx':
      return (await import('@codemirror/lang-javascript')).javascript({ jsx: true, typescript: true })
    case 'json':
      return (await import('@codemirror/lang-json')).json()
    case 'html': case 'htm': case 'svg': case 'xml':
      return (await import('@codemirror/lang-html')).html()
    case 'css':
      return (await import('@codemirror/lang-css')).css()
    case 'py':
      return (await import('@codemirror/lang-python')).python()
    case 'md': case 'markdown':
      return (await import('@codemirror/lang-markdown')).markdown()
    default:
      return []
  }
}
