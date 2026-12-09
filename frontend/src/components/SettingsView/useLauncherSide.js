/* The launcher side this Möbius booted on: { available, side }, or null until known or when the check fails. The side is fixed for a whole boot, so one read per mount is enough. */
import { useEffect, useState } from 'react'
import { api, jsonOrThrow } from '../../api/client.js'

export default function useLauncherSide() {
  const [status, setStatus] = useState(null)
  useEffect(() => {
    let live = true
    api.platform.launcherSide().then(jsonOrThrow)
      .then(value => { if (live) setStatus(value) })
      .catch(() => {})
    return () => { live = false }
  }, [])
  return status
}
