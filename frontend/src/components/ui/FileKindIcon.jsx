import { lazy, Suspense } from 'react'
import { FileDocument } from '@openai/apps-sdk-ui/components/Icon'
import { fileKind } from '../../lib/workspaceFile.js'
import './FileKindIcon.css'

// The shell's first download already holds the document icon; these two follow
// it, into space kept for them.
const lateIcon = kind => lazy(() => import('./fileKindArt.js')
  .then(art => ({ default: art[kind] }), () => ({ default: FileDocument })))
const ICONS = { image: lateIcon('image'), code: lateIcon('code') }

export default function FileKindIcon({ path, size = 16, className = '' }) {
  const kind = fileKind(path)
  const Icon = ICONS[kind] || FileDocument
  const box = { className: `file-kind ${className}`, 'data-kind': kind, width: size, height: size, 'aria-hidden': true }
  return <Suspense fallback={<svg {...box} />}><Icon {...box} /></Suspense>
}
