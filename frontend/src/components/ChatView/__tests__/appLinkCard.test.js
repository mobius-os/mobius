import test from 'node:test'
import assert from 'node:assert/strict'
import { appLinkCardFromParagraph } from '../markdown/appLinkCard.js'

const paragraph = (href, text = 'Open "Where to eat" →') => ({
  type: 'paragraph',
  tokens: [{ type: 'link', href, tokens: [{ type: 'text', text }] }],
})

test('a standalone link to an item of any app becomes its card', () => {
  assert.deepEqual(appLinkCardFromParagraph(paragraph('/shell/?app=mapbook&intent=map:city-restaurants')), {
    href: '/shell/?app=mapbook&intent=map:city-restaurants',
    app: 'mapbook',
    itemId: 'city-restaurants',
    picture: 'map',
    title: 'Where to eat',
    iconSrc: '/apps/mapbook/icon-192.png',
  })
  const card = (href, text) => appLinkCardFromParagraph(paragraph(href, text))
  assert.equal(card('/shell/?app=pages&intent=artifact:tip', 'Open "Tip Calculator" →').title, 'Tip Calculator')
  assert.equal(card('/shell/?app=kanban&intent=card:board%2F12').picture, null)
  // Only an item id a picture can be read for has one.
  assert.equal(card('/shell/?app=pages&intent=artifact:../private').picture, null)
})

test('ordinary, mixed, external, and malformed links stay ordinary markdown', () => {
  assert.equal(appLinkCardFromParagraph(paragraph('https://example.com/shell/?app=mapbook&intent=map:x')), null)
  assert.equal(appLinkCardFromParagraph(paragraph('/shell/?app=mapbook')), null)
  assert.equal(appLinkCardFromParagraph(paragraph('/shell/?app=../x&intent=map:x')), null)
  assert.equal(appLinkCardFromParagraph(paragraph('/shell/?app=notes&intent=home')), null)
  assert.equal(appLinkCardFromParagraph({
    type: 'paragraph',
    tokens: [
      { type: 'text', text: 'See ' },
      { type: 'link', href: '/shell/?app=mapbook&intent=map:x', tokens: [{ type: 'text', text: 'map' }] },
    ],
  }), null)
})
