import test from 'node:test'
import assert from 'node:assert/strict'
import { jsonOrThrow } from '../../api/client.js'
import { errorText } from '../errorText.js'

const refused = async (status, body) => jsonOrThrow(new Response(JSON.stringify(body), { status }), 'Import failed:').catch(cause => cause)

test('an error says the server’s reason, or plain words, never a bare code', async () => {
  assert.equal(errorText(await refused(409, { detail: 'Connect GitHub first.' }), 'It did not work.'), 'Connect GitHub first.')
  assert.equal(errorText(await refused(409, { detail: { code: 'x', message: 'Changed since.' } }), 'It did not work.'), 'Changed since.')
  assert.equal(errorText(await refused(422, { detail: [{ loc: ['body'] }] }), 'It did not work.'), 'It did not work.')
  assert.match(errorText(await refused(502, {}), 'It did not work.'), /Couldn’t reach Möbius/)
  assert.match(errorText(new TypeError('Failed to fetch'), 'It did not work.'), /Couldn’t reach Möbius/)
  assert.equal(errorText(new Error('This link is incomplete.'), 'It did not work.'), 'This link is incomplete.')
})
