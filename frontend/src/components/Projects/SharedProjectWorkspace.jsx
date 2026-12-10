import MemberProject from './MemberProject.jsx'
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
