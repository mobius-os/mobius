/* Settings › Devices › Devices you control: the paired list, adding one
   (which opens its row on the pairing command), and every action on a device. */
import { useEffect, useState } from 'react'
import { Plus } from '@openai/apps-sdk-ui/components/Icon'
import { apiFetch } from '../../api/client.js'
import { commandPath, pairingExpired, removalOf } from '../../lib/devices.js'
import ActionFailure from './ActionFailure.jsx'
import DeviceRow from './DeviceRow.jsx'
import { failureMessage, serverRefusal } from './useKeyedActions.js'

const DEFAULT_NAME = 'My device'
const BUTTON = 'settings__btn settings__btn--outline settings__btn--sm'
const json = body => ({ headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })

function AddDevice({ adding, locked, failure, onAdd, onCancel }) {
  const [name, setName] = useState(DEFAULT_NAME)
  // An earlier form's failure is not this one's.
  const [tried, setTried] = useState(false)
  return (
    <form className="settings-item settings-item--block devices-form" onSubmit={event => { event.preventDefault(); setTried(true); onAdd(name.trim() || DEFAULT_NAME) }}>
      <div className="devices-form__line">
        <label className="settings-field">
          <span className="settings-field__label">Name</span>
          <input className="settings-input" value={name} maxLength={80} autoFocus placeholder="My MacBook" onChange={event => setName(event.target.value)} />
        </label>
        <button type="button" className={BUTTON} onClick={onCancel} disabled={adding}>Cancel</button>
        <button type="submit" className="settings__btn settings__btn--sm" disabled={adding || locked}>{adding ? 'Adding…' : 'Continue'}</button>
      </div>
      <ActionFailure place="form" message={tried && failure} />
    </form>
  )
}

