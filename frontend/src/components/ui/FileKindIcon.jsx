import { FileCode, FileDocument, FileImage } from '@openai/apps-sdk-ui/components/Icon'
import { fileKind } from '../../lib/workspaceFile.js'
import './FileKindIcon.css'

const ICONS = { image: FileImage, code: FileCode }

export default function FileKindIcon({ path, size = 16, className = '' }) {
  const kind = fileKind(path)
  const Icon = ICONS[kind] || FileDocument
  return <Icon className={`file-kind ${className}`} data-kind={kind} width={size} height={size} aria-hidden="true" />
}
