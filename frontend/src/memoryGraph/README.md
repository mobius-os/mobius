# The memory graph

One graph for a project's Memory page and the Memory app, so a change here
reaches both.

- **Projects** import it from this folder
  (`components/Projects/notes/NotesGraph.jsx`). They do not need the Memory app.
- **Mini-apps** import it by name, and the app compiler bundles it into the app
  (`memory_graph_path()` in `backend/app/app_compile_contract.py`):

  ```jsx
  import { MemoryGraphRenderer, PALETTE } from '@mobius/memory-graph'
  ```

  An app keeps the graph it was built with until its next apply. To rebuild
  every installed app at once, raise `COMPILED_RUNTIME_ARTIFACT_REVISION`.

The page around it gives it a size and styles its `mg-graph-canvas`,
`mg-graph-controls`, `mg-graph-control` and `mg-sr-only` classes. What `index.js`
exports is used by installed apps: add to it freely, but do not rename or remove.
