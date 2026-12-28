import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  artifactEntryPath,
  artifactPreviewKind,
  artifactPreviewRevision,
  artifactRowStatus,
  artifactStatus,
  artifactStatusPill,
  artifactVisualKind,
  artifactTypeForFile,
  artifactTypeName,
  buildEventArtifactId,
  buildEventProjectId,
  buildProjectFileArtifact,
  isArtifactBuildEvent,
  isBuilding,
  normalizeArtifacts,
} from '../projectArtifacts.js'
import {
  dropBuildLogsOfBuilding,
  hostRebuildsResults,
  pinnedPreviewRevision,
  queueArtifactBuildsAfterSourceChange,
  settleBuildLog,
} from '../projectArtifactViews.js'

test('normalizeArtifacts reads a bare array or an envelope, and drops malformed rows', () => {
  assert.deepEqual(normalizeArtifacts([{ id: 'a' }, { id: 'b' }]).map(r => r.id), ['a', 'b'])
  assert.deepEqual(normalizeArtifacts({ artifacts: [{ id: 'a' }] }).map(r => r.id), ['a'])
  // Lenient read: a hand-edited manifest with junk entries never throws.
  assert.deepEqual(normalizeArtifacts([{ id: 'a' }, null, {}, { id: '' }, 'x']).map(r => r.id), ['a'])
  assert.deepEqual(normalizeArtifacts(undefined), [])
})

test('build uses the registered result ID rather than the colliding filename hint', async () => {
  const built = []
  const client = {
    createArtifact: async (_id, payload) => {
      assert.equal(payload.source, 'Q1-summary.jsx')
      assert.equal(payload.id, 'q1-summary')
      assert.equal(payload.reuse_source, true)
      return { id: 'q1-summary-2' }
    },
    buildArtifact: async (projectId, artifactId) => { built.push([projectId, artifactId]) },
  }
  const id = await buildProjectFileArtifact(client, response => response, 'project', 'Q1-summary.jsx', 'app')
  assert.equal(id, 'q1-summary-2')
  assert.deepEqual(built, [['project', 'q1-summary-2']])
})

test('artifactStatus and pill map the four states, unknown reads as idle', () => {
  assert.equal(artifactStatus({ status: 'building' }), 'building')
  assert.equal(artifactStatus({ status: 'nonsense' }), 'idle')
  assert.equal(artifactStatus(null), 'idle')
  assert.equal(artifactStatusPill({ status: 'ok' }).variant, 'ok')
  assert.equal(artifactStatusPill({ status: 'error' }).variant, 'error')
  assert.equal(artifactStatusPill({ status: 'idle' }, { building: true }).label, 'Building…', 'pressing Build shows progress at once')
  assert.equal(artifactStatusPill({ status: 'ok', type_name: 'PDF' }, { justBuilt: true }).label, 'PDF ready · Open')
  assert.deepEqual(artifactStatusPill({ status: 'ok', out_of_date: true }, { justBuilt: true }), { label: 'Out of date', variant: 'stale' })
  assert.equal(isBuilding({ status: 'building' }), true)
  assert.equal(isBuilding({ status: 'ok' }), false)
})

test('a built result whose freshness could not be verified says it may be out of date', () => {
  const unverified = { status: 'ok', has_output: true, freshness_unknown: true, updated_at: '2026-01-01T00:00:00Z' }
  assert.deepEqual(artifactStatusPill(unverified), { label: 'May be out of date', variant: 'stale' })
  assert.deepEqual(artifactRowStatus(unverified), { tone: '', text: 'May be out of date' })
  // A known change outranks an unknown one, and an unknown one outranks a
  // build this view watched finish: the same row reads the same either way.
  assert.equal(artifactStatusPill({ ...unverified, out_of_date: true }).label, 'Out of date')
  assert.equal(artifactRowStatus({ ...unverified, out_of_date: true }).text, 'Out of date')
  assert.deepEqual(artifactStatusPill({ ...unverified, type_name: 'PDF' }, { justBuilt: true }), { label: 'May be out of date', variant: 'stale' })
  assert.equal(artifactStatusPill({ ...unverified, type_name: 'PDF', freshness_unknown: false }, { justBuilt: true }).label, 'PDF ready · Open')
  assert.equal(artifactStatusPill({ ...unverified, freshness_unknown: false }).label, 'Built')
})

