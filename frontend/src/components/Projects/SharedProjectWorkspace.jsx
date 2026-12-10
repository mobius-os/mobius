import MemberProject from './MemberProject.jsx'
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
export default function SharedProjectWorkspace({ projectId, projectSeed, exit }) {
  return (
    <main className="project-share-tab">
      <MemberProject
        projectId={projectId}
        projectName={projectSeed?.name}
        onBack={exit?.onClick}
        backLabel={exit?.label}
        visible
        inFront
      />
    </main>
  )
}