export default function DevicesGroup({ hosts, tails, action, confirm }) {
  const [adding, setAdding] = useState(false)
  const [expandedId, setExpandedId] = useState(null)
  // Pairing commands shown this visit, by device: { [id]: pairing }.
  const [pairings, setPairings] = useState({})
  // The latest runner update result per device: { [id]: result }.
  const [updates, setUpdates] = useState({})
  const locked = hosts.status !== 'ready'
  const { run, pending, failureOf } = action

  const showPairing = (id, replace = false) => run(`pairing:${id}`, async () => {
    const response = await apiFetch(`/connect/hosts/${id}/pairing`, replace ? { method: 'POST' } : {})
    if (!response.ok) throw await serverRefusal(response)
    const pairing = await response.json()
    setPairings(current => ({ ...current, [id]: pairing }))
  }, replace
    ? 'Couldn’t confirm that a new command was made, so this one may or may not still work. Try making a new one again.'
    : 'Couldn’t show the pairing command.')

  // An unpaired device's row opens on a command that still works; a paired one no longer needs it.
  const expanded = hosts.items.find(host => host.id === expandedId)
  useEffect(() => {
    if (expanded && !expanded.paired && (!pairings[expanded.id] || pairingExpired(pairings[expanded.id]))) showPairing(expanded.id)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expanded?.id, expanded?.paired])

  const add = name => run('add-device', async () => {
    const response = await apiFetch('/connect/hosts', { method: 'POST', ...json({ name }) })
    if (!response.ok) throw await serverRefusal(response)
    const pairing = await response.json()
    setPairings(current => ({ ...current, [pairing.id]: pairing }))
    setAdding(false)
    setExpandedId(pairing.id)
    await hosts.reload()
  }, 'Couldn’t confirm that the device was added. Check the list before adding it again.')

  const remove = async host => {
    const removal = removalOf(host)
    if (!await confirm({ title: removal.title, message: removal.message, confirmLabel: removal.confirm, tone: 'danger' })) return
    run(`remove:${host.id}`, async () => {
      const force = host.paired && !host.online ? '?force=true' : ''
      const response = await apiFetch(`/connect/hosts/${host.id}${force}`, { method: 'DELETE' })
      if (!response.ok && response.status !== 404) throw await serverRefusal(response)
      hosts.update(items => items.filter(item => item.id !== host.id))
      setExpandedId(null)
      await hosts.reload()
    }, `Couldn’t confirm that this device was ${host.online ? 'disconnected' : 'removed'}. Check the list before trying again.`)
  }

  // Resolves to the failure to show beside the name, or '' when saved.
  const rename = async (host, name) => {
    let failed = ''
    await run(`rename:${host.id}`, async () => {
      try {
        const response = await apiFetch(`/connect/hosts/${host.id}`, { method: 'PATCH', ...json({ name }) })
        if (!response.ok) throw await serverRefusal(response)
        const saved = await response.json()
        hosts.update(items => items.map(item => item.id === host.id ? { ...item, name: saved.name || name } : item))
      } catch (cause) {
        failed = failureMessage(cause, 'Couldn’t confirm the new name. Try again.')
      }
    })
    return failed
  }

  const stop = async (host, command) => {
    if (!await confirm({
      title: 'Stop this command?', message: `${command.label || 'The command'} and every process it started on ${host.name} are stopped.`,
      confirmLabel: 'Stop', tone: 'danger',
    })) return
    run(`stop:${command.id}`, async () => {
      const response = await apiFetch(commandPath(host, command, 'cancel'), { method: 'POST' })
      if (!response.ok && response.status !== 404) throw await serverRefusal(response)
      await hosts.reload()
    }, 'Couldn’t confirm that this command was stopped. Check its status before trying again.')
  }

  // An update reports its outcome in the device's own details, not the page's message.
  const update = async host => {
    if (!await confirm({
      title: `Update the runner on ${host.name}?`, message: 'It restarts once the update is installed; commands running there keep going.',
      confirmLabel: 'Update',
    })) return
    run(`update:${host.id}`, async () => {
      setUpdates(current => ({ ...current, [host.id]: null }))
      let result
      try {
        const response = await apiFetch(`/connect/hosts/${host.id}/exec`, { method: 'POST', ...json({ cmd: host.update_command, timeout: 180, description: 'Update the runner' }), timeoutMs: 240_000 })
        if (!response.ok) {
          const refused = await serverRefusal(response)
          if (!refused.message) throw refused
          result = { hostId: host.id, code: refused.code, errorMessage: refused.message }
        } else {
          const answer = await response.json()
          result = { hostId: host.id, exitCode: answer.exit_code, outcome: answer.outcome }
        }
      } catch {
        // No answer: the runner itself shows whether the update went through.
        result = { hostId: host.id, outcome: 'lost' }
      }
      setUpdates(current => ({ ...current, [host.id]: result }))
      await hosts.reload()
    })
  }

  return (
    <section className="settings-group" aria-labelledby="devices-controlled-title">
      <div className="settings-group__head">
        <div className="settings-group__heading devices-heading">
          <h2 className="settings-group__title" id="devices-controlled-title">Devices you control</h2>
          <p className="settings-group__desc">Agents can run commands on these.</p>
        </div>
        {hosts.data && !adding && (
          <button type="button" className={`${BUTTON} settings-group__aside`} onClick={() => setAdding(true)} disabled={locked}>
            <Plus width={15} height={15} aria-hidden="true" />Add device
          </button>
        )}
      </div>
      {hosts.data ? (
        <div className="settings-list">
          {adding && <AddDevice adding={pending.includes('add-device')} locked={locked} failure={failureOf('add-device')} onAdd={add} onCancel={() => setAdding(false)} />}
          {hosts.items.map(host => (
            <DeviceRow key={host.id} host={host} expanded={expandedId === host.id}
              onToggle={() => setExpandedId(current => current === host.id ? null : host.id)}
              tails={tails} pairing={pairings[host.id] || null} locked={locked} pending={pending} failureOf={failureOf}
              updateResult={updates[host.id] || null}
              onStop={command => stop(host, command)} onUpdate={() => update(host)} onRemove={() => remove(host)}
              onRename={name => rename(host, name)} onShowPairing={() => showPairing(host.id)} onReplacePairing={() => showPairing(host.id, true)} />
          ))}
          {!adding && !hosts.items.length && (
            <div className="settings-item"><span className="settings-item__sub settings-item__sub--wrap">No devices yet. Add one to let agents work on it.</span></div>
          )}
        </div>
      ) : (
        <div className="settings-list" aria-busy="true">
          <div className="settings-item settings-item--icon-row"><span className="settings-item__sub">{hosts.status === 'failed' ? hosts.error?.message : 'Loading…'}</span></div>
        </div>
      )}
    </section>
  )
}
