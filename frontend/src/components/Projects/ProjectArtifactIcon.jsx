/* The line drawing for a project's result: the one its kind of project uses. */
import Image from 'lucide-react/dist/esm/icons/image.mjs'
import { artifactVisualKind } from '../../lib/projectArtifacts.js'
import { PROJECT_TYPE_DRAWINGS } from './ProjectTypeIcon.jsx'

// No project type is a picture, so only a result needs that drawing.
const DRAWINGS = { ...PROJECT_TYPE_DRAWINGS, image: Image }

// `template` is the type of the project the result belongs to. A type without
// a drawing of its own leaves the result its output's drawing.
export default function ProjectArtifactIcon({ artifact, template, size = 18, strokeWidth = 1.75, ...props }) {
  const Drawing = DRAWINGS[artifactVisualKind(artifact, template)] || DRAWINGS[artifactVisualKind(artifact)]
  return <Drawing size={size} strokeWidth={strokeWidth} {...props} />
}
