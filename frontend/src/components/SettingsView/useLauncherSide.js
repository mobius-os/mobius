/* The launcher side this Möbius booted on: { available, side }, or null until known or when the check fails. The side is fixed for a whole boot, so one read once `enabled` is true is enough; the page enables it when the account has loaded, so a failed first account load retries both together. */
import { useEffect, useState } from 'react'
import { api, jsonOrThrow } from '../../api/client.js'

export default function useLauncherSide(enabled) {
  const [status, setStatus] = useState(null)
  useEffect(() => {
    if (!enabled) return undefined
    let live = true
    api.platform.launcherSide().then(jsonOrThrow)
      .then(value => { if (live) setStatus(value) })
      .catch(() => {})
    return () => { live = false }
  }, [enabled])
  return status
}
