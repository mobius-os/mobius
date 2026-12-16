/* Build & update publishes saved app source through the existing atomic app apply operation.
   While a shared project works on the source, Apply first returns what changed
   since the last build; the owner builds it only by confirming that exact source. */
import { useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import { appQueries, appSourceQueries } from '../../hooks/queries.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import UnifiedDiff from '../DiffView/UnifiedDiff.jsx'

export function sourceReviewQuestion(review) {
  const cut = review.diff_truncated
    ? ` The changes are too long to show whole; changed files: ${review.files.join(', ')}.`
    : ''
  return {
    title: 'Build changes from a shared project?',
    message: 'People you share this project with can change this app. Building runs its code with your access, so check what changed since the last build.' + cut,
    details: <UnifiedDiff diff={review.diff} diffTruncated={review.diff_truncated} initiallyOpenFirst />,
    confirmLabel: 'Build these changes',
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
