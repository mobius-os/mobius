# App-provided models (first version)

An installed app may declare one model provider in `mobius.json`. The accepted
capability contract, rather than editable source, is projected into the same
provider registry used by chats, model pickers, app pickers, and background
agents. That includes owner-built local apps: their `mobius.json` declaration
is accepted with each source Apply (and kept across owner permission edits),
limited to the HTTPS vault-key transport below; the broker transport stays
reserved for the reviewed Möbius · You package, whose declaration the registry
ignores (see below). The provider appears shortly
after install/Apply and disappears shortly after uninstall (registry reads are
throttled for one second). Existing chats
retain their saved provider/model selection but
cannot run it while the provider app is absent; Möbius does not silently send
those chats to a different company.

A vault-key declaration names its wire protocol with optional `protocol`:

- `responses` (the default) — **OpenAI Responses-compatible HTTPS**, driven by
  the Codex agent runtime; `/responses` is appended to `base_url` (commonly
  ending in `/v1`). A compatible endpoint must support streamed Responses with
  tool calls; merely offering Chat Completions is insufficient.
- `anthropic_messages` — **Anthropic Messages-compatible HTTPS**, driven by
  the Claude agent runtime. `base_url` is the API root the Anthropic SDKs use
  (`/v1/messages` is appended). Each such provider gets its own Claude config
  directory with Möbius's Claude settings defaults, and every Claude model
  alias resolves to its `default_model`.
- `gemini` — **Google's Gemini API**, driven by the Codex agent runtime.
  `base_url` is the Gemini API root (for Google AI Studio keys,
  `https://generativelanguage.googleapis.com/v1beta`). The engine still
  speaks Responses to the relay; the relay translates each request to
  `POST <base_url>/models/<model>:streamGenerateContent?alt=sse` with the key
  in `x-goog-api-key`, and translates the streamed answer back. The model must
  be one the app declared. Gemini's thought signatures travel in a reasoning
  item's `encrypted_content`, which the engine replays, so the relay keeps no
  conversation state. Namespaced engine tools are declared to Gemini as
  `<namespace>.<name>`; other non-function tool kinds are not offered.
  Google's consumer subscriptions (AI Pro/Ultra sign-in) are not a supported
  credential for third-party agents; use an AI Studio or Gemini Enterprise key.

Each provider's engine home (Codex threads, Claude config and transcripts)
lives with the other engine homes under `cli-auth/app-<id>/`, outside the
app's own storage. The app's storage API and its browser code cannot reach
it, so they cannot read its transcripts or plant engine configuration. This
is not a boundary against an app service, which runs with file access to the
data volume. Deleting the app deletes that home. Older versions kept it in
the app's storage; a one-time startup sweep deletes those copies for apps
that declare a model provider rather than moving them, since the app could
have written to them, so chats on those providers start a new engine thread
reseeded from the chat.

Both runtimes talk to the loopback model relay
(`backend/app/routes/model_relay.py`), never to the provider. The agent
process holds only a server-derived relay token; the relay checks it, attaches
the key it reads from the vault, repairs request shapes compatible providers reject, and
streams the response back unchanged. Today's repairs: Messages requests fold
mid-conversation `system` turns into user turns (the Claude runtime emits them;
many compatible providers accept only user/assistant), and Responses requests
omit `content: null` on replayed reasoning items (some providers emit that and
then reject it as input). The relay answers only direct loopback connections
without proxy forwarding headers.

The app owns its setup UI and connection instructions; its key lives in the
owner's key vault. The app asks for the key named by `secret_name`
(`POST /api/keys/requests`) and the owner enters and approves it in
**Settings › Keys**; it is not a manifest value and never passes through the
app, the agent process or a chat prompt. The models are available while the
owner's grant to the app stands and that grant's sites allow every path the
relay calls for the declared protocol (`POST <base_url>/responses`,
`POST <base_url>/v1/messages` and `/v1/messages/count_tokens` for
`anthropic_messages`, or `POST <base_url>/models/*:streamGenerateContent` for
`gemini`); availability never reads the value. Only the
relay reads the key (logged as `platform:app-<id>`), and it never leaves the
server. The provider
app's endpoint receives the conversation and tool requests, so installing and
connecting one is a substantive trust and billing decision. No background
provider is enabled automatically by adding an app. Runs record only the usage
a provider actually reports: the engines' own prices do not apply to another
company's models, so no cost is recorded, and all-zero usage is recorded as
unknown.

Example declaration, based on DeepSeek's Responses API (model names are
illustrative and should be updated by the app publisher as the API changes):