test('artifactEntryPath reads only a concrete declared output', () => {
  assert.equal(artifactEntryPath({ builder: 'website' }), null)
  assert.equal(
    artifactEntryPath({ builder: 'website', output_rel: 'artifacts/site/output/index.html' }),
    'index.html',
  )
  assert.equal(
    artifactEntryPath({ builder: 'website', output_rel: 'artifacts/site/output/home.html' }),
    'home.html',
  )
})

test('artifactEntryPath does not infer a compiled path from a builder or source', () => {
  assert.equal(artifactEntryPath({ builder: 'latex', source: 'main.tex' }), null)
  assert.equal(artifactEntryPath({ builder: 'latex', source: 'paper/thesis.tex' }), null)
  assert.equal(
    artifactEntryPath({ builder: 'latex', source: 'main.tex', output_rel: 'artifacts/x/output/report.pdf' }),
    'report.pdf',
  )
})

test('project templates contribute artifact types and win over built-in extensions', () => {
  const types = [{
    id: 'poster', name: 'Poster', extensions: ['svg'], preview: 'image',
  }, {
    id: 'owned-web', name: 'Published site', extensions: ['html'], preview: 'html',
  }]
  assert.deepEqual(artifactTypeForFile('design.svg', types), types[0])
  assert.equal(artifactTypeForFile('index.html', types).id, 'owned-web')
  assert.equal(artifactTypeForFile('paper.tex', types), null)
  assert.equal(artifactTypeForFile('notes.md', types), null)
})

test('artifact presentation comes from the provider contract, not builder ids', () => {
  const custom = {
    builder: 'poster',
    type_name: 'Poster',
    preview: 'image',
    source: 'art/design.svg',
    output_rel: 'artifacts/design/output/render/final.png',
  }
  assert.equal(artifactTypeName(custom), 'Poster')
  assert.equal(artifactPreviewKind(custom), 'image')
  assert.equal(artifactEntryPath(custom), 'render/final.png')
  assert.equal(artifactTypeName({ builder: 'latex' }), 'Artifact')
})

test('artifact icons use only declared transport plus the platform App type', () => {
  assert.equal(artifactVisualKind({ builder: 'document', source: 'brief.md', preview: 'html' }), 'web')
  assert.equal(artifactVisualKind({ type_name: 'Presentation', preview: 'html' }), 'web')
  assert.equal(artifactVisualKind({ preview: 'pdf' }), 'document')
  assert.equal(artifactVisualKind({ preview: 'image' }), 'image')
  assert.equal(artifactVisualKind({ builder: 'app', preview: 'html' }), 'mini-app')
  assert.equal(artifactVisualKind({ builder: 'unknown' }), 'document')
})

test('a result its project type declares it makes gets that type’s drawing, and no other result does', () => {
  const game = { kind: 'game', artifact_types: [{ id: 'play-build' }], previews: [] }
  const paper = { kind: 'latex', artifact_types: [], previews: [{ id: 'main', builder: 'tex-build' }] }
  assert.equal(artifactVisualKind({ builder: 'play-build', preview: 'html' }, game), 'game')
  assert.equal(artifactVisualKind({ builder: 'tex-build', preview: 'pdf' }, paper), 'latex')
  // Made in the same project, but not by its type.
  assert.equal(artifactVisualKind({ builder: 'page', preview: 'html' }, game), 'web')
  assert.equal(artifactVisualKind({ builder: 'app', preview: 'html' }, game), 'mini-app')
  // A builder named like a type says nothing without that declaration.
  assert.equal(artifactVisualKind({ builder: 'game', preview: 'html' }, { kind: 'blank', artifact_types: [{ id: 'game' }] }), 'web')
  assert.equal(artifactVisualKind({ preview: 'html' }, game), 'web')
})

