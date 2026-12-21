/* Build & update publishes saved app source through the existing atomic app apply operation.
   While someone the owner shared the app's project with may have changed the
   source since the last build, Apply first returns what changed; the owner
   builds it only by confirming that exact source. */
import { useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import { appQueries, appSourceQueries } from '../../hooks/queries.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import UnifiedDiff from '../DiffView/UnifiedDiff.jsx'
import { buildFileRows } from '../DiffView/FileDiffList.jsx'
import { parseUnifiedDiff } from '../DiffView/parseUnifiedDiff.js'

// Every changed file gets a row, including any the cut left out. Apply lists
// them as Git stores them, not quoted.
function changedFileSummaries(review) {
  return review.files.map(path => ({ path, literal: true }))
}

// Changed files whose content the review cannot show: rows with no diff of
// their own, binary, or the file the cut lands in. Read from the same rows
// the dialog lists, so a row it cannot show always warns.
export function unseenSourceChanges(review) {
  const parsed = parseUnifiedDiff(review.diff)
  const cut = review.diff_truncated ? parsed.at(-1) : null
  return buildFileRows(parsed, changedFileSummaries(review))
    .filter(row => !row.file || row.file.binary || row.file === cut)
    .map(row => row.path)
}

export function sourceReviewQuestion(review) {
  const unseen = unseenSourceChanges(review)
  const named = unseen.slice(0, 3).join(', ') + (unseen.length > 3 ? ` and ${unseen.length - 3} more` : '')
  return {
    title: 'Build changes made in a shared project?',
    message: 'Someone you shared this project with may have changed this app. Building runs its code with your access, so check what changed since the last build.'
      + (unseen.length ? ` Some changes can’t be shown here (${named}). Build them only if you trust whoever made them.` : ''),
    details: <UnifiedDiff diff={review.diff} summaryOverrides={changedFileSummaries(review)}
      diffTruncated={review.diff_truncated} initiallyOpenFirst />,
    confirmLabel: unseen.length ? 'Build anyway' : 'Build these changes',
    tone: unseen.length ? 'danger' : undefined,
  }
}

export default function ApplyAppSourceButton({ app, projectId, onError, onApplied, className = 'project-workspace__collaborate' }) {
  const [applying, setApplying] = useState(false)
  const [updated, setUpdated] = useState(false)
  const activeRequest = useRef(false)
  const queryClient = useQueryClient()
  const sourceStatus = useQuery({
    queryKey: ['projects', 'git', projectId, 'status'],
    queryFn: async () => jsonOrThrow(await api.projects.gitStatus(projectId), 'Build status failed:'),
    enabled: !!projectId,
    staleTime: 5_000,
  })

  async function apply(reviewedTree) {
    if (activeRequest.current || !app?.source_dir) return
    activeRequest.current = true
    setApplying(true)
    onError?.('')
    setUpdated(false)
    let review = null
    try {
      await jsonOrThrow(await api.apps.applySource({ source_dir: app.source_dir, reviewed_tree: reviewedTree }), 'App update failed:')
      setUpdated(true)
      onApplied?.()
      await Promise.all([
        appQueries.list.invalidate(queryClient),
        appSourceQueries.invalidate(queryClient, app.id),
        ...(projectId ? [queryClient.invalidateQueries({ queryKey: ['projects', 'git', projectId] })] : []),
      ])
    } catch (error) {
      if (error?.detail?.code === 'source_review_required') review = error.detail
      else onError?.(error?.message || 'Could not apply this app. Your saved source is unchanged.')
    } finally {
      activeRequest.current = false
      setApplying(false)
    }
    if (review && await confirmDialog(sourceReviewQuestion(review))) await apply(review.tree)
  }

  return <><button type="button" className={className} disabled={applying || !app?.source_dir}
    title="Build saved source and update the running app. Save your files first."
    onClick={() => void apply()}>{applying ? 'Building & updating…' : 'Build & update app'}</button>
    {sourceStatus.data?.app_build?.state === 'pending' && <span className="project-update-status" title="Saved source differs from the last app build">Build needed</span>}
    {updated && sourceStatus.data?.app_build?.state !== 'pending' && <span className="project-update-status" role="status">App updated</span>}</>
}
