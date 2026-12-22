# Platform reference

Rarely needed platform facts: why the app container has no Docker and how
external Recovery works, host-owned container replacement, where chat, app, and
storage files live, and how to view an app directly. Open only the section the
current task needs; everyday activation and restarts are in
`platform-maintenance`.

---

## The container boundary and external Recovery

The normal Möbius app container intentionally has no Docker daemon or CLI and
does not mount the host's Docker socket. `sudo` grants root inside that
container only. Treat Docker's absence there as an expected trust boundary,
not a broken dependency, and don't try to add Docker: the CLI alone has no
daemon, and a socket or privileged daemon would cross into host authority.

Recovery is not a daemon, listener, alternate boot mode, or second process
inside Möbius. If the interface is unavailable, ask the partner to use their
deployment's Recovery path:

- **Managed deployment:** open **Recovery** from the deployment's card in the
  service that launched it. It opens a temporary root shell into the live
  Möbius container from outside, and is removed when the session ends.
- **Self-hosted:** the operator already owns the host and can attach directly:

  ```bash
  docker compose exec -u 0 app bash
  ```

Either way the shell attaches to the normal live container; there is no
separate Recovery boot profile. Never try to start or repair an in-container
Recovery service; none should exist.

That shell runs as root, so plain `git` refuses the owner's repositories
("dubious ownership"). Save a repair with `pm-commit`, which commits as the
repository's owner; never add `safe.directory` as root, which leaves
root-owned objects that break later commits. Uncommitted repairs still run, but
nothing records them for undo or a later update. The whole sequence:

```bash
START=$(runuser -u mobius -- git -C /data/platform rev-parse HEAD)
# …repair…
chown mobius:mobius <repaired paths and any new directories>
PM_COMMIT_ROOT=/data/platform pm-commit --from "$START" 'what and why' -- <paths>
```

The `chown` matters twice: `pm-commit` runs as the owner, so it cannot read a
root-only file, and a file left root-owned makes the next agent edit fail.

**A full data volume.** If Möbius will not start because `/data` is full,
delete the recovery reserve first; it always frees room for the boot to commit,
and the running server re-creates it once space is comfortable again:

```bash
rm -f /data/run/recovery-reserve
```

Then start Möbius and free space. While storage is critical, Möbius defers
every new turn; use **Continue anyway** on a chat paused for storage to let
its agent run and free the space.

If Möbius still will not start, or no agent can run, free more from the shell.
See what is large:

```bash
du -xh --max-depth=2 /data | sort -h | tail -20
```

These hold only temporary files, and Möbius recreates them. Delete them while
no chat or project build is running:

```bash
rm -rf /data/agent-scratch/*                # chats' temporary files
rm -rf /data/agent-browser-profiles/chat-*  # chats' browser copies
rm -rf /data/run/project-build-cache/*      # downloaded again by the next build
```

A chat paused in the middle of work loses its temporary files. Other browser
profiles may hold a sign-in, so keep them. Never delete `/data/db`,
`/data/cli-auth`, `/data/.vault`, `/data/.secret-key`, `/data/apps`,
`/data/shared`, `/data/chats` or `/data/platform`. Folders such as
`/data/contrib`, `/data/worktrees` and `/data/projects` can hold work that
exists nowhere else, so leave them for an agent or the owner to check.

## Host-owned container replacement

A container recreation is not an ordinary server restart. Use the Settings
replacement controller; never `docker restart` or force-recreate the container
by hand, because that bypasses the handoff that parks active chats and falls
back to manual Resume after boot.

---

## File locations

- Uploaded files: `/data/chats/{chat_id}/uploads/`
- Chat media: `/data/chats/{chat_id}/media/`
- Key vault: `/data/.vault/` (encrypted keys, grants, app requests, usage log),
  reached only through its socket via `/api/keys`; never edit its files.
  `/data/app-secrets/` holds only data from the retired per-app secret store.
- Per-app storage (numeric id): `/data/apps/{app_id}/<path>`
- Per-app source (slug): `/data/apps/{slug}/`
- Shared storage: `/data/shared/<path>`
- Compiled bundles: read the exact `compiled_path` from `GET /api/apps/{id}`
- Cron logs: `/data/cron-logs/`
- Owner service token: `/data/service-token.txt` (mode 0600)

Chat files are purged when their chat is permanently deleted after the
retention window. Put data that must outlive a chat in per-app or shared
storage.

## Viewing apps directly

Capture an app through the authenticated shell, which supplies the frame-init
message a standalone frame does not receive:

```bash
bash "$SCRIPTS_DIR/agent-screenshot.sh" --content-only /app/<id>
```

The frame URL is stable and cache-revalidated, but opening it alone normally
ends at “Loading timeout.” Use the authenticated capture helper or the live
shell.
