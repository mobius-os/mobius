// The owner's controls for the models this app provides (its manifest's
// `model_provider`): which of them the chat model picker shows, and whether
// one runs background tasks. Settings does not list an app's provider, so the
// app opens these from its own screen. The shell draws them over the app and
// makes the changes with the owner's session; the frame learns only that the
// sheet closed, and re-reads what it shows.
import { makeShellSheet } from './shellSheet.js'

export function makeModelControls() {
  const sheet = makeShellSheet({
    name: 'model-controls', unansweredCode: 'model_controls_unanswered', failure: 'Could not open the model controls.',
  })
  return { open: () => sheet.ask(), _destroy: sheet._destroy }
}
