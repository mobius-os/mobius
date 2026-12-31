import { useEffect } from 'react'

// Boots native location tracking once per shell session (re-arming it after a
// reload when it was on in this app session, and flushing any queued
// positions). Tracking is started and stopped from the app that uses it,
// through the `location.tracking` capability. Safe to call from more than one
// place — the controller ignores repeat init calls. Its code follows the first
// paint: until this runs, the phone has nothing to deliver to this page.
export function useLocationBoot() {
  useEffect(() => {
    import('../lib/nativeLocation.js').then(({ initLocationTracking }) => initLocationTracking(), () => {})
  }, [])
}
