/* Owners review selected files before creating an expiring independent-copy link. */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Copy } from '@openai/apps-sdk-ui/components/Icon'
import { formatDateTime, parseApiTimestamp } from '../../lib/dateTimeFormat.js'
import { copyByteLabel, projectCopyRequest, selectedCopyPaths } from '../../lib/projectCopies.js'
import { errorText } from '../../lib/errorText.js'
import Button from '../ui/Button.jsx'
import SettingsFold from '../SettingsView/SettingsFold.jsx'
import LoadError from './LoadError.jsx'
import './ProjectCopy.css'

// Copy links for one project; the Sharing page also reads it for the row's status.
export function useProjectCopyShares(projectId) {
  return useQuery({ queryKey: ['project-copy', projectId, 'shares'], queryFn: ({ signal }) => projectCopyRequest(`/projects/${encodeURIComponent(projectId)}/shares`, { signal }), retry: false })
}

// Links that can still create copies: not stopped and not expired.
export function activeCopyShareCount(shares) {
  return (shares || []).filter(share => !share.revoked_at && parseApiTimestamp(share.expires_at) > Date.now()).length
}

export default function ProjectCopyPanel({ project }) {
  const [selection, setSelection] = useState(null)
  const [created, setCreated] = useState(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [confirmStop, setConfirmStop] = useState('')
  const prefix = `/projects/${encodeURIComponent(project.id)}`
  const preview = useQuery({ queryKey: ['project-copy', project.id, 'preview'], queryFn: ({ signal }) => projectCopyRequest(`${prefix}/preview`, { signal }), retry: false })
  const shares = useProjectCopyShares(project.id)
  const files = preview.data?.files || []
  const selected = selectedCopyPaths(selection, preview.data)
  const selectedBytes = files.filter(file => selected.includes(file.path)).reduce((sum, file) => sum + file.size, 0)

  function toggle(path) {
    setSelection({ digest: preview.data.digest, paths: selected.includes(path) ? selected.filter(item => item !== path) : [...selected, path] })
  }
  async function create() {
    if (busy || !selected.length) return
    setBusy('create'); setError(''); setNotice('')
    try {
      const next = await projectCopyRequest(`${prefix}/shares`, { method: 'POST', body: { paths: selected, digest: preview.data.digest } })
      setCreated(next)
      await shares.refetch()
      setNotice('Link ready. Only the files you selected are included.')
    } catch (cause) { setError(errorText(cause, 'Could not create the link.')); if (cause.status === 409) await preview.refetch() }
    finally { setBusy('') }
  }
  async function copy() {
    try { await navigator.clipboard.writeText(created.copy_url); setNotice('Link copied.') }
    catch { setNotice('Select and copy the link below. Your browser did not allow automatic copying.') }
  }
  async function stop(id) {
    if (busy) return
    setBusy(id); setError('')
    try {
      await projectCopyRequest(`/shares/${encodeURIComponent(id)}`, { method: 'DELETE' })
      if (created?.id === id) setCreated(null)
      setConfirmStop(''); setNotice('Link stopped. Copies already saved remain with their recipients.')
      await shares.refetch()
    } catch (cause) { setError(errorText(cause, 'Could not stop that link.')) }
    finally { setBusy('') }
  }
  return <div className="project-copy">
    <section className="project-copy__part">
      {preview.isPending && <p role="status">Loading project files…</p>}
      {preview.isError && <LoadError error={preview.error} otherwise="Couldn’t read this project’s files." onRetry={preview.refetch} />}
      {preview.data && <>
        <p className="project-copy__boundary">Anyone with the link can keep a copy. Check files for private information.</p>
        {!files.length && <p>There are no files available to share.</p>}
        {(files.length > 0 || preview.data.left_out?.length > 0) && <div className="settings-list">{files.length > 0 && <SettingsFold title={`Files · ${selected.length} selected · ${copyByteLabel(selectedBytes)}`}>
          <div className="project-copy__files">{files.map(file => <label key={file.path}><input type="checkbox" checked={selected.includes(file.path)} disabled={!!busy} onChange={() => toggle(file.path)} /><span>{file.path}</span><small>{copyByteLabel(file.size)}</small></label>)}</div>
        </SettingsFold>}
        {preview.data.left_out?.length > 0 && <SettingsFold title={`Never included · ${preview.data.left_out.length}${preview.data.left_out_more ? '+' : ''}`}>
          <p className="settings-item-panel__text">These are skipped. Every file you select is copied as it is, so check what’s inside for passwords and keys.</p>
          <ul className="project-copy__left-out">{preview.data.left_out.map(path => <li key={path}>{path}</li>)}{preview.data.left_out_more && <li>and more</li>}</ul>
        </SettingsFold>}</div>}
        <Button disabled={!!busy || !selected.length} onClick={create}>{busy === 'create' ? 'Creating link…' : 'Create copy link'}</Button>
        <small>Files only—no chats or app data. Link expires in 7 days.</small>
      </>}
    </section>
    {created && <section className="project-copy__part project-copy__result"><h3>Your copy link</h3><p>Expires: {formatDateTime(created.expires_at)}.</p><label htmlFor="project-copy-link">Share this link</label><input id="project-copy-link" className="m-input" readOnly value={created.copy_url} onFocus={event => event.target.select()} /><Button variant="outline" onClick={copy}><Copy width={16} height={16} /> Copy link</Button></section>}
    {error && <p className="project-copy__error" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {(shares.isPending || shares.isError || shares.data?.length > 0) && <section className="project-copy__part"><h3>Copy links</h3>
      {shares.isPending && <p role="status">Loading links…</p>}
      {shares.isError && <LoadError error={shares.error} otherwise="Couldn’t load your copy links." onRetry={shares.refetch} />}
      {(shares.data || []).map(share => {
        const ended = share.revoked_at || parseApiTimestamp(share.expires_at) <= Date.now()
        return <div key={share.id} className="project-copy__share"><div><strong>Created {formatDateTime(share.created_at)}</strong><small>{share.revoked_at ? 'Stopped' : ended ? 'Expired' : `Expires: ${formatDateTime(share.expires_at)}`}</small></div>
          {!ended && (confirmStop === share.id ? <div><p>Stop new copies from this link? Existing copies won’t change.</p><Button size="sm" variant="outline" color="danger" disabled={!!busy} onClick={() => stop(share.id)}>Stop link</Button><Button size="sm" variant="outline" disabled={!!busy} onClick={() => setConfirmStop('')}>Keep link</Button></div> : <Button size="sm" variant="outline" disabled={!!busy} onClick={() => setConfirmStop(share.id)}>Stop sharing</Button>)}
        </div>
      })}
    </section>}
  </div>
}
