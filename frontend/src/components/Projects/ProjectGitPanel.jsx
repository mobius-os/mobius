import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import ArrowDown from 'lucide-react/dist/esm/icons/arrow-down.mjs'
import ArrowUp from 'lucide-react/dist/esm/icons/arrow-up.mjs'
import ExternalLink from 'lucide-react/dist/esm/icons/external-link.mjs'
import Github from 'lucide-react/dist/esm/icons/folder-git-2.mjs'
import RefreshCw from 'lucide-react/dist/esm/icons/refresh-cw.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import { projectRemote } from '../../api/projectRemote.js'
import { remoteSyncActions, remoteSyncPresentation } from '../../lib/projectGit.js'
import { prepareProjectContribution } from '../../lib/projectContribution.js'
import { linkedProjectAppId } from '../../lib/appSourceProject.js'
import { errorText } from '../../lib/errorText.js'
import Spinner from '../ui/Spinner.jsx'
import Button from '../ui/Button.jsx'
import Notice from '../ui/Notice.jsx'
import SettingsFold from '../SettingsView/SettingsFold.jsx'
import LoadError from './LoadError.jsx'
import './ProjectGitPanel.css'

// The page's state on Möbius's status card.
const NOTICE_TONES = { ready: 'success', warn: 'warning' }

