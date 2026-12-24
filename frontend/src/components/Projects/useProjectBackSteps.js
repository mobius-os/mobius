/* On a phone, Back steps back one level inside a project instead of leaving
   it. The project's drawer is the level Back returns to: a page inside Settings
   steps back to Settings, an open chat, file or result, or Settings itself
   (the drawer closed), to the drawer, Changes to Files, Files to the drawer's
   first level, and only from there does Back leave the project. The bar's Back
   button takes the same steps (the returned `stepBack`, null once the next
   step is out of the project).

   The project holds at most one entry in the shell's history
   (useHistoryDismiss) while it is deeper than the drawer's first level. Back
   consumes that entry and steps back one level; if a level is still left, the
   entry is pushed again. Explicit steps (the bar's Back button) only change the
   level, and the entry is released once none is left. A wide screen keeps its
   sidebar in view, so widening releases the entry without changing the level
   (with the finder above it, the shell steps over it later), and nothing is
   pushed while wide. The overlay in view keeps Back first: while the finder is
   open nothing is pushed above it, so narrowing under it arms the step once it
   closes. */
import { useEffect, useRef } from 'react'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'

export default function useProjectBackSteps({
  // A phone's layout.
  phone,
  // This project is the focused view; a project behind another screen pushes
  // nothing, and keeps an entry it already holds.
  inFront,
  // The finder is open above the project, holding its own entry.
  overlayOpen = false,
  drawerOpen,
  setDrawerOpen,
  filesIn,
  setFilesIn,
  // 'files' or 'changes': which level of Files.
  filesView,
  setFilesView,
  // A page inside Settings is in front, and the step back to Settings.
  settingsIn = false,
  leaveSettingsPage,
}) {
  const inChanges = filesIn && filesView === 'changes'
  const depth = (drawerOpen ? 0 : settingsIn ? 2 : 1) + (filesIn ? 1 : 0) + (inChanges ? 1 : 0)
  // Releasing consumes the entry without taking the step it stands for.
  const releasingRef = useRef(false)
  const stepBack = () => {
    if (!drawerOpen && settingsIn) leaveSettingsPage()
    else if (!drawerOpen) setDrawerOpen(true)
    else if (inChanges) setFilesView('files')
    else if (filesIn) setFilesIn(false)
  }
  const { open: holdStep, close } = useHistoryDismiss(() => {
    if (!releasingRef.current) stepBack()
  })
  useEffect(() => {
    if (phone && depth > 0) {
      if (inFront && !overlayOpen) holdStep()
      return
    }
    releasingRef.current = true
    try { close() } finally { releasingRef.current = false }
  }, [phone, inFront, overlayOpen, depth, holdStep, close])
  return phone && depth > 0 ? stepBack : null
}
