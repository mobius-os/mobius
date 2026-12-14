/* Saved changes open in the file pane; one renderer owns diff states in unified or side-by-side layout. */
import { useMemo } from 'react'
import ChevronRight from 'lucide-react/dist/esm/icons/chevron-right.mjs'
import Undo2 from 'lucide-react/dist/esm/icons/undo-2.mjs'
import DiffView from '../DiffView/DiffView.jsx'
import { parseUnifiedDiff } from '../DiffView/parseUnifiedDiff.js'
import { gitStatusPresentation } from '../../lib/projectGit.js'
import { sharedEdges, splitDiffRows } from '../../lib/projectSplitDiff.js'

export function ChangeLineCounts({ additions, deletions, truncated = false }) {
  if (!Number.isFinite(additions) || !Number.isFinite(deletions)) return null
  return <span className="project-finder__diff-total" aria-label={`${additions} additions and ${deletions} deletions${truncated ? ', partial counts' : ''}`}>{additions > 0 || deletions === 0 ? <b>+{additions}</b> : null}{deletions > 0 && <i>−{deletions}</i>}{truncated && <small title="Partial counts">…</small>}</span>
}

// `layout` is 'split' (the last commit on the left, the file now on the right)
// or 'unified'.
export function ProjectFileDiff({ query, changed, dirty, layout = 'unified' }) {
  const file = useMemo(() => parseUnifiedDiff(query.data?.patch || '')[0], [query.data?.patch])
  return <div className="project-file-diff">
    {dirty && <p role="status">Showing saved changes. Your unsaved draft is preserved in Code.</p>}
    {!changed ? <p>No saved changes against HEAD.</p> : query.isPending ? <p role="status">Loading diff…</p> : query.isError ? <div role="alert"><p>Could not load this diff.</p><button type="button" onClick={() => query.refetch()}>Retry diff</button></div> : query.data?.binary ? <p>Binary file changed. Open Preview to inspect the saved file.</p> : file ? (layout === 'split' ? <SplitDiff file={file} /> : <DiffView file={file} />) : <p>No text diff available.</p>}
    {query.data?.truncated && <p>Diff truncated for this large file.</p>}
  </div>
}

function MarkedText({ text, other }) {
  if (other == null) return text || ' '
  const { prefix, suffix } = sharedEdges(text, other)
  const middle = text.slice(prefix, text.length - suffix)
  if (!middle) return text || ' '
  return <>{text.slice(0, prefix)}<mark>{middle}</mark>{text.slice(text.length - suffix)}</>
}

function SplitSide({ line, other, side }) {
  if (!line) return <><span className="project-split-diff__num project-split-diff__empty" /><code className="project-split-diff__text project-split-diff__empty"> </code></>
  const tone = line.type === 'del' ? ' project-split-diff--del' : line.type === 'add' ? ' project-split-diff--add' : ''
  return <>
    <span className={`project-split-diff__num${tone}`}>{side === 'left' ? line.oldNo : line.newNo}</span>
    <code className={`project-split-diff__text${tone}`}>{line.type === 'context' ? (line.text || ' ') : <MarkedText text={line.text} other={other?.text} />}</code>
  </>
}

// The last commit on the left, the file now on the right; paired rows line up
// and the changed words inside a paired line are highlighted.
export function SplitDiff({ file, labels = ['Last commit', 'Now'] }) {
  if (file.binary) return <div className="project-split-diff__message">Binary file — no preview</div>
  const hunks = Array.isArray(file.hunks) ? file.hunks : []
  if (hunks.length === 0) return <div className="project-split-diff__message">No textual changes to preview.</div>
  return (
    <div className="project-split-diff" role="region" aria-label={file.path ? `Side-by-side diff for ${file.path}` : 'Side-by-side diff'} tabIndex={0}>
      <div className="project-split-diff__head"><span>{labels[0]}</span><span>{labels[1]}</span></div>
      {hunks.map((hunk, hunkIndex) => (
        <div className="project-split-diff__hunk" key={`${hunk.header}-${hunkIndex}`}>
          <div className="project-split-diff__hunk-header"><code>{hunk.header}</code></div>
          {splitDiffRows(hunk.lines).map((row, rowIndex) => row.kind === 'meta' ? (
            <div className="project-split-diff__meta" key={rowIndex}><code>{row.text}</code></div>
          ) : (
            <div className="project-split-diff__row" key={rowIndex}>
              <SplitSide line={row.left} other={row.kind === 'change' ? row.right : null} side="left" />
              <SplitSide line={row.right} other={row.kind === 'change' ? row.left : null} side="right" />
            </div>
          ))}
        </div>
      ))}
    </div>
  )
}

// One changed file in the Changes list: its letter (M, A, D), its line counts,
// and Discard when the viewer may take it back to the last commit.
export default function ProjectChangeDiff({ change, onOpenFile, active = false, onDiscard = null, busy = false }) {
  const { code, label } = gitStatusPresentation(change.status)
  return <div className={`project-change-diff${active ? ' project-change-diff--active' : ''}`}>
    <button type="button" className="project-change-diff__open" aria-label={`View changes in ${change.path}`} aria-current={active ? 'true' : undefined} onClick={() => onOpenFile(change.path)}>
      <span className={`project-finder__git-badge project-finder__git-badge--${change.status}`} title={label}>{code}</span>
      <span className="project-change-diff__name" title={change.path}>{change.path}</span>
      {change.binary ? <small>Binary</small> : <ChangeLineCounts {...change} />}
    </button>
    {onDiscard && (
      <button type="button" className="project-change-diff__undo" disabled={busy} onClick={() => onDiscard([change.path])} aria-label={`Discard changes to ${change.path}`} title="Discard changes">
        <Undo2 size={14} aria-hidden="true" />
      </button>
    )}
  </div>
}

// "4 changed ›" beside the Files title, in plain text like the Files row's
// count; it opens Changes.
export function ChangesCount({ count, onClick }) {
  if (!count) return null
  return <button type="button" className="project-changes-count" onClick={onClick} aria-label={`${count} changed, show changes`}>{count} changed<ChevronRight size={14} aria-hidden="true" /></button>
}
