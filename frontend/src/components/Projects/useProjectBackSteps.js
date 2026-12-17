/* On a phone, Back steps back one level inside a project instead of leaving
   it. The project's drawer is the level Back returns to: an open chat, file or
   result (the drawer closed) steps back to the drawer, Changes to Files, Files
   to the drawer's first level, and only from there does Back leave the
   project. Each level deeper than that first one holds one entry in the
   shell's history (useHistoryDismiss), pushed in level order so Back consumes
   the deepest first. On a wide screen the sidebar is always in view, so
   nothing is pushed and the same operations simply change the level. */
import { useEffect } from 'react'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'

export default function useProjectBackSteps({
  // A phone's layout with this project in front.
  phone,
  drawerOpen,
  setDrawerOpen,
  filesIn,
  setFilesIn,
  // 'files' or 'changes': which level of Files.
  filesView,
  setFilesView,
}) {
  // Closing the screen's step is opening the drawer: the menu button takes
  // the same step Back does.
  const { open: pushScreen, close: openDrawer } = useHistoryDismiss(() => setDrawerOpen(true))
  const { open: pushFiles, close: leaveFiles } = useHistoryDismiss(() => { setFilesView('files'); setFilesIn(false) })
  const { open: pushChanges, close: leaveChanges } = useHistoryDismiss(() => setFilesView('files'))
  const inChanges = filesIn && filesView === 'changes'
  // Declared in level order: a project restored at Changes with its drawer
  // closed pushes Files, Changes, then the screen above them.
  useEffect(() => { if (phone && filesIn) pushFiles() }, [phone, filesIn, pushFiles])
  useEffect(() => { if (phone && inChanges) pushChanges() }, [phone, inChanges, pushChanges])
  useEffect(() => { if (phone && !drawerOpen) pushScreen() }, [phone, drawerOpen, pushScreen])
  // leaveFiles and leaveChanges are the drawer's own Back buttons.
  return { openDrawer, leaveFiles, leaveChanges }
}
