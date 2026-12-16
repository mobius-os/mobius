# Game Studio — example Project app

A complete local example of an installable provider, not a built-in game type.
Once installed, it adds `Canvas game` to the types in the **New project** dialog
(the **New project** button on the Projects page), copies an editable scene into each new project,
and builds that scene into its own playable canvas Creation. No shell-specific
game code is needed.

Its launcher resolves `game` with `window.mobius.projects.templates()` so an
installation with a different local slug works unchanged. The manifest's
`kind: game` is only a label: the shell has no game glyph, so the type shows the
neutral folder icon.

See [the Project apps contract](../../../PROJECT-APPS.md). This example is
not installed automatically. Test it in a disposable instance, or intentionally
apply a copy when you want it as a real app. Never execute a live paid agent
request merely to smoke-test a template action; actions create reviewable drafts.