test('artifactPreviewRevision tracks successful output rather than transient status', () => {
  const first = {
    status: 'ok', has_output: true, updated_at: '2026-09-04T18:12:51.680864',
  }
  const rebuilt = {
    ...first, updated_at: '2026-09-04T18:12:52.010222',
  }
  assert.equal(artifactPreviewRevision(first), first.updated_at)
  assert.equal(artifactPreviewRevision(rebuilt), rebuilt.updated_at)
  assert.notEqual(artifactPreviewRevision(first), artifactPreviewRevision(rebuilt))
  assert.equal(artifactPreviewRevision({ ...rebuilt, status: 'building' }), '')
  assert.equal(artifactPreviewRevision({ ...rebuilt, has_output: false }), '')
  assert.equal(artifactPreviewRevision({ status: 'ok', has_output: true }), 'built-output')
})

test('build-status event detection reads plausible id field names leniently', () => {
  assert.equal(isArtifactBuildEvent({ type: 'artifact_build_status' }), true)
  assert.equal(isArtifactBuildEvent({ type: 'project_artifact_build' }), true)
  assert.equal(isArtifactBuildEvent({ type: 'app_updated' }), false)
  assert.equal(buildEventProjectId({ projectId: 5 }), '5')
  assert.equal(buildEventProjectId({ project_id: '9' }), '9')
  assert.equal(buildEventProjectId({}), null)
  assert.equal(buildEventArtifactId({ artifactId: 'site' }), 'site')
  assert.equal(buildEventArtifactId({ artifact_id: 'doc' }), 'doc')
})

test('a standalone result is named for its project, then its type or its own name', async () => {
  const { resultDisplayName } = await import('../projectArtifacts.js')
  const pdf = { id: 'document', name: 'Document', type_name: 'PDF' }
  assert.equal(resultDisplayName({ name: 'Thesis', artifacts: [pdf] }, pdf), 'Thesis · PDF')
  const part = { id: 'part-1', name: 'Part 1', type_name: 'PDF' }
  assert.equal(resultDisplayName({ name: 'Thesis', artifacts: [pdf, part] }, part), 'Thesis · Part 1')
  assert.equal(resultDisplayName(null, part), 'Part 1')
})

test("a project's main result is its first registered declared preview, built or not", async () => {
  const { projectMainArtifact } = await import('../projectArtifacts.js')
  const template = { previews: [{ id: 'document' }] }
  const extra = { id: 'notes', source: 'notes.tex', has_output: true }
  const fresh = { id: 'document', source: 'main.tex', has_output: false }
  assert.equal(projectMainArtifact(template, [extra, fresh]), fresh)
  assert.equal(projectMainArtifact(template, []), null)
  assert.equal(projectMainArtifact(null, undefined), null)
})

test('the main result follows declared preview order, not registry order', async () => {
  const { projectMainArtifact } = await import('../projectArtifacts.js')
  const template = { previews: [{ id: 'primary' }, { id: 'secondary' }] }
  const secondary = { id: 'secondary', source: 'appendix.tex', has_output: true }
  const primary = { id: 'primary', source: 'main.tex', has_output: true }
  assert.equal(projectMainArtifact(template, [secondary, primary]), primary)
  assert.equal(projectMainArtifact({ previews: [{ id: 'gone' }] }, [secondary, primary]), secondary)
})