```json
{
  "model_provider": {
    "name": "DeepSeek",
    "base_url": "https://api.deepseek.com",
    "secret_name": "api_key",
    "default_model": "deepseek-flash",
    "models": [
      {"id": "deepseek-flash", "label": "DeepSeek Flash", "effort_levels": ["low", "medium", "high", "max"]},
      {"id": "deepseek-v4-pro", "label": "DeepSeek V4 Pro", "effort_levels": ["low", "high", "max"]}
    ]
  }
}
```

### Owner-chosen models

A vault-key declaration may add `"chosen_models": "<file>.json"`, naming a
file at the top of the app's own storage. The app writes the owner's pick
from its provider's catalogue there, in the declaration's own shape:

```json
{"models": [{"id": "vendor/model", "label": "Model", "effort_levels": ["low", "high"]}],
 "default_model": "vendor/model"}
```

While that file holds a valid list, the provider offers it instead of the
manifest's `models`: pickers, background defaults, engine catalogues and the
Gemini relay's model check all read it. It passes exactly the manifest's model
rules (`manifest_contract.validate_provider_models`: 1–32 unique wire ids, the
protocol's effort vocabulary, and so on). A `default_model` that is absent or
not chosen falls to the declared default when that is chosen, otherwise the
first chosen model. A missing, oversized (over 64 KiB), invalid or empty file
leaves the manifest list in place, and so does a list holding an id another
provider claims; the log says why. Chosen lists claim ids only after every
app's declared models have, and never one another app stored as an added row
(below) or offers through a chosen list already in use, so a pick takes neither
another provider nor a model its chats use. Which lists are in use is saved
(`.active-model-choices.json` in the data directory) and survives a restart; app
order decides only between lists that are not in use yet. A list that is set
aside claims none of its ids, and one stops being in use when its app is
uninstalled or loses its consent. Rows the app itself adds at
runtime are served after its chosen list, and one whose id that list already
offers is skipped.

The choice is catalogue, not access. The registry keeps the accepted
declaration as the provider's `accepted_declaration`, and relay authorization,
the key, its sites, the address and the protocol come only from it. The opt-in
is part of that declaration, so installing, updating or applying the package is
what turns it on, and **it gets no access review of its own**: like
`runtime_models` it asks no new permission (an update could already change the
model list). An update that only adds `chosen_models` is reported as unchanged
access and shows the same "Add a model provider" row, yet from then on whatever
may write the app's storage (the app and its own agent, the owner, an app it
shares write access with) can replace the offered models and the default
without another update. The runtime route below has a narrower caller list. An
app without the opt-in cannot change its models this way, whatever its storage
holds.

Write the file through the storage API. A committed write, move or delete of
it, or clearing the app's data, loads the pick before the request returns and
tells open pickers (`model_providers_changed`). A file edited on disk, by a
service or an agent, is seen by the next model read instead, which then tells
them. The registry reads at most 64 KiB, from a plain file only, and re-parses
it only when it changes. `model_providers_changed` without a `provider` means
only model lists changed: pickers and Settings refresh, account usage stays.

### The owner's controls for an app's models

Settings › AI providers lists only the built-in providers. Under them it says
which connected app providers also run background tasks and when each is tried,
without controls. An app's models are managed in the app: its name there and the
picker's provider mark open it, and the app opens the owner's controls from its
own screen:

```js
if (typeof window.mobius.modelControls?.open === 'function') {
  await window.mobius.modelControls.open()   // resolves when the sheet closes
}
```

The shell draws that sheet over the app (`AppCanvas/AppModelControls.jsx`). It
holds what a built-in provider's Settings page does: which models the chat
picker shows, and whether one runs background tasks, with its effort and order.
The app only asks for the sheet. Every change is the owner's own tap, saved with
the owner's session, so an app can neither hide models nor send the owner's
background work to itself. For the same reason the controls ignore every press
until they have been shown, still and untouched for a second, and the sheet
waits while Möbius shows another one over the app, such as a payment. It opens
only for the visible app that declares a `model_provider`, in the owner's own
shell; a standalone app page or a shared browser gets an error the app can
show. After it closes, the app can re-read `GET /api/models` and `GET
/api/owner/model-prefs` (`hidden_ids`) with its own token. On an older Möbius
the function is missing, and Settings still lists the provider there.

The other required `mobius.json` fields (`id`, `name`, `version`,
`description`, `entry`) are omitted above. The app also needs an actual setup
screen that asks for its `api_key` key and shows whether it is approved; the
platform does not invent one.
Model IDs are provider wire IDs, not display labels. They must be unique across
installed providers. The provider identity is the stable local app row ID
(`app-<id>`), independent of an app rename or its repository URL. An update can
change labels, efforts, context limits, and models, but the accepted declaration
changes only after the normal reviewed update/Apply boundary.

