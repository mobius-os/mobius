// One readable fallback for a chat or app with a blank name, shared by the
// drawer rows, the Apps strip, item menus and the composer's Artifacts strip
// so they never disagree. Display only: rename and Copy name keep the real
// (possibly empty) name.
export function itemDisplayName(kind, name) {
  const text = typeof name === 'string' ? name : String(name ?? '')
  if (text.trim()) return text
  return kind === 'chat' || kind === 'remote-chat' ? 'Untitled chat' : 'Unnamed app'
}