test('a collaborator source change refreshes a mounted, settled result to out of date', async () => {
  const { QueryClient, QueryObserver } = await import('@tanstack/react-query')
  const { refreshSourceViews } = await import('../projectArtifacts.js')
  const client = new QueryClient()
  const key = ['projects', 'artifacts', 'shared-7']
  let server = [{ id: 'site', status: 'ok', has_output: true, out_of_date: false }]
  const observer = new QueryObserver(client, { queryKey: key, queryFn: async () => server, staleTime: Infinity })
  const unsubscribe = observer.subscribe(() => {})
  try {
    await client.fetchQuery({ queryKey: key, queryFn: async () => server })
    assert.equal(observer.getCurrentResult().data[0].out_of_date, false)
    server = [{ ...server[0], out_of_date: true }]
    // The shared surface's own invalidator refreshes only its files and Git.
    const sharedSource = { invalidate: c => c.invalidateQueries({ queryKey: ['shared-project', 'shared-7', 'files'] }) }
    await refreshSourceViews(client, sharedSource, key)
    assert.equal(observer.getCurrentResult().data[0].out_of_date, true)
  } finally {
    unsubscribe()
    client.clear()
  }
})

test('a preview keeps the last successful output while a rebuild runs or after it fails', () => {
  const built = { status: 'ok', has_output: true, updated_at: '2026-01-01T00:00:00Z' }
  let shown = pinnedPreviewRevision('', built)
  assert.equal(shown, '2026-01-01T00:00:00Z')
  shown = pinnedPreviewRevision(shown, { ...built, status: 'building' })
  assert.equal(shown, '2026-01-01T00:00:00Z')
  shown = pinnedPreviewRevision(shown, { ...built, status: 'error' })
  assert.equal(shown, '2026-01-01T00:00:00Z')
  assert.equal(pinnedPreviewRevision(shown, { ...built, updated_at: '2026-01-02T00:00:00Z' }), '2026-01-02T00:00:00Z')
  assert.equal(pinnedPreviewRevision('', { status: 'building', has_output: true }), '')
})

test('an open build log is dropped when its result builds again, so a rebuild never shows the old failure', () => {
  const logs = { paper: { text: 'first failure' }, site: { text: 'site log' } }
  assert.deepEqual(dropBuildLogsOfBuilding(logs, new Set(['paper'])), { site: { text: 'site log' } })
  assert.equal(dropBuildLogsOfBuilding(logs, new Set(['other'])), logs)
})

test('a build log read does not reopen a panel closed or dropped while it loaded', () => {
  const entry = { text: 'log', truncated: false }
  assert.deepEqual(settleBuildLog({ paper: { loading: true } }, 'paper', entry), { paper: entry })
  const closed = {}
  assert.equal(settleBuildLog(closed, 'paper', entry), closed)
  const reopenedWithText = { paper: { text: 'newer' } }
  assert.equal(settleBuildLog(reopenedWithText, 'paper', entry), reopenedWithText)
})

test('a save asks for builds only on a host that does not rebuild results by itself', () => {
  // The owner's own Möbius rebuilds after any save.
  assert.equal(hostRebuildsResults({ id: 'p' }), true)
  // A member reaching a current host: it says so.
  assert.equal(hostRebuildsResults({ id: 'remote-1', autobuild: true }, { member: true }), true)
  // A member reaching an older host, which never says so: the save asks.
  assert.equal(hostRebuildsResults({ id: 'remote-1' }, { member: true }), false)
})

test('a save on an older host queues every idle result and preserves build filters', async () => {
  const queued = []
  const outcomes = await queueArtifactBuildsAfterSourceChange({
    artifacts: [
      { id: 'site', status: 'idle' },
      { id: 'busy', status: 'building' },
      { id: 'missing', status: 'idle', source_missing: true },
      { id: '' },
    ],
  }, async artifactId => {
    queued.push(artifactId)
  })

  assert.deepEqual(queued, ['site'])
  assert.equal(outcomes.length, 1)
  assert.equal(outcomes[0].status, 'fulfilled')
})
