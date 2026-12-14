// What the project screen's result views keep while results build: the
// preview a result shows and its open build logs. Only those views use these,
// so they live apart from projectArtifacts.js, which is part of the shell's
// first download (scripts/check-bundle-budget.mjs).
import { artifactPreviewRevision, normalizeArtifacts } from './projectArtifacts.js'

// The output revision a preview keeps showing: the newest successful build,
// else the one it already shows. A build in progress or a failed build has no
// revision of its own, and switching to '' would remount the preview and
// rerun a website's scripts mid-build, so the last good output stays mounted.
export function pinnedPreviewRevision(shownRevision, artifact) {
  return artifactPreviewRevision(artifact) || shownRevision || ''
}

// An open build log belongs to the build that wrote it. When its result
// builds again the log is dropped, so a rebuild never sits beside the previous
// build's failure. Returns `logs` itself when nothing changes.
export function dropBuildLogsOfBuilding(logs, buildingIds) {
  const kept = Object.entries(logs).filter(([id]) => !buildingIds.has(id))
  return kept.length === Object.keys(logs).length ? logs : Object.fromEntries(kept)
}

// A build-log read settles only the panel still waiting for it: one closed,
// or dropped by a new build, while the read was in flight stays closed.
export function settleBuildLog(logs, artifactId, entry) {
  return logs[artifactId]?.loading ? { ...logs, [artifactId]: entry } : logs
}

// Whether the project's host rebuilds its results by itself after a save
// (backend project_autobuild; its project answer says `autobuild`). The
// owner's own Möbius always does. A member reaching an older host's project
// from their own Möbius gets no such answer, so their save asks for the
// builds itself (`queueArtifactBuildsAfterSourceChange`), as it did before.
export function hostRebuildsResults(project, { member = false } = {}) {
  return !member || project?.autobuild === true
}

// After a save on a host that does not rebuild by itself: queue every result
// not already building whose source is there, so edits to what a result reads
// (styles, data, images) refresh it as edits to its entry do.
export function queueArtifactBuildsAfterSourceChange(data, queueBuild) {
  const ready = normalizeArtifacts(data).filter(
    artifact => artifact.status !== 'building' && !artifact.source_missing,
  )
  return Promise.allSettled(ready.map(artifact => queueBuild(artifact.id)))
}
