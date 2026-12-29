/* A project's notes, drawn by the memory graph (src/memoryGraph). This only
   gives it a size, the colours and what a click does. */
import { useEffect, useRef, useState } from 'react'
import { MemoryGraphRenderer, cssVar } from '../../../memoryGraph/index.js'
import { HUB_COLOR } from './notesModel.js'

// A canvas cannot read a colour written as a CSS variable.
const canvasColor = node => (node.color === HUB_COLOR ? cssVar('--accent') : node.color)

/** `graph` is a notesModel's; `litId` highlights one note and its links from
 *  outside the graph; `local` is one note's neighbourhood. */
export default function NotesGraph({ graph, litId = null, selectedId = null, local = false, onOpen }) {
  const boxRef = useRef(null)
  const [size, setSize] = useState({ width: 0, height: 0 })
  const [hoverId, setHoverId] = useState(null)
  useEffect(() => {
    const observer = new ResizeObserver(([entry]) => setSize({ width: Math.round(entry.contentRect.width), height: Math.round(entry.contentRect.height) }))
    observer.observe(boxRef.current)
    return () => observer.disconnect()
  }, [])
  return (
    <div ref={boxRef} className="notes-graph">
      {size.width > 0 && size.height > 0 && (
        <MemoryGraphRenderer
          graphData={graph}
          {...size}
          mode={local ? 'local' : 'global'}
          selectedId={selectedId}
          hoverId={hoverId ?? litId}
          colorForNode={canvasColor}
          onNodeClick={node => onOpen(node.id)}
          onNodeHover={node => setHoverId(node?.id ?? null)}
        />
      )}
    </div>
  )
}
