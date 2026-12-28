/** The copied-photo offer alone, with a stand-in clipboard the test drives. */
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'

const clipboard = Object.assign(new EventTarget(), { onclipboardchange: null, read: () => window.offerFixture.read() })
Object.defineProperty(navigator, 'clipboard', { value: clipboard, configurable: true })
const added = []
window.offerFixture = {
  added,
  copy: (...types) => clipboard.dispatchEvent(Object.assign(new Event('clipboardchange'), { types })),
  photo: () => [{ types: ['image/png'], getType: async type => new Blob(['pixels'], { type }) }],
}
// Imported once the clipboard is in place: the store watches the one it finds.
const { default: CopiedPhotoOffer } = await import('../CopiedPhotoOffer.jsx')

function Fixture() {
  const [chatId, setChatId] = useState('a')
  window.offerFixture.openChat = setChatId
  return <CopiedPhotoOffer key={chatId} onAddFiles={files => added.push([chatId, ...files.map(file => file.name)])} />
}
createRoot(document.getElementById('root')).render(<Fixture />)