// Project settings' History and GitHub page. A contribution chat opens as its
// own tab.
export default function ProjectGitPanel({ project, onOpenChat }) {
  const preparationIntent = useRef(null)
  const queryClient = useQueryClient()
  const [repository, setRepository] = useState('')
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [pushReview, setPushReview] = useState(false)

  const statusQuery = useQuery({
    queryKey: ['projects', 'git', project.id, 'remote'],
    queryFn: async () => jsonOrThrow(
      await api.projects.remoteStatus(project.id), 'GitHub status failed:',
    ),
    refetchInterval: 15_000,
  })
  const status = statusQuery.data || null
  const summary = remoteSyncPresentation(status)
  const actions = remoteSyncActions(status)
  useEffect(() => { setPushReview(false) }, [status?.repository, status?.head, status?.push_branch, status?.ahead, status?.behind, status?.dirty])

  async function prepare() {
    if (busy) return
    setBusy('prepare'); setError(''); setNotice('')
    try {
      // Keep this exact intent across a failed response; remounting starts a new request.
      preparationIntent.current ||= crypto.randomUUID()
      const chat = await prepareProjectContribution(api, project, preparationIntent.current)
      await queryClient.invalidateQueries({ queryKey: ['chats'] })
      onOpenChat?.(chat)
    } catch (cause) {
      setError(errorText(cause, 'Could not prepare this Project privately.'))
    } finally { setBusy('') }
  }

  async function connect(event) {
    event.preventDefault()
    const target = repository.trim()
    if (!target || busy) return
    setBusy('connect'); setError(''); setNotice('')
    try {
      await jsonOrThrow(
        await projectRemote.connect(project.id, target), 'Connection failed:',
      )
      await statusQuery.refetch()
      setNotice('GitHub repository connected. Fetch to compare its branch.')
    } catch (cause) {
      setError(errorText(cause, 'Could not connect that repository.'))
    } finally { setBusy('') }
  }

  async function run(action) {
    if (busy || !status) return
    setBusy(action); setError(''); setNotice('')
    if (action !== 'push') setPushReview(false)
    try {
      const response = action === 'fetch'
        ? await projectRemote.fetch(project.id)
        : action === 'pull'
          ? await projectRemote.pull(project.id, status.head)
          : await projectRemote.push(project.id, status.head, status.push_branch, status.repository)
      const next = await jsonOrThrow(response, `${action} failed:`)
      await statusQuery.refetch()
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['projects', 'files', project.id] }),
        queryClient.invalidateQueries({ queryKey: ['projects', 'git', project.id] }),
      ])
      setNotice(action === 'fetch' ? 'GitHub comparison refreshed.' : action === 'pull' ? 'Incoming commits applied by fast-forward.' : 'Reviewed commits pushed to GitHub.')
      if (action === 'push') setPushReview(false)
      return next
    } catch (cause) {
      setError(errorText(cause, `Could not ${action} this project.`))
      return null
    } finally { setBusy('') }
  }

  return (
    <div className="project-git">
        <div className="project-git__body">
          {statusQuery.isLoading ? <p className="project-git__empty" role="status">Reading GitHub status…</p> : statusQuery.isError ? <LoadError error={statusQuery.error} otherwise="GitHub status is unavailable." onRetry={statusQuery.refetch} /> : <>
            <Notice tone={NOTICE_TONES[summary.tone]} title={summary.title}><p>{summary.copy}</p></Notice>

            {!status?.connected ? <section>
              <div className="project-git__section-head"><h3>Connect repository</h3><span>Owner only</span></div>
              <form className="project-git__connect" onSubmit={connect}>
                <label htmlFor="project-git-repository">GitHub repository</label>
                <div className="m-input-box"><Github size={16} /><input id="project-git-repository" value={repository} maxLength={200} placeholder="owner/repository" onChange={event => setRepository(event.target.value)} /></div>
                <Button type="submit" size="lg" disabled={busy === 'connect' || !repository.trim()}>{busy === 'connect' ? 'Connecting…' : 'Connect repository'}</Button>
              </form>
              {!status?.github_connected && <p className="project-git__boundary">GitHub sign-in is not connected yet. You can attach the repository now, but Fetch and Push stay locked until you connect GitHub in Möbius Settings, under Accounts.</p>}
            </section> : <>
              <section className="project-git__guidance">
                <h3>Propose changes</h3>
                <p>Prepare a private review in Contribute. Nothing is sent to GitHub until you approve the exact PR.</p>
                {linkedProjectAppId(project) ? <Button disabled={!!busy || !onOpenChat} onClick={() => void prepare()}>{busy === 'prepare' ? 'Starting preparation…' : 'Prepare PR'}</Button> : <p>Private PR preparation currently supports Projects linked to an installed app.</p>}
              </section>
              <section>
                <div className="settings-list"><div className="settings-item settings-item--icon-row">
                  <span className="settings-item__icon" aria-hidden="true"><Github size={18} /></span>
                  <span className="settings-item__body"><strong className="settings-item__title">{status.repository}</strong><span className="settings-item__sub">{status.branch || 'Detached'}{status.head ? ` · ${status.head}` : ''}</span></span>
                  <a className="project-git__open" href={status.web_url} target="_blank" rel="noopener noreferrer" aria-label={`Open ${status.repository} on GitHub`}><ExternalLink size={15} /></a>
                </div></div>
                <div className="project-git__counts" aria-label="Synchronization counts">
                  <span><ArrowUp size={14} /><strong>{status.ahead || 0}</strong><small>outgoing</small></span>
                  <span><ArrowDown size={14} /><strong>{status.behind || 0}</strong><small>incoming</small></span>
                </div>
                <div className="settings-list"><SettingsFold title="Direct branch sync">
                <div className="project-git__actions">
                  <Button variant="outline" disabled={!!busy || !actions.fetch} onClick={() => void run('fetch')}>{busy === 'fetch' ? <Spinner size={14} /> : <RefreshCw size={14} />}{busy === 'fetch' ? 'Fetching…' : 'Fetch'}</Button>
                  <Button variant="outline" disabled={!!busy || !actions.pull} onClick={() => void run('pull')}><ArrowDown size={14} />{busy === 'pull' ? 'Pulling…' : 'Pull'}</Button>
                  <Button disabled={!!busy || !actions.push} aria-expanded={pushReview} onClick={() => setPushReview(true)}><ArrowUp size={14} />{busy === 'push' ? 'Pushing…' : 'Review & push'}</Button>
                </div>
                {pushReview && <div className="project-git__push-review" role="group" aria-label="Confirm GitHub push">
                  <div><strong>Publish {status.ahead} {status.ahead === 1 ? 'commit' : 'commits'}?</strong><p>Destination: <code>{status.repository}:{status.push_branch}</code>. Uncommitted changes stay local; anything already committed, including generated output, is published.</p></div>
                  <div><Button variant="outline" disabled={!!busy} onClick={() => setPushReview(false)}>Cancel</Button><Button disabled={!!busy} onClick={() => void run('push')}>{busy === 'push' ? 'Pushing…' : `Push ${status.ahead}`}</Button></div>
                </div>}
                </SettingsFold></div>
              </section>

              {status.commits?.length > 0 && <section>
                <div className="project-git__section-head"><h3>Outgoing commits</h3><span>{status.commits.length}{status.ahead > status.commits.length ? ` of ${status.ahead}` : ''}</span></div>
                <div className="project-git__commits">{status.commits.map(commit => <div key={commit.id}><code>{commit.id}</code><span>{commit.subject}</span></div>)}</div>
                <p className="project-git__review-note">Push publishes every outgoing commit in full, including the project’s Memory and any generated output already committed. Uncommitted changes stay local.</p>
              </section>}
            </>}
          </>}
          {notice && <p className="settings-message" role="status">{notice}</p>}
          {error && <p className="projects-error" role="alert">{error}</p>}
        </div>
    </div>
  )
}
