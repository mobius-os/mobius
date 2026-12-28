/* Saved changes open in the file pane; one renderer owns diff states in unified or side-by-side layout. */
import { Fragment, useMemo, useState } from 'react'
import ChevronRight from 'lucide-react/dist/esm/icons/chevron-right.mjs'
import Undo2 from 'lucide-react/dist/esm/icons/undo-2.mjs'
import Button from '../ui/Button.jsx'
import { entryIcon } from './ProjectFileTree.jsx'
import DiffView from '../DiffView/DiffView.jsx'
import { parseUnifiedDiff } from '../DiffView/parseUnifiedDiff.js'
import { changeTree, gitStatusPresentation } from '../../lib/projectGit.js'
import { sharedEdges, splitDiffRows } from '../../lib/projectSplitDiff.js'
import { gapHeader, useFoldedFile } from './DiffGaps.jsx'

export function ChangeLineCounts({ additions, deletions, truncated = false }) {
  if (!Number.isFinite(additions) || !Number.isFinite(deletions)) return null
  return <span className="project-finder__diff-total" aria-label={`${additions} additions and ${deletions} deletions${truncated ? ', partial counts' : ''}`}>{additions > 0 || deletions === 0 ? <b>+{additions}</b> : null}{deletions > 0 && <i>−{deletions}</i>}{truncated && <small title="Partial counts">…</small>}</span>
}

// `layout` is 'split' (the last commit on the left, the file now on the right)
// or 'unified'. Unchanged lines away from a change are folded, and open where
// the diff holds them (`query.data.whole`); `showAll` opens them all.
export function ProjectFileDiff({ query, changed, dirty, layout = 'unified', labels, showAll = false, onFoldable }) {
  const parsed = useMemo(() => parseUnifiedDiff(query.data?.patch || '')[0], [query.data?.patch])
  const { file, open } = useFoldedFile(parsed, { whole: !!query.data?.whole, showAll, onFoldable })
  const hunkHeader = hunk => gapHeader(hunk, open)
  return <div className="project-file-diff">
    {dirty && <p role="status">Showing saved changes. Your unsaved draft is preserved in Code.</p>}
    {!changed ? <p>No saved changes against HEAD.</p> : query.isPending ? <p role="status">Loading diff…</p> : query.isError ? <div role="alert"><p>Could not load this diff.</p><Button size="sm" variant="outline" onClick={() => query.refetch()}>Retry diff</Button></div> : query.data?.binary ? <p>Binary file changed. Open Preview to inspect the saved file.</p> : file ? (layout === 'split' ? <SplitDiff file={file} labels={labels} hunkHeader={hunkHeader} /> : <DiffView file={file} hunkHeader={hunkHeader} />) : <p>No text diff available.</p>}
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
// and the changed words inside a paired line are highlighted. `labels` null
// where something above already names the two sides.
export function SplitDiff({ file, labels = ['Last commit', 'Now'], hunkHeader }) {
  if (file.binary) return <div className="project-split-diff__message">Binary file — no preview</div>
  const hunks = Array.isArray(file.hunks) ? file.hunks : []
  if (hunks.length === 0) return <div className="project-split-diff__message">No textual changes to preview.</div>
  return (
    <div className="project-split-diff" role="region" aria-label={file.path ? `Side-by-side diff for ${file.path}` : 'Side-by-side diff'} tabIndex={0}>
      {labels && <div className="project-split-diff__head"><span>{labels[0]}</span><span>{labels[1]}</span></div>}
      {hunks.map((hunk, hunkIndex) => (
        <div className="project-split-diff__hunk" key={`${hunk.header}-${hunkIndex}`}>
          {hunkHeader(hunk)}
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

// The changed files as the tree Files shows them in: folders open in place, and
// each file has its line counts and, when the viewer may take it back to the
// last commit, Discard. A list with no folders needs no room for their arrows.
export default function ProjectChangeTree({ changes, isActive, onOpenFile, onDiscard = null, busy = false }) {
  const root = useMemo(() => changeTree(changes), [changes])
  const [closed, setClosed] = useState(() => new Set())
  const toggle = path => setClosed(current => {
    const next = new Set(current)
    if (!next.delete(path)) next.add(path)
    return next
  })
  const rows = ({ folders, files }, depth) => (
    <>
      {folders.map(folder => {
        const open = !closed.has(folder.path)
        return (
          <Fragment key={folder.path}>
            <div className="project-tree__row" style={{ '--tree-depth': depth }}>
              <button type="button" className="project-tree__main" title={folder.path} aria-expanded={open} onClick={() => toggle(folder.path)}>
                <span className={`project-tree__chevron${open ? ' project-tree__chevron--open' : ''}`} aria-hidden="true"><ChevronRight size={13} /></span>
                <span className="project-tree__icon" aria-hidden="true">{entryIcon({ type: 'directory' }, 15, open)}</span>
                <span className="project-tree__name">{folder.name}</span>
              </button>
            </div>
            {open && rows(folder, depth + 1)}
          </Fragment>
        )
      })}
      {files.map(change => <ChangedFile key={change.path} change={change} depth={depth} arrows={root.folders.length > 0} active={isActive(change.path)} onOpenFile={onOpenFile} onDiscard={onDiscard} busy={busy} />)}
    </>
  )
  return <div className={`project-tree project-change-tree${root.folders.length ? '' : ' project-change-tree--flat'}`} role="group" aria-label="Changed files">{rows(root, 0)}</div>
}

function ChangedFile({ change, depth, arrows, active, onOpenFile, onDiscard, busy }) {
  const { label } = gitStatusPresentation(change.status)
  const name = change.path.split('/').pop()
  return <div className={`project-tree__row project-change-diff${active ? ' project-tree__row--active' : ''}`} style={{ '--tree-depth': depth }}>
    <button type="button" className="project-tree__main" aria-label={`View changes in ${change.path}, ${label.toLowerCase()}`} aria-current={active ? 'true' : undefined} title={`${change.path} · ${label}`} onClick={() => onOpenFile(change.path)}>
      {arrows && <span className="project-tree__chevron" aria-hidden="true" />}
      <span className="project-tree__icon" aria-hidden="true">{entryIcon({ type: 'file', name }, 15)}</span>
      <span className="project-tree__name">
        <span className={change.status === 'deleted' ? 'project-change-diff__deleted' : undefined}>{name}</span>
      </span>
      {change.status === 'conflict' ? <span className="project-change-diff__conflict">Conflict</span> : !change.binary && <ChangeLineCounts {...change} />}
    </button>
    {onDiscard && (
      <button type="button" className="project-change-diff__undo" disabled={busy} onClick={() => onDiscard([change.path])} aria-label={`Discard changes to ${change.path}`} title="Discard changes">
        <Undo2 size={14} aria-hidden="true" />
      </button>
    )}
  </div>
}
