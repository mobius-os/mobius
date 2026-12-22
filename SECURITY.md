# Security

Mobius is a **single-owner, self-hosted** application. The threat model
assumes one trusted owner on their own device, with the primary risk
being external attackers reaching the public HTTPS endpoint.

## Hardened boundaries (technical enforcement)

- **Authentication:** bcrypt-12 password hashing, HS256 JWT (30-day expiry),
  rate-limited login (5/min per IP + global backoff after 10 failures).
- **First-owner setup:** a self-hosted instance with no owner requires a
  one-time setup code, printed to the server log and stored in
  `<data_dir>/setup-code` (mode 0600), so reaching the URL first cannot claim
  it. The code is deleted when the owner is created. Managed deployments bind
  their owner through managed sign-in instead.
- **PKCE OAuth:** Server-side token exchange for CLI provider auth.
  No client-side token exposure.
- **Encryption at rest:** keys in Settings › Keys are sealed with AES-GCM
  under the key vault's own master key (`.vault/master.key`), never under
  SECRET_KEY; connector credentials use Fernet keys derived from SECRET_KEY.
- **TLS and response headers:** Caddy auto-provisions HTTPS certificates, while
  the backend owns standard response headers and scoped document CSPs so direct
  Railway and self-hosted proxy paths cannot drift. The primary Caddy host
  passes policy through unchanged. Only the distinct service-gateway host keeps
  its topology-specific frame exception and fail-closed routing behavior.
- **CSP is origin policy, not the app authorization boundary:** platform shell
  documents, inert content (the default), the inert chat bootstrap, opaque app frames, packaged embeds, and
  published sites each receive their policy from the backend. App-frame
  `script-src` includes narrow `'wasm-unsafe-eval'`, never JavaScript
  `'unsafe-eval'`. No global COOP/COEP isolation is enabled; SharedArrayBuffer or
  threaded Wasm needs a dedicated design because cross-origin assets and popups
  can break under those headers. Scoped principals and opaque response
  sandboxing remain the authorization boundaries.
- **Mini-app isolation and tokens:** `AppCanvas`-mounted app frames omit
  `allow-same-origin`, giving them an opaque origin. They cannot read shell
  localStorage or the owner JWT. Each receives a refreshable app JWT bound to
  the live app id, installation nonce and owner token epoch; app code must be
  treated as able to possess that narrower bearer, and server routes enforce
  the app's exact installed permissions. Opacity protects ambient **owner**
  authority — it is not a promise that ordinary app code never sees its own
  scoped credential.
- **First-open consent:** a Store-installed app is dormant until the owner
  accepts what it asks for (all or nothing, only a human owner session can
  answer); see "First-open consent for Store apps" in `CAPABILITIES.md`.
- **Standalone mini-app host:** `/apps/<slug>/` is a signed platform host, not
  a second app runtime. It renders the same `AppCanvas` opaque frame used by
  the workspace, so app-authored code never executes in the top-level owner
  origin. The host keeps the owner credential and gives the frame only its
  app-scoped token; the retired direct-execution cache is evicted on service
  worker activation.
