// The logo as a page built with version "new" draws it, for mobiusLogo.test.js.
globalThis.__PUBLIC_FILE_REVISIONS__ = { 'moebius.png': 'new' }
const [{ default: MobiusLogo }, { createRoot }] = await Promise.all([
  import('../MobiusLogo.jsx'), import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<MobiusLogo className="logo" width="76" height="76" />)
