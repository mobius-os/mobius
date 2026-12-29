// A project's notes as its Memory page shows them: the graph the server reads
// from the files (backend project_notes.graph), with each topic's colour.

import { formatProjectDate } from '../../../lib/relativeTime.js'
import { PALETTE, buildLocalGraphData } from '../../../memoryGraph/nodes.js'

// The overview wears the theme's accent; each topic and its notes, a colour of
// their own.
export const HUB_COLOR = 'var(--accent)'
const LINK = /\[\[\s*([^\]|#\n]+?)\s*(?:#[^\]|\n]*)?(?:\|\s*([^\]\n]+?)\s*)?\]\]/g

export const isNotePath = (path, notesFolder = '.mobius/memory') => path.startsWith(`${notesFolder}/`)

const fileName = path => path.split('/').pop().replace(/\.md$/, '')

// How links name a note, as the server matches them (project_notes._key).
const linkKey = name => fileName(name.trim()).toLowerCase().replace(/[\s_]+/g, '-')

export function notesModel(data, draftPaths = []) {
  const known = new Set(data.nodes.map(node => node.path))
  // A note with unsaved text that is gone (removed or renamed meanwhile)
  // stays listed until its text is saved or discarded.
  const gone = draftPaths.filter(path => !known.has(path)).map(path => ({
    id: fileName(path), path, title: fileName(path), type: 'note', topics: [], updated: '',
    description: 'This note was removed or renamed. Open it to save or copy your text.',
  }))
  const topics = data.nodes.filter(node => node.type === 'topic')
    .sort((a, b) => a.title.localeCompare(b.title))
  const colorOfTopic = new Map(topics.map((topic, index) => [topic.id, PALETTE[index % PALETTE.length]]))
  const nodes = [...data.nodes, ...gone].map(node => ({
    ...node,
    color: node.type === 'overview' ? HUB_COLOR : colorOfTopic.get(node.type === 'topic' ? node.id : node.topics[0]) ?? null,
  }))
  const byId = new Map(nodes.map(node => [node.id, node]))
  const linked = new Map(nodes.map(node => [node.id, new Set()]))
  for (const { source, target } of data.edges) {
    linked.get(source)?.add(target)
    linked.get(target)?.add(source)
  }
  // The same notes as the Memory app's graph names them. It sizes a dot by how
  // often its note was read; here the notes linked to it count.
  const graph = {
    nodes: nodes.map(({ id, title, type, topics: filed, color }) => ({ id, title, color, type: type === 'note' ? 'note' : 'moc', mocs: filed, access_count: linked.get(id).size })),
    links: data.edges,
  }
  return {
    nodes, graph, topics: topics.map(topic => ({ ...topic, color: colorOfTopic.get(topic.id) })), byId,
    byKey: new Map(nodes.map(node => [linkKey(node.id), node])),
    edges: data.edges,
    linkCount: id => linked.get(id)?.size ?? 0,
  }
}

// One note's neighbourhood: every note within `depth` links of it.
export const notesAround = ({ graph }, id, depth) => buildLocalGraphData({ nodes: graph.nodes, edges: graph.links }, id, depth)

// Notes are dated by the day, so the last week is told in days.
export function noteDate(updated, now = Date.now()) {
  const day = Date.parse(updated.slice(0, 10))
  const days = Math.floor(now / 86_400_000) - day / 86_400_000
  if (days === 0) return 'Today'
  return days === 1 ? 'Yesterday' : days > 1 && days < 7 ? `${days} days ago` : formatProjectDate(updated.slice(0, 10), now)
}

const byTitle = (a, b) => a.title.localeCompare(b.title)

// The list's rows by one column, `column` being title, links or updated.
export function sortedNotes({ nodes, linkCount }, column, descending) {
  const order = {
    title: byTitle,
    links: (a, b) => linkCount(a.id) - linkCount(b.id),
    updated: (a, b) => a.updated.localeCompare(b.updated),
  }[column]
  return [...nodes].sort((a, b) => (descending ? order(b, a) : order(a, b)) || byTitle(a, b))
}

// A note's text without its frontmatter, and without a first heading that
// only repeats its title.
export function noteBody(text, title) {
  const body = text.replace(/^---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/, '').trim()
  const heading = /^#\s+(.+)(?:\r?\n|$)/.exec(body)
  return heading && heading[1].trim() === title ? body.slice(heading[0].length).trim() : body
}

export const NOTE_LINK = '#note-'

// [[links]] as Markdown links to their notes; one that leads nowhere is plain
// text.
export function withNoteLinks(markdown, { byKey }) {
  return markdown.replace(LINK, (_whole, name, label) => {
    const note = byKey.get(linkKey(name))
    const text = (label || note?.title || name).replace(/([\\[\]])/g, '\\$1')
    return note ? `[${text}](${NOTE_LINK}${encodeURIComponent(note.id)})` : text
  })
}
