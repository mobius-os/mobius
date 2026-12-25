/* The line drawing for a kind of project; an unfamiliar Project app keeps the folder. */
import Blocks from 'lucide-react/dist/esm/icons/blocks.mjs'
import ChartLine from 'lucide-react/dist/esm/icons/chart-line.mjs'
import FileText from 'lucide-react/dist/esm/icons/file-text.mjs'
import Folder from 'lucide-react/dist/esm/icons/folder.mjs'
import FolderGit2 from 'lucide-react/dist/esm/icons/folder-git-2.mjs'
import Gamepad2 from 'lucide-react/dist/esm/icons/gamepad-2.mjs'
import Globe from 'lucide-react/dist/esm/icons/globe.mjs'
import Presentation from 'lucide-react/dist/esm/icons/presentation.mjs'
import Sigma from 'lucide-react/dist/esm/icons/sigma.mjs'
import Table2 from 'lucide-react/dist/esm/icons/table-2.mjs'
import { defaultProjectName, projectTypeKind } from '../../lib/projectTypes.js'

export { defaultProjectName }

// One family, so every kind has the same line weight. A project's own results
// use these same drawings (ProjectArtifactIcon).
export const PROJECT_TYPE_DRAWINGS = {
  document: FileText,
  game: Gamepad2,
  github: FolderGit2,
  latex: Sigma,
  'mini-app': Blocks,
  sheet: Table2,
  slides: Presentation,
  visualization: ChartLine,
  web: Globe,
}

export default function ProjectTypeIcon({ value, size = 20, strokeWidth = 1.75, ...props }) {
  const Icon = PROJECT_TYPE_DRAWINGS[projectTypeKind(value)] || Folder
  return <Icon size={size} strokeWidth={strokeWidth} {...props} />
}
