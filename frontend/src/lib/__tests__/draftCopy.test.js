import test from 'node:test'
import assert from 'node:assert/strict'
import { saveDraftCopy } from '../draftCopy.js'

const at = new Date('2026-12-22T10:11:12Z')
const refused = code => Object.assign(new Error('refused'), { code })

test('a draft is kept beside its file, under its own name', async () => {
  const written = []
  assert.equal(await saveDraftCopy('notes/plan.md', async path => { written.push(path) }, at), 'notes/plan-draft-101112.md')
  assert.equal(await saveDraftCopy('Makefile', async () => {}, at), 'Makefile-draft-101112')
  assert.deepEqual(written, ['notes/plan-draft-101112.md'])
})

test('a file named before the rule gives its copy a name the server accepts', async () => {
  assert.equal(await saveDraftCopy('odd\u200bname\u202e.m\td', async () => {}, at), 'oddname-draft-101112.md')
  assert.equal(await saveDraftCopy('\u200b.md', async () => {}, at), '.md-draft-101112')
  const family = '\u{1F469}\u200d\u{1F4BB}.md'
  assert.equal(await saveDraftCopy(family, async () => {}, at), '\u{1F469}\u200d\u{1F4BB}-draft-101112.md')
})

test('a folder that cannot be made again sends the copy to the top of the project', async () => {
  for (const code of ['name_hides_characters', 'name_reads_the_same']) {
    const tried = []
    const kept = await saveDraftCopy('bad\u200b/plan.md', async path => {
      tried.push(path)
      if (path.includes('/')) throw refused(code)
    }, at)
    assert.equal(kept, 'plan-draft-101112.md')
    assert.deepEqual(tried, ['bad\u200b/plan-draft-101112.md', 'plan-draft-101112.md'])
  }
})

test('any other refusal reaches the editor, which still holds the draft', async () => {
  const tried = []
  await assert.rejects(saveDraftCopy('notes/plan.md', async path => { tried.push(path); throw refused('disk_full') }, at), /refused/)
  assert.equal(tried.length, 1)
})
