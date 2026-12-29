---
name: "connect"
description: "Run work on a laptop, workstation, server, or cluster paired in Settings › Devices."
---

# Run work on a paired machine

Local shell calls run inside Möbius. Use `mach` for a machine paired in
Settings › Devices; it sends one self-contained command and returns the remote
output and exit status. If `mach` is not found, call `"$SCRIPTS_DIR/mach"`.

## The three useful forms

```bash
mach --list
mach -m "My machine" -d 'Check the system version' 'uname -a'
mach -m "My machine" -d 'See what changed in the app' -C /srv/app 'git status --short'
mach -m "My machine" -- '--command-that-looks-like-a-mach-option'
```

Keep only genuinely simple commands inline. For loops, JSON, templates, nested
quotes, substitutions, or several steps, use a literal script from the first
attempt:

```bash
mach -m "My machine" -d 'List the app containers and settings' -C /srv/app --script --shell bash <<'MACH'
set -euo pipefail
docker compose ps --format json
for file in config/*.json; do
  printf '%s\n' "$file"
done
MACH
```

The quoted `MACH` delimiter prevents the local shell from expanding the body.
`mach` carries it literally to the selected remote shell, so do not add a local
`/bin/bash -lc` wrapper or manually escape the whole program. `--script`
defaults to `sh` on POSIX and PowerShell on Windows; use `--shell bash` only for
Bash syntax. Scripts cross the current runner through a literal data boundary;
Möbius rejects obsolete runners, and Settings › Devices shows their machines an
in-place update command. `-C` is an exact absolute path on the remote machine.
Use `--` to end `mach` option parsing when the remote command itself begins
with a dash.

Authenticated calls connect directly to the configured Möbius address. `mach`
ignores proxy environment variables and refuses redirects rather than risking
forwarding owner authorization to another destination.

## Operating rules

- Always describe the command with `-d` in a few plain words, such as
  `-d 'Check free disk space'`. It is the only thing that names the command in
  the partner's list in Settings › Devices, because the command's own text is
  never saved. It is saved, so never put a secret in it.
- Always pass `-m`; resolve it once with `--list`, state the chosen machine,
  and reuse the same name throughout the task.
- Calls have no remembered machine, directory, or environment. Use `-C` and a
  script rather than a growing `cd … && …` one-liner.
- Batch related inspection, but keep failures legible. Label important guards
  instead of relying on a silent `test` under `set -e`.
- Every command has a time limit: 60 seconds unless you pass `-t <seconds>`
  (anything up to a year). At the limit the machine terminates the command and
  its whole process tree, reported as exit 124. Before starting anything slower
  than a quick inspection — builds, deploys, installs, downloads, test suites —
  pass a generous `-t` up front; a killed build is not a partial success.
- Output streams while the command runs. If your tool kills `mach` before the
  command finishes, the command keeps running: `mach -m <machine>
  --commands` lists running ids and `mach -m <machine> --attach <id>`
  resumes with its latest output and exit status. Attach instead of starting
  the work again. For work longer than your tool-call limit, expect to attach.
- A machine with a current runner runs several commands at once, so you can
  inspect it while a long command runs. Each command is independent; Möbius
  never queues one behind another. Coordinate conflicting work yourself — two
  deploys on the same machine still conflict.
- An older runner runs one command at a time and answers busy instead; its
  machine shows an update command in Settings › Devices.
- Read-only inspection needs no extra approval. Destructive, irreversible,
  paid, or externally visible actions still require the partner's explicit
  confirmation.
- Ctrl-C (SIGINT) asks the runner to stop the exact command and its process
  tree; being killed does not. Ctrl-C while attached only stops following.
  Before re-running work you stopped, confirm with `--commands` that it is no
  longer running.

- When another Möbius granted this one access with **Full access**, commands
  on that machine already carry its agent sign-in:
  `mach -m "Their Möbius" -d 'Check its status' 'mapi /api/platform/status'` calls *that* instance's API as its
  agent. Full access is broad API authority, not a human browser login. Ordinary
  cards an authenticated agent can read may be answered through their exact
  current-card endpoint; sealed input and human-only actions keep their own rules.

For sustained work made up of many remote commands, prefer a coding agent
running directly on that machine rather than turning `mach` into a high-latency
interactive shell.

## Complete output and uncertain delivery

Use `mach -m "My machine" --output <id>` for retained full text;
`--attach` intentionally begins with the latest portion. The server retains
numbered output privately with finished request identity, independently of the
short final preview. No automatic history deletion is enabled; intentional host
removal also removes its output. Save needed output before disconnecting.

Never rerun uncertain work under a new ID merely because a response was lost.
Use `--commands`, `--attach`, or `--output` with the original ID first. The original
admission deadline bounds retries; an unknown expired submission does not become
fresh execution. Pending output survives network outages but not runner-process
death; binary byte fidelity is not promised. An incomplete-output notice is not
evidence that the command itself failed.