- **Rate limiting:** 120 req/min global, 3-5/min on auth endpoints.
  Counts each visitor, not the proxy in front: X-Forwarded-For is read only
  from a peer on an internal network (the deployment's proxy), and only its
  rightmost entry, which that proxy wrote; a publicly routable peer is
  counted by its own address and its headers are ignored.

## Accepted trade-offs

These are intentional design decisions appropriate for a single-owner app:

- **Server-side app jobs:** owner-installed, reviewed job scripts run with the
  operating-system authority of the Möbius process. Their short-lived app token
  still limits API calls, but it is not a filesystem sandbox. This matches the
  primary agent trust model; install review and git history are the safety net.
- **Owner JWT in shell localStorage:** opaque mini-app frames cannot read it,
  but script execution in the shell document itself remains equivalent to the
  owner. Moving the shell session to an HttpOnly cookie would further reduce
  that shell-XSS exposure if the threat model changes.
- **`null` CORS origin:** Required for sandboxed mini-app iframes to call
  the API. Mitigated by scoped tokens — even if a mini-app reads or copies its
  bearer, it can reach only routes authorized by that app's installed
  permissions, live installation nonce and owner token epoch. Keep this stated
  in terms of the principal rather than an endpoint list: app-authorized routes
  evolve, and there is no synchronous `/api/ai` surface.
- **`unsafe-inline` in style-src CSP:** Required for server-injected theme
  CSS. The owner controls the theme content.
- **Phone notification content passes through mobius.you:** Web Push payloads
  are end-to-end encrypted to the browser, but native push to the Möbius mobile
  app is not. To reach a phone, each notification's title and text pass in
  plaintext through the mobius.you push relay and then Google's or Apple's push
  service; mobius.you stores none of it (only a keyed hash of each phone's
  token and which installation owns it). Whether a phone gets notifications is
  that phone's own notification setting for the app; Möbius has no switch of
  its own, and the owner can disconnect a phone through `DELETE
  /api/push/devices/{id}`. The last installation to register a phone owns it,
  so a phone signed in to two installations gets notifications only from the
  most recent one. The same rule means a linked installation that obtained
  another phone's push token could take it over and show it arbitrary text;
  tokens are not exposed outside the phone and its own installation, the relay
  rate-limits and can revoke each installation, and the mobile app must open a
  notification's tap link only when it is on the origin of the Möbius it is
  signed in to, so a taken-over phone can be shown text but not sent elsewhere.
- **The identity broker trusts every `mobius` process alike:** its socket is
  `root:mobius` mode 0660, and the backend, agents and app processes all run
  as `mobius`, so any of them can call a broker route directly, without the
  backend's checks on who is asking. That is no new opening at the operating
  system level, since the same user can already read the installation secret,
  but it does step around backend-only rules such as "delegated helpers cannot
  manage credits". The managed credits-key route used by one-tap credits
  pairing is the first broker route that returns a credential that spends
  money: a direct call receives a live `mbc_` key in plain text and makes
  mobius.you retire the key the backend holds. The backend asks again only
  once the service refuses the key it holds; that check binds honest callers,
  not a hostile local process. The same holds for every rule the backend puts
  on spending credits, such as an app's reviewed `spend_credits` grant and the
  sellers it lists: it binds callers of the backend's API, not code running as
  `mobius`. An app's server-side service is a subprocess of the backend, so it
  can reach the socket, take a live key and charge outside those rules: it has
  the Möbius process's operating-system authority, as server-side app jobs do.
- **90-day service token:** The app-job supervisor reads it only to mint a
  short-lived app token; job scripts do not inherit it. It is stored at
  `/data/service-token.txt` (chmod 600, mobius user only).

## Agent security model

The agent runs as the `mobius` user with full write access to `/data/`, including
the live platform checkout. Security against agent mistakes is primarily
prompt- and review-based. This is appropriate because:

1. The agent is a frontier AI model that follows instructions reliably.
2. The owner chose to give the agent control — restricting it defeats
   the purpose.
3. Git history and the read-only baked application provide rollback and a
   visible repair surface without mutating owner source automatically.

Full agent root is the default normal-instance capability. The root-owned baked
entrypoint creates an unrestricted sudo rule unless an operator sets
`MOBIUS_AGENT_SUDO=0`; changing that boundary requires recreating the container.

With `MOBIUS_AGENT_SUDO=0`, root no longer runs the following from a path the
agent can write. At boot root runs the identity broker and the service-token
refresh from the root-owned image copy, not from `/data/platform`, and the agent
helper links the entrypoint's helper loop creates in `/usr/local/bin` (on root's
PATH) point at the image's `/app/scripts`. The
host helper and `deploy-prod.sh` drain chats with the baked
`prepare-container-cutover.py` as the `mobius` user. The cost: a change to the
broker, or a new agent helper script, reaches such an instance only with a new
image. Settings reports a release that changes them as needing one; a local edit
to them is a custom-image change that an official image does not carry.

Not covered: `pm-commit` is installed separately (a link to `/data/.pm-commit`,
which the app later points at an agent-owned launcher), and the helper loop skips
links that already exist, so this change gives no guarantee about it. Root also
still changes owners and modes inside `/data` (it never executes anything there),
and an agent that already reached root some other way is out of scope: changing
the switch requires recreating the container.

