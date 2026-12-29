// The Projects list and a project's ••• menu (projectDirectoryActionsMounted.test.js).
// A delete waits until `window.settleDelete(reason)`: with a reason it fails.
// `window.colored` lists colour changes. Content invented.
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectsDirectory from '../../components/Projects/ProjectsDirectory.jsx'
import '../../index.css'
import '../../components/Shell/Shell.css'

window.fetch = async () => Response.json([])
window.colored = []

function Projects() {
  const [projects, setProjects] = useState(['Garden', 'Kitchen'].map(name => ({
    id: name, name, color: '#3b82f6', created_at: '2026-01-02T10:00:00Z', updated_at: '2026-01-02T10:00:00Z',
  })))
  return <ProjectsDirectory
    projects={projects} templates={[]} status="ready" onOpen={() => {}} onRename={async () => {}} onPin={async () => {}}
    onColor={async (project, color) => { window.colored.push([project.name, color]) }}
    onDelete={project => new Promise((resolve, reject) => {
      window.settleDelete = reason => {
        if (reason) return reject(new Error(reason))
        setProjects(current => current.filter(row => row !== project))
        resolve()
      }
    })}
  />
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><Projects /></QueryClientProvider>,
)