A numeric app ID can be reused after a purge. App model entries in
`GET /api/models` include an opaque `model_installation` value. The picker
sends it as `expected_model_installation` on a chat settings PATCH or
provider switch; a stale selection gets 409. Clients without the field still
make an explicit pick of the current installation. The server saves the
installation with the provider and model, including in the last-used choice
inherited by new chats. Restoring the same installation keeps that choice.
A different installation, or a legacy app choice with no installation,
requires a fresh pick before sending. Neither changes the saved conversation.

### Models an app adds at runtime

A declaration with `"runtime_models": true` (vault-key providers only) lets
the app add and remove models of that same provider while installed, without
an update: a fine-tune that just finished, or a model the owner types into the
app. Only the model rows change. The name, `base_url`, `protocol`,
`secret_name` and `default_model` stay what the owner accepted, the relay token
is unchanged, and opting in asks no new permission (an update could already
change the model list). Owner-built apps take the flag with their next Apply.

```
GET   /api/auth/providers/app-<id>/runtime-models
PUT   /api/auth/providers/app-<id>/runtime-models   {"models": [row, ...]}
PATCH /api/auth/providers/app-<id>/runtime-models   {"upsert": [row, ...], "remove": [id, ...]}
→ 200 {"provider": "app-<id>", "models": [row, ...], "limit": 64}
```

`PUT` makes the stored added set exactly `models` (`[]` clears it). `PATCH`
removes the `remove` ids from the stored set, then adds each `upsert` row or
replaces the stored row with its id in place; removing an id the app did not
add is a no-op, so declared models leave only with an update. `GET` and every
response list the stored added rows, as the app wrote them, including any
not served now (below); the model list (`GET /api/models`) shows the served
ones, declared models first, then added ones.

- **Rows** follow the manifest's `models` rules exactly (fields, wire-id
  pattern, label, protocol's effort scale, context and compaction limits;
  `manifest_contract.validate_model_rows`); an optional field sent as `null`
  is stored as left out. A new or changed row may not repeat a declared
  model's id (422), and an id the app did not already store may not be one
  another provider declares, offers through its owner-chosen list, or added
  (409, read inside the write). The live
  Möbius catalogue counts, not an inert broker manifest. A stored row
  continues to reserve its id against new runtime claims while hidden, even
  during a reversible uninstall. Removing the row or purging the app releases
  the claim. At most 64 added rows (422).
- **Callers**: the app's own token (frame, service `APP_TOKEN`, or job) and the
  owner's signed-in session. Another app, an agent or helper (also through an
  app token it minted), an app's confined agent, and a shared-browser guest
  get 403. An app token is re-checked against the app's installation and
  acceptance inside the write, so one admitted before a reset or a new
  acceptance gets 401. An app without the flag gets 409; an absent or
  unaccepted provider 404.
- **Storage**: `apps.runtime_models`, platform-owned and written only by
  `app/app_runtime_models.py` under SQLite's write lock, so concurrent writers
  apply one after the other. It is not an app change: the bundle version does
  not move and open frames do not reload. Uninstall keeps the rows with the
  app (a recover brings them back); a hard purge deletes them.
- **Registry**: a write refreshes the registry and tells open pickers
  (`model_providers_changed`); other readers see it within the usual second,
  and a slower read that started before the write never replaces it.
  If a read fails after a commit, the write still succeeds. The next picker
  request reloads the rows; another failure returns a retryable 503 rather
  than reporting an outdated list as current.
  Each load re-checks the stored rows, so an update that drops the flag stops
  serving them and one that changes the protocol skips rows its effort scale
  no longer allows (they stay stored and are served again if it changes
  back). Added rows claim ids only after every declaration, the Möbius
  catalogue included, so a row whose id another provider later claims is
  skipped alone and never evicts that provider. A removed model behaves like
  one an update dropped: existing chats and new chats that inherit the last
  picker choice keep the original provider and model together. They ask for
  a current model before sending, even if another provider now offers the
  same id. A change supersedes any pending first read of the picker list.

The Möbius subscription models are not an app declaration. The built-in
`mobius` provider reads `GET /v1/models` through the local identity broker;
model changes do not require a client release. The provider identity and
transport remain platform-owned at `http://127.0.0.1:8765/v1`; service metadata
cannot change the endpoint, credentials, or runtime. The broker keeps account
credentials and signs inference requests.