Existing sudo-disabled hosts: the first protected cutover depends on the helper
already installed on the host. That installed worker drains the running container
before it can adopt this change's worker revision from the target image, and
`deploy-prod.sh` delegates to the same active worker, so a new image alone does
not protect that handoff. Before the first cutover, run
`sudo scripts/install-rebuild-helper.sh` from the current trusted host checkout
(see `scripts/CONTAINER-REBUILD.md`) to install or refresh the helper; its root
status (`worker_revision`, `helper_protocol`) shows what the host runs.

### Keys: the agent may read them, apps only borrow them

Keys live encrypted in the key vault (`/data/.vault/`), managed in
**Settings › Keys**. The owner and the owner's top-level agents may read a key
unless its Agents switch is off, and only the owner's own input turns that
switch back on; delegated helpers may borrow a key but never read its value.
Every read and change is logged without its value, under the caller it was
made for, and an agent replacing a value or changing how a key is sent
through the server notifies the owner. Only the owner's own input can let an
app or the agents use a key on more sites (an agent asks on a card, as an app
does), or switch a paused app back on; each app's sites belong to
its own grant, so approving one app never widens another. Apps never receive a value: an app
asks once for a key by name, the owner approves it, and the app then sends
requests through `/api/keys/use/…`, where the server identifies the app (its
id and its installation) from its own platform-issued token and the vault adds
the key on the way out
(default-deny sites, methods and paths, with method- and path-override
headers dropped and paths a site could decode differently refused;
public-address pinning; no redirects; echoed values redacted in their common
encodings, also when streamed, with a fixed hold-back so timing never hints at
the key; only an allowlist of the site's answer headers, sandboxed). The vault
listens only on a mode-0600 socket and applies a change only once it is
safely on disk. Approving requests and changing grants is refused to apps,
shared-browser guests (including app tokens a guest's session minted, which
cannot borrow or ask either) and delegated helpers; approving a request is
refused to agents as well. These rules, the owner's notifications and the
caller a change is logged under are enforced by the server's HTTP routes,
which attest each caller from its token. The vault trusts any local process
that can open its socket, and such a process can act as any caller: owner
tools such as `store-key.py` (which replaces an existing key only when given
`--replace`, and notifies no one), and anything running with the server
user's rights or sudo, which agents have. A planned peer check
(KEY_VAULT_DESIGN.md, *Future work*) keeps sandboxed app code off the socket;
agents stay trusted.
A key an app saves for itself gets a name scoped to that app, so it can never
answer another app's request for a plain name, and a request card names the
app that saved an existing key. Such a key obeys its grant's sites too,
including when the platform sends it to the app's model provider (a new
provider key starts on the paths that provider's protocol calls). It stops
being the app's, and the app loses its grant, once the owner or an agent
stores a new value in it.
App ids are reused after a purge, so every grant, request and saved key's
origin names the app's installation as well as its id: an id that never
changes through trash, recovery, a data wipe or an update, and is never
reused. A grant is used only by the installation it was given to. A purge
still removes that app's grants and, like a data wipe, erases the keys it
saved for itself; a restore keeps the grants whose installation the restored
database holds and withdraws the rest, keeping every value. Backups carry the vault only in the secrets archive (skipped when no
backup recipient is configured): encrypted by default, but a
`--plaintext-secrets` backup holds every key in readable form. Agents are guided to borrow keys through the vault rather than read them,
so values stay out of chat logs.

Known limitation: app *browser* code cannot reach a value, but an app's
server-side service and scheduled jobs still run as the same OS user as the
server, which has root by default, so determined server-side app code could
read the vault folder. A kernel sandbox for that code is future work
(KEY_VAULT_DESIGN.md). Treat any key as readable by your agent, and by
installed apps' server code until then.

Two further limits follow from how upstream identifies callers. The service
token in `/data/service-token.txt` is a plain owner token, so anything that
can read that file (agents and app server code, as above) counts as the
owner's own input and could approve a request. And an agent run an app starts
at Admin, or for an app that declares no agent access, is an ordinary agent:
the app can ask that agent to read or borrow a key the Agents switch allows.
Tools, Read and Edit agents run in a room whose only door accepts their own
agent key, so they reach no key the app was not granted (`agent` in the
manifest; CAPABILITIES.md "App agent access").

Every process can read every other process's command line, agent rooms
included, so never pass a token, key or password as a program argument; send
it through a pipe or a file instead, as `mapi` does.

## Opaque embedded-chat contract

`window.mobius.chat` creates three documents. The outer sandbox restriction
propagates inward; adding `allow-same-origin` to the nested frame would not
restore origin privileges removed by its opaque ancestor.

| Transition | Credential | Server trust decision |
|---|---|---|
| Shell → opaque app frame | App JWT only; never owner JWT | Live owner epoch, app id and installation nonce |
| App → nested chat navigation | None; exact URL is `/shell/embed/chat` | Document stays blank/inert |
| App → capability mint | App JWT in `Authorization` | Exact app-owned chat, installation nonce, instance and role |
| Parent → child `INIT` | Random one-use grant in message memory | No trust in `null` origin, window identity, chat/instance fields, fetch metadata or handshake success |
| Child → server exchange | One-use grant in `Authorization` | Atomic consume; exact owner epoch, app nonce, chat ownership, instance, role, operations and expiry |
| Authorized ChatView → APIs | 15-minute `chat_embed` JWT in memory only | Signature plus live grant/app/chat checks on every request |

The first role is `participant`: exact-chat read/send/stream/stop, chat runtime
settings, attachments/media, and read-only model/provider metadata. It cannot
list owner chats or open owner chat-summary/agent-context surfaces. Source
window, protocol namespace and instance correlation remain useful routing
guards, but are explicitly not authorization.

Bootstrap grants are single-use. A successful session refresh atomically
revokes older sessions for that embed instance only after the replacement
exchange succeeds. The old UI/session stays in memory across a transient or
ambiguous refresh failure; every retry mints a fresh one-use grant with bounded
backoff, and frame replacement/destruction cancels retries. Media tokens are
keyed to the exact in-memory session, so the successful swap also discards an
otherwise-cached token chained to the revoked grant. Iframe destruction
explicitly revokes the instance. Owner epoch changes, app uninstall/nonce
rotation, chat ownership changes and expiry also revoke access. Long-lived SSE
responses recheck session liveness at event/keepalive boundaries. Revocation
blocks later API/SSE use but does not itself cancel an agent process already
started for the chat; use the scoped stop operation when cancellation is needed.
An exactly stolen session bearer remains a conventional bearer limitation;
memory-only handling, short expiry, exact scoping and server revocation bound
its usefulness.

The inert bootstrap route omits `X-Frame-Options: SAMEORIGIN`, because an opaque
ancestor cannot satisfy SAMEORIGIN (and `frame-ancestors 'self'` has the same
ancestor problem). `/app-embeds/by-id/` is also frameable, but every response in
that namespace carries CSP `sandbox` without `allow-same-origin`; the namespace
exposes only public packaged assets, while protected API access from null
origins still requires the scoped principal. Ordinary `/app-assets/` remains
frame-denied. Outside those namespace lanes, every response carries an inert
CSP `sandbox` (no scripts, opaque origin) unless its route declares that it
serves platform code: the shell document and public app host, the frontend
build and the workers the shell constructs, the standalone host, the
browser-automation bootstrap and the connector sign-in completion page.
App-service responses carry the published-site sandbox. A new route is
therefore inert until classified, so app-, agent-, chat- or
third-party-controlled bytes never run as the shell. A configured shared service-gateway hostname is reserved to
explicitly enabled `/services/<slug>` prefixes and frames only through each
direct, same-origin-readable adapter; shell/API and non-enabled
service paths return 404 there. The gateway isolates its owner-trusted service
group from the Möbius shell, but paths are not origins: services on that
gateway can reach one another and require dedicated origins when they are not
mutually trusted.

Opaque shell frames remain the safe default. Owner-trusted full services may
share one gateway origin for cookies/XHR and durable origin storage without
gaining shell authority. Mutually untrusted services and genuinely independent
PWAs still use dedicated origins for service-to-service isolation, independent
manifest/SW/storage identity and APIs such as `getUserMedia`. Neither mode may
restore `allow-same-origin` on the shell origin. The current standalone
mini-app loader is the documented exception still awaiting outer-shell/frame
unification.

## Reporting vulnerabilities

If you find a security issue, please open a GitHub issue or contact
the maintainer directly. This is a hobby project — there is no bug
bounty, but reports are appreciated and will be addressed promptly.
