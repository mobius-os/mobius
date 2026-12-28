import { useLayoutEffect, useState } from 'react'
import MemberProject from './MemberProject.jsx'
import { DESKTOP_DENSITY_CLASS, DESKTOP_DENSITY_MEDIA } from '../../lib/desktopDensity.js'
import { stripH } from '../Shell/paneModel.js'
// This tab has no Möbius shell around it, so it loads the shell styles the
// project screen is drawn with (its sidebar rows, tab strip and chat), to
// look exactly as it does for the owner.
import '../Shell/Shell.css'
import '../Shell/workspace.css'
import '../Drawer/Drawer.css'
import '../ChatView/ChatView.css'
import './Projects.css'
import './ProjectShare.css'

// A member's tab on the owner's Möbius (ProjectShare, someone invited by
// link): the same project screen the owner and @handle members use
// (MemberProject), filling the tab. `projectSeed` is the project as joining
// returned it; `exit` ({ label, onClick }) leaves the project.
// The tab is all a link member has, so nothing in it is a Back: leaving is
// offered by name, in the project's Settings › People (and on the screen a
// project that can't open shows), never as the sidebar's back chevron.
// No shell owns this tab's history (HistoryDismissProvider), so the browser's
// Back leaves the page rather than stepping back inside the project
// (useProjectBackSteps) or closing its finder; the project's own buttons do.
export default function SharedProjectWorkspace({ projectId, projectSeed, exit }) {
  // The owner's Möbius window reads at its desktop density (Shell.jsx), and
  // the shell publishes its tab strip height; this tab does both, so the
  // project's sidebar text and tab strip are the owner's sizes.
  if (typeof document !== 'undefined') document.documentElement.classList.add(DESKTOP_DENSITY_CLASS)
  const [stripHeight, setStripHeight] = useState(() => stripH())
  useLayoutEffect(() => {
    const root = document.documentElement
    root.classList.add(DESKTOP_DENSITY_CLASS)
    const media = window.matchMedia?.(DESKTOP_DENSITY_MEDIA)
    const follow = () => setStripHeight(stripH())
    follow()
    media?.addEventListener?.('change', follow)
    return () => {
      media?.removeEventListener?.('change', follow)
      root.classList.remove(DESKTOP_DENSITY_CLASS)
    }
  }, [])
  return (
    <main className="project-share-tab" style={{ '--shell-tabstrip-height': `${stripHeight}px` }}>
      <MemberProject
        projectId={projectId}
        projectName={projectSeed?.name}
        onLeave={exit?.onClick}
        // Opening a Result in a new tab goes to the owner's /shell/, which
        // this tab's project-only access cannot use.
        allowOpenInNewTab={false}
        visible
        inFront
      />
    </main>
  )
}
