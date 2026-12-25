/* A result's icon: its kind's drawing on the disc projects have, tinted by
   what the result is made of. */
import { artifactPreviewKind } from '../../lib/projectArtifacts.js'
import ProjectArtifactIcon from './ProjectArtifactIcon.jsx'
import './ProjectIdentityIcon.css'

const APP_TONE = '#ec4899'
const OUTPUT_TONES = { html: '#3b82f6', pdf: '#a855f7', image: '#f97316' }
const OTHER_TONE = '#64748b'

export default function ArtifactIdentityIcon({ artifact, template, size = 36 }) {
  const tone = artifact?.builder === 'app' ? APP_TONE : OUTPUT_TONES[artifactPreviewKind(artifact)] || OTHER_TONE
  return (
    <span
      className="project-identity-icon project-identity-icon--disc"
      data-tinted="true"
      aria-hidden="true"
      style={{ '--project-icon-size': `${size}px`, '--project-icon-accent': tone }}
    >
      <ProjectArtifactIcon artifact={artifact} template={template} size={Math.round(size / 2)} />
    </span>
  )
}