The version-1 service contract supplies `contract_version`, `default_model`,
and `data`: each model has a stable `id`, `name`, `owned_by: "mobius"`, context
window, input modalities, effort levels/default, and runtime capabilities.
An optional `replacements` map declares retired ID → active ID directly.
Replacement IDs never appear as picker rows; saved selections resolve at use,
without rewriting chat history, delegations or preferences. Missing successors
remain unavailable rather than silently choosing the default. Services must
publish explicit replacements before retiring saved IDs. Existing services
without this optional field continue to work unchanged.
When a saved effort is absent from the resolved model's nonempty scale, the
runtime uses that model's service-declared `default_effort`; an empty scale
omits the effort override. The saved choice and per-provider effort memory
remain unchanged, so a later catalogue can restore the owner's preference.

The existing five-minute model-registry refresh owns discovery; failures retry
after thirty seconds and preserve the complete last-good snapshot. A private,
identity-scoped disk cache survives restarts, but cannot cross account changes.
With no valid snapshot the list is empty: the client does not invent models.
Defaults and runtime capabilities come from the same snapshot. Each agent run
owns a temporary frozen SDK catalogue, so another refresh cannot change its
startup metadata. Disposable Codex compaction uses the same discovery,
retirement, effort, and frozen-catalogue lifecycle as an ordinary turn. The
SDK template's usable-window ratio is applied equally
to picker context display; the service may also publish an explicit
`auto_compact_token_limit`. New wire protocols still require runtime updates.

`GET /api/models` retains `providers` and adds provider-keyed `defaults` and
`replacements` for picker/background selection. Claude and Codex discovery is
unchanged. The `identity_broker` manifest transport remains accepted only for
the reviewed `identity` app but inert; uninstalling that app cannot remove the
provider. Other connector apps use HTTPS and their own vault keys.
The default-on `GET/PATCH /api/auth/providers/{provider_id}/enabled` switch
removes a provider from pickers and blocks new turns without deleting chats.

## Boundaries and next steps

- Google Gemini is built in on the same `gemini` relay path. Settings ›
  AI providers › Google Gemini › Connection takes one AI Studio key (vault key
  `gemini`, kept from agents); the platform fixes its destination to Google's
  Gemini API, and Disconnect deletes it. The key works on AI Studio's free
  tier; the Connection box links to AI Studio for turning on billing, which the
  paid-only models need. A Google-account sign-in is not offered: Google's
  AI Studio sign-in needs an OAuth app of the owner's own, and subscriptions are
  not a supported credential for third-party agents. Its model list is the
  platform's declaration in `providers.GEMINI_DECLARATION`, with each model's
  documented thinking levels and default as its effort scale.
- Claude, Codex and Möbius are built in. The Möbius provider keeps the stable
  `mobius` identity for existing chats and offers its service-discovered models
  with no app installed. Both broker and external app connections use the
  Responses harness and one picker/agent registry.
- The Möbius account (sign-in, profile, deployments) and its **Möbius models**
  switch live in Settings. New deployments no longer install Möbius · You; an
  existing copy is an ordinary app and is not a runtime dependency for any
  provider. The switch is on by default and can be changed while signed out.
  Turning it off removes only Möbius from model pickers and prevents new turns
  in chats still set to a Möbius model; those chats remain saved. Signing in
  never turns Möbius on as a background-task provider; the owner chooses that.
  The preference lives in shared agent settings, so it survives any app
  install or uninstall.
- App models are manifest-declared, or owner-chosen through `chosen_models`,
  plus any rows an opted-in app adds at runtime (both above). The platform
  does not query the provider's own model list; an app that offers a large
  catalogue lets the owner pick from it in its own screen and writes the pick,
  or calls the list itself and publishes the result. The manifest list stays
  the reviewed fallback.
- One provider per app, one protocol per provider, and one vault key.
  OAuth, provider-specific headers, multiple endpoints per app, and further
  protocols (such as Chat Completions, which Codex no longer speaks) need
  separate reviewed contracts, not ad-hoc fields. `gemini` is the first
  translating protocol: the relay rewrites requests and streamed responses for
  it, while the forwarding protocols keep the rule below.
- The raw key stays outside the agent process for both protocols; only the
  relay token is there. Codex shell tools, including helpers in a shared
  host, do not receive it; the Claude engine reads it from
  `ANTHROPIC_API_KEY`, which its shell tools inherit. The token lets code the
  agent runs spend on that provider through the local relay, so it bounds
  disclosure of the key, not spending.
- The relay repairs request shapes only. It does not rewrite streamed
  responses: a provider whose stream is malformed (for example, reused content
  block indices) is incompatible until the provider fixes it.
- Test the exact provider protocol against a matching mock streamed server
  before claiming compatibility with any particular remote vendor. Live paid
  inference should be tested only after the owner explicitly authorizes it.
