# Mini-app capability architecture

Möbius mini-apps run in opaque-origin frames by default. Opacity removes
ambient shell authority; capabilities add back narrow, legible operations.
This document defines the app API, wire protocol, provider contract, review
model, lifecycle rules, and escape hatches.

## Design rules

1. **One broker, many providers.** Browser features do not invent their own
   `postMessage` dialects.
2. **Capabilities are general primitives.** The platform captures audio or
   returns a chosen file; the app decides how a sequencer or editor behaves.
3. **Declaration is not ambient authority.** A request must be declared in the
   installed contract, supported at the requested version, sent by the exact
   live frame, and satisfy the provider lifecycle.
4. **Every capability is independently versioned.** A camera change must not
   force unrelated apps onto a new global runtime version.
5. **Cancellation works before readiness.** Permission prompts and device
   setup are asynchronous; an app can disappear while either is pending.
6. **The contract is owner-readable.** Names, reasons, bounds, and capability
   increases are part of install/update review.
7. **No fake web platform.** Common, reusable host operations belong here.
   Full web services and unusual privileged integrations use an explicit trust
   tier rather than accumulating a large compatibility shim.

## Trust tiers

| Tier | Use | Authority |
|---|---|---|
| Ordinary mini-app | Most native Möbius apps | Opaque frame, scoped token, declared host capabilities |
| Reviewed app service | App-owned server policy, persistence, and public protocols | Accepted immutable Python entrypoint, short-lived app token, bounded JSON request/response process |
| Trusted web service | Existing full applications with cookies, origin storage, or their own backend | Separate service origin/gateway; never restored to the shell origin |
| Platform capability provider | Reusable privileged integration such as MIDI, Bluetooth, or specialist hardware | Owner-reviewed platform extension implementing this provider contract |
| Platform code | Shell behavior itself | Full shell authority; contributable and recoverable like other platform edits |

`allow-same-origin` is not a fourth app tier. On a shell-origin scripted frame
it collapses the boundary it is meant to protect. A deliberately trusted app
must receive its own origin or become an explicit platform extension.

## Credentials and authority

Opacity removes the shell's ambient **owner** authority; it does not make an
ordinary app powerless. In the current transport, the runtime receives a
refreshable app-scoped bearer and app code in that realm must be treated as able
to possess it. The bearer is narrower than the owner JWT: its app id,
installation nonce, owner epoch and installed permissions are rechecked by the
server.

Credential placement and granted authority are separate decisions. A future
host-mediated request transport could keep the raw app bearer in the exact
parent while still letting the live frame invoke every server operation its
installed permissions allow. That would reduce theft and replay outside the
frame; it would not reduce the app's approved authority while the frame is
running. A generic request transport also need not become one bespoke wrapper
per API route — server permissions remain the authorization contract.

This does not replace lifecycle-aware browser capabilities or the trust tiers
above. Origin-bound facilities such as cookies, service workers and durable
origin storage still require a host provider or a separate service origin; a
raw general shell-origin bridge would recreate the authority opacity removed.

### Keys are borrowed, never read

Apps never read key values: not the frame, the service or a supervised job.
An app asks for a key by name (`POST /api/keys/requests`) and, once the owner
approves it in Settings › Keys, borrows it through `/api/keys/use/…`, where
the server attests the app from its own token and the key vault adds the key
(see SECURITY.md and KEY_VAULT_DESIGN.md). The retired
`permissions.job_secret_read` is refused with a pointer to that route. No grant
implies permission to activate bots, send messages or make paid calls.

### Paying for priced calls with credits

The owner, or an installed Store app with accepted `credits_manage` consent
(including frames), pairs this Möbius with a credits service using
`POST /api/identity/credits/pair` `{operator_url, key}`; a Settings connect
control for pasting a key is planned. A Möbius launched from mobius.you (the
summary's `can_pair_with_account`) can instead call
`POST /api/identity/credits/pair/account` with no body, which Settings offers
as **Connect credits**: the launcher issues this installation its own key. It
answers 409 `not_managed` on a self-hosted Möbius, 409 `already_paired` when
paired unless the service refuses the key this Möbius holds (asking would
retire a key that may still work), and 503 `credits_unavailable` when
mobius.you cannot supply a usable key. A refused key (`key_refused` or
`invalid_api_key` in the summary's `error`) is replaced by the same call,
which Settings offers as **Reconnect credits**.
Pairing and the other wallet writes (buying, funding, publishing a price,
payouts) take the owner's own input or an accepted `credits_manage` grant:
never a shared-browser guest, an agent, or an app token an agent minted.
The paired service keeps the owner's credits, never this Möbius's database.
`credits_manage` works only for installed Store apps with accepted owner
consent. Owner-built local apps never get it, even if their `mobius.json`
declares it; their account requests receive 403. A local app may still pay
with `spend_credits`, with no standing grant, because every charge waits for
the owner's Pay (below), and may check a charge (below).

A creator publishes the price of one action of their app
under their handle at that service; another owner's copy of the app pays for a call with
`POST /api/identity/credits/charges`
`{seller, app, action, idempotency_key, max_price_micro}`. Only the app's own
service may call it, with the reviewed `permissions.spend_credits` grant (a
critical consent row listing each `"<seller>/<app>"` it may pay; an update that
adds one asks again): never the browser frame, a public invocation, or a
service a shared-browser guest or delegated helper invoked, and never a seller the grant does not
list (`seller_not_allowed`). Each charge names the paying app (its package id,
or its slug when no package id is recorded) as `buyer_app`. The service reads the
published price; the app cannot choose it, only decline a quote greater than
its `max_price_micro`. Pay authorizes at most the quoted price and only on the
credits connection that supplied it. A higher price needs fresh approval.
Retrying the same idempotency key charges once; the key is scoped to the paying
app before it reaches the service. A packaged app keeps its package scope.
Without a package, the scope is one installation, not its reusable row number
or slug. Pending questions and answers always belong to one installation.
Restoring from trash preserves it; purging and installing again does not.
Taking back consent retires open questions and unused Pay approvals.
Accepting again does not erase the wallet history: retry with the same key
to recover a completed payment or request a fresh Pay.

When a package ID is assigned to an existing installation, retries check
the package key first and then that installation's earlier key. A matching
payment is read back, not bought again. A pending question or already
confirmed charge keeps its original key. Concurrent retries share the
installation's decision. A charge still in progress at confirmation expiry
or a quote overtaken by a charge can return 503 `charge_outcome_unknown`:
retry with the same key. Disconnecting credits does not release a held
confirmation for use with another wallet.
Before sending a payment, Möbius saves the scoped key, wallet fingerprint and
service, not consent or credentials. If the result is uncertain, retries stay on that
wallet and key even after a restart, package assignment, or a refused retry.
After the owner reconnects the same service with a replacement key, a retry
asks the wallet for the recorded booking under the sent key: a booking there
returns its receipt (the service searches only its caller's own account), and
none returns 409 `pairing_changed`. Nothing is resent on a new connection, and
another service is never asked. An unused Pay stays with the connection it was
shown under.
For an unresolved attempt, a changed limit or expired confirmation may
require Pay again on a booking miss; this never authorizes switching payment references.
Assignment records the package and installation IDs together, even if the
app never asks about the purchase again. The local duplicate-payment record
keeps scoped key hashes, a wallet fingerprint and status for completed
installation and package purchases without automatic expiry, including
after removal. It does not keep amounts, receipts, authorizations or wallet
credentials. A package purchase recovered from the wallet also gets a
record. Retry on the original connection: a missing settled booking in either
scope stops checkout with 503 `charge_outcome_unknown` rather than asking for Pay.
On reinstall, an earlier installation's use of its own local key blocks the purchase
with 503 `charge_outcome_unknown` without disclosing its receipt. Check the
wallet before proceeding. Never change keys to get around this refusal.
When the wallet replays a charge in either mode, Möbius checks its current
booking on the same wallet. A full or partial refund returns 409
`charge_reversed`; an unverifiable replay returns 503 `charge_outcome_unknown`.

Before a new Pay in either mode, even after restart, Möbius first looks
for the package's booking (if packaged) and then the installation's.
An unresolved dispatch takes precedence: only its original reference
can establish payment. A competing booking under the other reference
returns 503 `charge_outcome_unknown` rather than choosing a receipt.
If the local journal is damaged or missing from
the initialized payment directory, checkout stops. Preserve that directory
with the wallet data: loss or rollback of the entire directory cannot be
distinguished from first use or an older state. Reconcile with the wallet
before retrying after data loss.
A matching, still-paid call returns its receipt without another price
quote or question. If neither key was used and the installation already
existed when this version was installed, the wallet must also rule out a
booking under its row number, the key the stable release paid local apps
under. A later installation that reuses a purged row number never inherits
that history. Such a booking is never returned as a receipt: it answers
409 `legacy_payment_unverified` before any question, missing-listing or
changed-price refusal, and nothing is charged. Stop and check the wallet; do
not rotate the key. In listing mode a handle retry with no booking under any
of these keys answers `listing_required`.
A lookup that cannot answer leaves the outcome unknown. A credits service
released before booking lookup refuses every checkout, local or packaged, handle
or listing, with 409 `credits_service_outdated` before any question, nothing
charged. A revoked key reading a booking answers 409
`key_refused` or `invalid_api_key` and leaves the payment pending under its key. Missing
installation identity refuses checkout with 503 `installation_unavailable`.
An upstream 5xx,
transport failure or unreadable receipt on `/charges` answers 503
`charge_outcome_unknown`: the charge may have been made. Retry with the same
idempotency key, never a new one. The client never retries automatically.
Nothing is charged until the owner presses Pay on a sheet the shell shows
over the app: until then the charge answers 409 `confirmation_required` (the
app retries the same key). Cancel before dispatch answers 403 `payment_declined`
to every retry with that key for ten minutes. Cancel on a retry stops another
dispatch, not the earlier attempt. Keep the same key: a recorded payment
returns its receipt, a refund returns 409 `charge_reversed`, and an unresolved
attempt returns 503 `charge_outcome_unknown` while the cancellation holds. A price
that cannot be read (502 `price_unreadable`), is unpriced (`price_not_found`), or
exceeds `max_price_micro` (`price_changed`) is refused before the owner is
asked. Charges are paid from credits only: any `method` other than
`"credits"` answers 422 `payment_method_unsupported`. One app may
have at most five payments waiting (429 `too_many_payments_waiting`).
Other refusals keep the service's `detail.code` and message (`not_paired`,
`insufficient_credits`, `price_changed` with the current `price_micro`,
`key_spend_cap`). The 200 answer gives the paying app only its own charge: the
charge id, the amount charged, and whether the service replayed an earlier
identical charge; a refusal likewise keeps only the figures about the call
(`required_micro`, `price_micro`, `max_price_micro`), never the owner's
balance or a key's spend cap. The same privacy rule applies to public price
reads, which return only the currency and published prices to a paying app.
An app that also holds `credits_manage` keeps
every field. `not_paired` means the owner has not connected credits yet.
A refused key answers 409 `key_refused` or the service's `invalid_api_key`,
and an address that is not a credits service answers 502 `not_found`, so
neither reads as the caller's own sign-in failing.
Balance, history and purchase reads refuse a shared-browser guest.

**Listing-bound Pay.** When the operator turns on `credits_listing_binding`
(off by default), a handle no longer names who is paid. A charge also sends
the `listing_id` that came with the price the app showed, and the grant names
the creator by durable id: `"seller:<authority>.<seller_ref>/<app>"`, where
`seller_ref` is the creator's credits account id (the listing's `seller_ref`)
and `<authority>` is the first 32 hex digits of the SHA-256 of the credits
service address in its canonical spelling (lowercase scheme and host, no
default port, no trailing slash). `"*/<app>"` still covers every creator. A
charge without `listing_id` then pays nothing: it answers the charge already
booked under that key before the switch (so a retry whose answer was lost
still learns it was paid) or 409 `listing_required`. A charge with
`listing_id` that has no Pay held for its key (its first ask, or a retry
after Möbius restarted) also answers a charge already booked for that same
listing under the key, even if the listing is no longer for sale, before it
is quoted; only when nothing is booked does it go on to the quote, the grant
and Pay. A booking for another call under the key answers 409
`idempotency_conflict`, and one the service has since reversed in whole or
part answers 409 `charge_reversed` (it no longer pays for the call; buying
again takes a new key). A lookup that fails or answers unreadably answers 503
`charge_outcome_unknown`: retry with the same key. Outside this mode a
charge with `listing_id` answers 409 `stable_listing_unavailable`. The
permission review names each such creator by their credits wallet alias and
service host, read from the service; the alias is not the creator's
mobius.you directory handle, which can change on its own. While the creators
cannot be read (credits not connected, the service unreachable, or a creator
from another service), the review stays open with the reason and cannot be
allowed until they can.

A marketplace that unlocks an item for a buyer on another Möbius checks the
charge id that buyer's Möbius reports before unlocking:
`GET /api/identity/credits/charges/<charge_id>` answers who paid, for which
`{app, action}`, and how much. It needs its own read-only permission, listing
the owner's priced apps whose sales it checks:
`"permissions": { "check_credits_charges": ["prompts"] }`, one consent row
that moves no money. Only the app's own service may ask, on either lane (the
public lane is where a visitor says they paid), and it sees only a charge that
paid this owner for one of those apps: any other, including the owner's own
purchases, answers 404 `charge_not_found`. A local app may use it too, since
it reads only the owner's own sales. Unlock only the item that charge's
`action` names, only when its `status` is `"charged"`, and record each charge
id once so one payment never unlocks twice. A refund or lost dispute of the
card payment behind a charge, or the service operator's reversal, makes it
`"partially_reversed"` or `"reversed"`, with `reversed_micro` of its
`amount_micro` given back to the buyer, and a refund that later fails lowers
`reversed_micro` again. Nothing tells your app when that happens: a reversal
after you unlocked an item shows only if you read the receipt again. Each check
is a call to the credits service under this installation's key, so check a
visitor's claim once and keep the answer rather than asking again on every
visit.

Everything else under `/api/identity/credits` is the owner's own money: the
balance, earnings and history, pairing, buying, model funding, publishing
prices, and keeping or withdrawing earnings. Besides the owner, only an
installed Store app with accepted `permissions.credits_manage: true` reaches
it, a separate critical consent row. `identity_manage` covers the sign-in link only and never includes
it. Reading a seller's published prices also admits a `spend_credits` app.
The summary and purchase terms carry a `pairing` id that changes when the
service or its key does; a top-up that names an earlier `pairing` is refused
with 409 `pairing_changed`, so nothing is bought on another service's terms.
Pass that same `pairing` on each `GET /transactions` page to pin the history.
To move earnings, confirm the summary's terms and use
`POST /v2/payouts/convert` with `pairing` and `amount_micro` (the exact
`earnings.keepable_micro`); the original `/convert` requires the same terms.
A withdrawal takes two steps, because Stripe's fee comes out of it:
`POST /payouts/quote` with `pairing`, `amount_minor` (at least
`earnings.minimum_withdrawal_minor`, at most what is withdrawable) and the
opaque `earnings.destination_ref` as `destination_ref` reserves the earnings
and answers the quote, which `earnings.quote` also shows. Show the owner its
`send_minor`, `fee_minor` and `receive`, then send exactly that quote with
`POST /payouts/{payout_id}/confirm`, `pairing` and its `quote_version`, or
return the earnings with `POST /payouts/{payout_id}/cancel` and `pairing`.
If Stripe couldn't be read, the withdrawal is reserved without a quote (a
`quoted` entry in `earnings.withdrawals`, `earnings.quote` null): ask again
with `POST /payouts/{payout_id}/quote` and `pairing`, which answers that
withdrawal and its `quote` and never reserves another.
A replaced quote is never sent: confirming it answers a new quote (or 409
`quote_changed`) for the owner to confirm. A quote lasts 30 minutes
(`expires_at`); confirming it later answers 409 `quote_expired` with the
earnings already back. The masked
`destination` is only for display.

## Manifest contract

Runtime capabilities live in the root `capabilities` object:

```json
{
  "capabilities": {
    "media.microphone.capture": {
      "version": 1,
      "reason": "Record a custom drum pad.",
      "limits": {
        "max_duration_ms": 8000
      }
    }
  }
}
```

A bounded rear-camera recording declares both time and in-memory byte ceilings:

```json
{
  "capabilities": {
    "media.camera.capture": {
      "version": 1,
      "reason": "Record a room walkthrough for a private 3D scene.",
      "limits": {
        "max_duration_ms": 180000,
        "max_bytes": 201326592
      }
    }
  }
}
```

- The key is the stable capability id.
- `version` is required and exact. The platform can host v1 and v2 together
  during a future migration without a global API-version flag.
- `reason` is concise owner-facing context, not executable policy.
- `limits` are capability-specific reviewed ceilings. A request may ask for
  less, never more.
- Unknown ids, versions, and limit fields fail installation. An install UI
  cannot truthfully review semantics its host does not know.
- Server-route permissions remain under `permissions`: they authorize HTTP
  surfaces such as filesystem or cross-app data. Both domains are normalized
  into the same install-review receipt because both increase app authority.

The installed, server-derived contract is passed to the frame. App input can
never enlarge it. Runtime revocation is therefore a contract update followed
by a frame refresh; future per-owner grant controls can narrow the installed
contract further without changing the manifest.

Apps that need server-side policy can declare one reviewed Python entrypoint:

```json
{
  "service": {
    "id": "weather-api",
    "entry": "service.py",
    "access": "self"
  },
  "source_files": ["index.jsx", "service.py"]
}
```

The platform starts a fresh process from the exact accepted app revision for
each request. It sends one JSON object on stdin and accepts one JSON response
on stdout: `{ "status": 200, "body": ..., "headers": {...} }`. The platform
owns authentication, immutable source selection, the short-lived app token,
an 8 MiB default serialized request/response ceiling, timeout, concurrency,
and response-header safety: only `Cache-Control`, `Content-Disposition`, `Content-Language`,
`ETag`, `Last-Modified`, and `Vary` pass, other headers are dropped, and an
authenticated response may not opt into shared caching (`public`, `s-maxage`).
Private and public requests use separate serialized lanes so a private
request can synchronously receive a public callback without deadlocking. An
agent-tool call (below) runs on a third lane that is not serialized per app, so
several can run at once alongside the two request lanes. When lanes that run at
the same time can touch the same state, the app must
provide its own file or database locking.
The app owns its paths, policy, storage format, and domain behavior. This is a
reviewed trusted process like an app job, not an operating-system sandbox.
An app may request a larger per-direction ceiling with `service.max_bytes`
(integer bytes, at most 60 MiB). This is a reviewed service grant, not an
implicit upgrade for installed apps. The same limit covers the complete JSON
request envelope and complete JSON response envelope (including base64 and
metadata), before any binary response is decoded. Requests exceeding the
accepted limit are rejected while streaming, before the whole body is buffered;
the platform's independent 64 MiB HTTP request backstop remains in force.
Service HTTP body reads have a **120-second total deadline**, not a deadline
reset by each fragment. Incomplete reads return HTTP **408** and release their
reservation; the separate 15-second service execution timeout is unchanged.
Grant liveness is checked again before invocation. Pre-invocation body reads
end on deadline, disconnect or caller cancellation; they are not yet part of
the browser grant's attributed execution calls.
Storage reads outside service routes do not inherit this deadline. Near-ceiling
60 MiB service bodies therefore need roughly 512 KiB/s over that read lifetime.
The shared streaming body reader accumulates bytes rather than retaining a
list entry and source allocation for every transport fragment.

A service can narrow that ceiling for exact small routes with
`service.route_limits`, so control requests do not reserve a media-sized
allowance:

```json
{
  "service": {
    "entry": "service.py",
    "access": "public",
    "max_bytes": 62914560,
    "route_limits": [
      { "method": "GET", "path": "/actor", "max_bytes": 1048576 },
      { "method": "POST", "path": "/activity", "max_bytes": 1048576 }
    ]
  }
}
```

At most 16 entries, each exactly `method` (`GET`, `POST`, `PUT`, `PATCH` or
`DELETE`, uppercase), `path` and `max_bytes` (an integer from 1 byte to the
service's `max_bytes`), unique per method and path. A path is already
canonical: it starts with `/`, has only non-empty segments, no trailing slash,
no `.` or `..` segment, no `%`, `?`, `#`, whitespace or control characters,
and at most 512 characters. The reviewed contract records each entry as equal
`max_request_bytes` and `max_response_bytes`, sorted by path then method, and
omits the list when it is empty. Matching is exact and case-sensitive on the
method and on the path the route already received once-decoded, written as `/`
plus its non-empty segments; the query string is ignored. Same-app, shared and
public HTTP routes, agent tools (`POST /tools/<name>`) and platform policies
(`POST /<policy path>`) use that one match. There is no prefix match and no
further decoding: the app owns its route identity, so a route it reaches only
by decoding again is not matched. An unmatched route or method keeps the
whole `max_bytes` grant. A matched route's ceiling bounds the request body
read (before buffering), the serialized request, the service's stdout and a
decoded binary response, and execution admission reserves three times that
smaller ceiling plus bounded stdio overhead (described below). The ceiling
governs admission accounting only; it promises no
execution priority, queue position, availability under load or process RSS.
Adding or lowering a route ceiling narrows the service in update review;
removing, renaming or raising one widens it.

Service exchange admission also bounds decoded resources independently of
serialized bytes, in both directions: at most 524,288 work units, nesting
depth 128, and a conservative 320 MiB decoded-resource estimate per direction.
A unit is a structural mark (a string opening, container opening, comma or
colon outside strings), 24 other characters outside strings, or a number
token's measured extra parse cost: a decimal without an exponent 2 plus an
eighth of its length up to 16 characters and 2 plus half its length up to 24;
a token of at most 24 characters whose exponent field (after its sign,
leading zeros included) has one or two digits 3 plus half its length up to
exponent 22, or 8 plus half its length up to 99; any other exponent or a
longer decimal its length plus 12, plus its length beyond 24 again; an int of
more than 18 digits its digit count plus 4 over 16, plus its digit count
squared over 7,000 (a minus sign costs only its character, wherever a chunk
boundary or materialization puts it). A number cut by a chunk boundary is
charged as the whole token once it ends. Invalid marks no valid document repeats
(a closer with no open container, a backslash outside strings) cost a unit
each. Units bound the one
uninterruptible standard-library call per document, the parse, so a larger
transfer grant buys media bytes, not denser JSON; the depth stays well inside
the platform's own encoders and response validation. A body is scanned in
16 KiB chunks with a cooperative cancellation/yield point per chunk; punctuation
inside strings does not consume units, and string content (including
escape-heavy input) is scanned natively rather than one Python iteration per
escape. A number is examined only where a value can start (the document's
start, or after a bracket, comma or colon), so other digits and short ints
cost no Python step each. The scan reserves the chunks it keeps plus the next chunk's decode
before decoding it, then makes the Unicode text once by whichever exactly
charged copy is cheaper: joining those chunks, or letting the standard library
decode the bytes into a byte-sized buffer copied per widening. The remaining
estimate covers parsing (that text plus per-kind allocation bounds for each
string, list, object, element, member and number, including container growth
and the parser's key memo) and, for a response, rendering. All of it is
reserved before the standard-library parser materializes either the HTTP
request or service stdout. JSON syntax and values remain exclusively
authoritative in the standard-library parser.

A JSON response body is rendered part by part to exactly the bytes Starlette's
`JSONResponse` would produce, inside the exchange reservation and yielding
between parts, so its text is never held at its widest character's width.
Request serialization works the same way. Both reserve the growing buffer, the
largest string part (its escaped text with either its UTF-8 bytes or, when it
follows a list separator, its separator-prefixed copy, whichever is larger) and the encoder's per-level state before
encoding; request serialization adds what exceeds three serialized copies to
its execution allowance. The complete request envelope, including tool and
policy requests, has the same unit, depth and decoded-cost ceilings, counted on
its compact JSON form with the envelope itself at depth 0, so a compact body
gets the same verdict over HTTP as when materialized, except that an int
beyond 64 bits is charged an upper bound of its digits (at most two more,
without converting it) and can tip a body exactly at the limit; redundant raw
text (whitespace, longer number spellings) is real parse work and costs more
only over HTTP. Its retained estimate is each value's `sys.getsizeof` plus
allocator slack, and that walk runs pinned to the accepted runtime. The walk
reserves its own iterator stack, and every bounded copy it makes to size a long
string, before making it, and yields by the work it has done, counting each
16 KiB slice sized as many visited values. A browser grant's attribution belongs to the whole
exchange, so revoking the grant also cancels an HTTP response that is still
rendering. Large base64 scalars, 20 MiB
originals/downloads, and galleries with Unicode captions fitting the reviewed
60 MiB serialized grant remain supported in both directions. A single huge
string containing a wide character is held at that width when decoded and
again while encoded, so one beyond roughly 21 to 35 MiB (depending on
direction and whether it is a list item) is refused before it is copied.
Parsing a large
Unicode document is still one uninterruptible call proportional to its bytes
(about 0.3 s for a 58 MB gallery measured on the development host), so the
platform does not promise event-loop responsiveness for the largest media
bodies.

One process-wide 512 MiB estimated exchange budget covers body/stdio reading,
decoding, serialization, retained execution backlog and response handoff
across all lanes. Anonymous HTTP reads additionally share a **192 MiB ingress
sub-budget within that same 512 MiB total**, not an additional allowance. This
prevents stalled public bodies from taking all private/tool admission. Once a
public read completes, its sub-budget share is released while the same total
reservation continues to own the body, decoding, execution and response.
Each phase charges what it can actually hold. A body read is charged three
copies of the bytes actually received (buffer growth, reallocation and the
final copy) before each buffer growth, whatever its `Content-Length` says;
a declared length over the ceiling is still refused before reading. A request
waiting for its execution slot holds only its retained envelope estimate.
Inside the slot, before the request is serialized or any process starts, the
exchange reserves three times its accepted serialized ceiling for the input
and two stdout copies, plus bounded stdio overhead: at most two 64 KiB pending
input slices, chunk headers and bounded stderr. Each executing exchange also
reserves the two readers' bounded receive-buffer overshoot and one 256 KiB
selector-read transient (including object overhead), even for oversized
responses on tiny routes. These conservatively charged costs stay inside the
same total budget, even though callbacks run one at a time. Input writes yield
under backpressure, and both
execution paths collect whole 64 KiB output chunks regardless of service write
sizes; neither unsent-input copies nor fragment headers grow unaccounted.
The reservation is larger instead when encoding its largest string part needs
more. When the budget cannot hold
that allowance, the call answers a retryable HTTP **503** with `Retry-After`
and no service runs. Rejected processes are killed and their remaining pipes
drained without retaining their output before the runtime pin is released.
Once the service answers, the allowance is replaced by three copies of its
actual stdout plus any bounded diagnostic text, so finished responses awaiting
handoff do
not hold a media-sized allowance. Decoded cost is charged before
materialization. Once request decoding is complete, its freed
transient Unicode copy is replaced by the retained envelope estimate; the
response estimate is added to that request cost, never substituted for it.
The combined reservation stays held through HTTP response construction or the
tool/policy result handoff. Budget exhaustion while reading or decoding a
request rejects immediately rather than buffering more. Request
resource/admission violations return
HTTP 413; malformed requests within the resource bounds still return 400.
Service response structural, decoded-cost or combined-budget violations
return 502, as do malformed service responses. The existing serialized-output
execution limits are unchanged. These are conservative admission estimates,
not an operating-system RSS limit or a reduction of the reviewed serialized
media allowance; both directions share the exchange budget. Outbound ASGI
sending after Response construction and downstream consumers retaining a
handed-off tool/policy result are outside this exchange reservation.

Starting a fresh interpreter costs most services far more than their work
(roughly a second for a FastAPI entry). An entry can declare a top-level
`MOBIUS_PRELOAD = True` and end with its `if __name__ == "__main__":` block.
The platform then runs the module-level setup once per accepted revision and
forks a fresh process for each request that runs only that block, with the
request's own environment, stdio, token, deadline, and process group. The
request then exits as the interpreter would: it waits for non-daemon threads
and runs `atexit` handlers. The declaration is a promise about module-level
code. It reads no per-request value (such as `APP_TOKEN`) and no mutable app
state, which would stay frozen for the process's lifetime. It starts no
threads, opens no files, sockets, or connections that requests later use, and
sets no `os.environ` values, since each request's environment replaces them.
Do that work inside the main block or its callees. Every request shares the
setup's hash seed and any module-level random generator other than the global
`random`, which is reseeded per request. A request that no preloaded process
can take is spawned as usual.

By default a service, its preload host, and a Python job run on the platform's
interpreter and can import its libraries, which change with platform updates.
An app can instead declare its own dependencies:

```json
{
  "python": { "lock": "requirements.lock" },
  "source_files": ["index.jsx", "service.py", "requirements.lock"]
}
```

The lock is a complete `pip-compile --generate-hashes` output inside the app
source, listed in `source_files`. It must include everything the app imports,
since nothing is borrowed from the platform, and every package must have a
wheel. Apply, Store install, and Store update build a virtual environment
without system site-packages, published at `/data/app-envs/<app id>/<key>`,
where the key combines the interpreter/ABI and the lock's SHA-256. The build
installs hash-checked wheels only, so no package build code runs. pip reads no
configuration file and inherits only index, certificate, and proxy settings,
and URL credentials are removed from any diagnostics returned. The build then
runs `pip check` and a smoke run. Both pip steps start the interpreter
isolated (`-I`), so a `pip` package in the app's source cannot replace pip,
and `pip check`, whose interpreter start runs any `.pth` lines the locked
wheels installed, runs in an agent room where the host can build one. The
smoke run executes the service entry's module-level setup (everything but its
`__main__` block), or else a Python job's top-level imports. A Store install
or update runs it before the owner has approved the app, so on a host that can
build agent rooms it runs inside one: no network, the source and environment
read-only, inert `APP_*` values and throwaway storage. A host that cannot
build rooms runs it as the backend user. Each build step runs in its own
process group, killed when the step ends or after its time limit (60 s for the
smoke run). That cleanup is best effort, since a process that calls `setsid`
leaves the group, but a build never waits past its limits. A matching
environment is reused. A build failure fails the Apply or install with pip's
diagnostics, which name the package, and the previous revision stays live. A
Store install or update builds from the fetched package before its database
transaction, so it smoke-tests the fetched service. If the owner's local edits
merge into that update, the merged service is not what was tested. A merge
that changes the lock is refused rather than built inside the transaction.

The declaring revision's service, preload host, and every job run with the
environment's `bin` first on `PATH`, so a spawned `python3` is the app's too.
The service and preload host start with the environment's interpreter, and so
does a job whose shebang is `#!/usr/bin/env [-S] pythonX[.Y]` or an absolute
Python path. A shebang that names Python in any other form is rejected when
the app is applied or installed. Other jobs keep their own interpreter.

Nothing falls back to the platform interpreter. After an image replacement
that changes the interpreter, the key no longer matches, and an accepted
revision whose manifest cannot be read is treated the same way. A revision
with no `mobius.json` at all is deliberately undeclared, because accepted
revisions may legitimately lack one. Service calls
answer 503 and the app's jobs log a failure until the background setup runner
rebuilds from the accepted lock after boot and update settlement. This may
need network; failures and explicit retries are available at `/api/setup`. Environments that no retained runtime
revision references are removed with those revisions.

Apps may also declare `"setup": {"steps": ["restore.sh"], "apt": ["foo (>= 2)"]}`.
Scripts ship through `source_files`, need a shebang, and support `check` (exit
0 ready, 1 needs apply, 2 conflict) and idempotent `apply`. The background
runner uses accepted source as cwd, runs as `mobius` after readiness/update
settlement, and combines all APT requirements. It does not gate app launches.
A Store app's scripts and packages are named on its access request, and a pass
skips the app until the owner accepts it. The permission is read again before
each of the app's steps, so taking access back during a pass stops the rest of
them; a step already running finishes.
Instance declarations use `/data/customizations/mobius.json`. Owner-authenticated
`GET /api/setup` shows status/running steps; `POST /api/setup/rerun` cancels
the running step and starts a fresh pass. Instance scripts need no `source_files`. See the
platform-maintenance skill for setup guidance. No UI or ad-hoc install capture.

Same-app calls use `/api/apps/{app_id}/service/{path}`. An app can expose a
reviewed service to other installed apps at `/api/services/{service_id}/{path}`
by setting `access` to `apps`, or additionally expose anonymous calls at
`/api/app-services/{service_id}/{path}` by setting it to `public`. Anonymous
requests are counted per public service, 60 a minute by default across all its
visitors, and one visitor may use at most a quarter of that allowance (never
less than 60). A visitor is the client address the deployment's proxy reports
(the rightmost `X-Forwarded-For` entry, read only from a peer on an internal
network); a client reaching Möbius directly is its own network address. Two
proxies in a row count every visitor of one outer proxy address together. A
public service whose product needs a faster cadence may declare
`service.public_requests_per_minute`, from 60 to 600, which the owner accepts
with the rest of its capability contract;
that reviewed number is the service's ceiling. Request polling suits
turn-based or slow-changing state; it is not a real-time transport. `service.id`
is the stable public contract and does not change when the app's display name,
manifest `id`, repository, or installed slug changes. These are explicit
install-time grants and do not widen the service app token's accepted
permissions. The generic routes are the whole contract: the platform does not
carry app-specific path aliases. Services receive the same `APP_ID`, `APP_SLUG`,
`APP_STORAGE_DIR`, `API_BASE_URL`, and short-lived `APP_TOKEN` environment as
other reviewed app-owned processes. The token's authority follows the caller.
An authenticated invocation's token carries the app's own authority. A public
invocation acts for an anonymous visitor, so its token has a narrow scope: it
may read the owner's identity (with the app's `identity_manage` grant) and app
list and send the owner a notification, and every other route refuses it. In
particular it cannot start or drive the owner's agents, so an anonymous visitor
cannot spend on the owner's provider accounts. A service reached only through
an authenticated caller (`self` or `apps` access) additionally receives the
provider-credential locations `DATA_DIR`, `CLAUDE_CONFIG_DIR`, and `CODEX_HOME`,
so it may run a provider CLI as its scheduled job can; a publicly reachable
(`public`) service never receives them. None of this is a filesystem sandbox:
a service is owner-installed reviewed code with the platform's file access.
Paths under `tools/` are reserved for agent tool calls; HTTP callers get 404
there.

Project output formats are app-owned too. A `project_templates[].artifact_types`
declaration names the source extensions, preview kind, output path, and reviewed
builder script. Core confines execution and publishes the resulting artifact;
it does not contain Website or LaTeX builders. The sole built-in builder is the
platform's inert app-source preview because it must use the platform compiler.

## App API

The public surface is deliberately small:

```js
const caps = window.mobius.capabilities

caps.available('media.microphone.capture', 1) // boolean
caps.describe('media.microphone.capture')     // reviewed declaration | null
caps.list()                                    // sorted declared names

const session = caps.open('media.microphone.capture', {
  maxDurationMs: 8000,
})

session.on('level', updateMeter)
await session.ready
const result = await session.finish()
// result === await session.result

session.cancel()
```

For spoken conversation, open it with `stream: true`. Mono sound then arrives
live as `samples` events (`Float32Array`, at the rate `ready` reports), with
the device's own playback and steady noise removed, and the result's `samples`
is empty. Removing playback puts Android in call mode, which can move the
device's sound off a Bluetooth speaker; `keepEcho: true` avoids that, and the
app then hears its own playback. Live sound may be declared for up to four
hours and ends early when the app or Möbius itself is hidden, or the microphone
is lost; a finished recording always ends within 60 seconds. The app can keep
the live sound it receives, so the declared duration, shown to the owner at
review, is what limits how much it hears per session. A visible app can hold a
screen wake lock meanwhile (`navigator.wakeLock.request('screen')`); hiding the
app releases it, and the app asks again when it is shown. Request it from the
app's own page: Chrome and Edge refuse it to a page the app nests.

Camera recording uses the same session API:

```js
const session = caps.open('media.camera.capture', {
  facingMode: 'environment',
  maxDurationMs: 180000,
  audio: false,
})

session.on('progress', ({ durationMs, bytes }) => updateCaptureProgress({
  durationMs,
  bytes,
}))

const ready = await session.ready
// ready: { mimeType, width, height, audio }

// Optional: ask the trusted shell to paint its live preview over this app's
// viewfinder. Send again after the viewfinder moves or resizes.
const rect = viewfinder.getBoundingClientRect()
session.control('preview-rect', {
  x: rect.left, y: rect.top, width: rect.width, height: rect.height,
})

const recording = await session.finish()
// recording: { mimeType, durationMs, width, height, bytes: ArrayBuffer }
const video = new Blob([recording.bytes], { type: recording.mimeType })
```

Camera v1 accepts `environment` (the default) or `user` facing mode, a positive
`maxDurationMs`, and an `audio` boolean that defaults to `false`. The requested
duration is clamped to the reviewed manifest ceiling. The provider requests the
preferred facing camera from the browser, records through `MediaRecorder`, and
returns only the final bytes and metadata—not a `MediaStream`, track, or DOM
handle. `progress` reports the current `{durationMs, bytes}` retained in memory.
An app can send `control('preview-rect', {x, y, width, height})` to position an
optional host-owned live preview inside its canvas. The shell validates and
clips that rectangle, paints a non-interactive video layer, and removes it when
capture releases the camera. The stream itself never crosses into the opaque
app frame.
The reviewed `max_bytes` ceiling is always enforced, including the recorder's
final chunk. Manifests default to 60 seconds and 128 MiB; v1 accepts reviewed
ceilings from 100 milliseconds to 5 minutes and from 64 KiB to 256 MiB.

Every `open()` returns the same `CapabilitySession` shape:

| Member | Contract |
|---|---|
| `capability` | Stable name used to open it |
| `ready` | Resolves when the provider is usable; rejects if setup fails |
| `result` | Resolves once with the final value; rejects on failure/cancel |
| `on(event, fn)` | Subscribes to provider-defined progress events; returns unsubscribe |
| `control(action, value?)` | Sends a provider-defined control and returns `result` |
| `finish()` | Generic `control('finish')` shorthand |
| `cancel()` | Idempotently aborts and locally rejects pending promises |

One-shot providers can use:

```js
const files = await caps.invoke('files.open', { accept: ['image/*'] }, {
  signal: abortController.signal,
})
```

`invoke()` is `open()` plus `result`; it does not define a second transport.
Callbacks and functions never cross the frame boundary. Streaming/progress is
represented by named events, and binary results use structured cloning with
transferable buffers where supported.

## Wire protocol

There are five messages:

```text
frame -> host  moebius:capability-open
frame -> host  moebius:capability-control
host  -> frame moebius:capability-ready
host  -> frame moebius:capability-event
host  -> frame moebius:capability-result | moebius:capability-error
```

All carry `requestId` and `capability`. Open also carries `version` and `input`.
Control carries `action` and optional `value`. Event carries `event` and
`value`. Result carries `value`. Error carries stable `code`, DOM-style `name`,
and owner/app-readable `message`.

The host binds each request to the exact `contentWindow` that opened it. Payload
app ids are never identity. Only the visible frame may open sessions. Controls
from other frames, duplicate request ids, undeclared names, version mismatches,
and stale results are ignored or rejected without changing another session.

One undeclared request is the documented exception to routing new shell
operations through this broker: `moebius:owner-grant`, behind
`window.mobius.ownerGrant.request(action, scope, body)`. It asks the shell to
confirm a sensitive action with the owner in a sheet the shell draws outside the
frame; only the owner's tap records a short-lived, single-use grant on the
server, and the frame never receives it. A confirmation is a restriction, not a
power, so it must not cost the owner a consent row or make a Store app dormant;
`fileExport` and `clipboard` are the precedent. It keeps the broker's identity
rules: the host binds it to the exact visible `contentWindow`, the app id is
never taken from the payload, and the sheet's words come from the server. The
shell acks a request it accepts, and the runtime rejects it after a short wait
without an ack, so a tab whose shell predates the request fails fast. Every app
token is refused at the guarded routes without a grant, whatever its manifest
declares, because each of them writes to GitHub under the owner's account or
allows one of the owner's connections or devices. Asking adds no consent row and
cannot make an app dormant.

## Provider contract

The host registry maps a capability id to:

```js
{
  version: 1,
  exclusive: true,
  // Optional per-request policy for a capability with both read-only and
  // resource-owning operations. Receives {input, activeInput} and returns
  // 'share', 'replace', or 'reject'. It takes precedence over `exclusive`.
  contention({ input, activeInput }) { return 'reject' },
  onDeactivate: 'finish',
  preserveOnDetach: false,
  async open({ input, declaration, channel }) {
    channel.ready(metadata)
    channel.event('progress', value)
    channel.result(value, transferables)
    // or channel.error(error)
    return {
      control(action, value) { /* finish/cancel/provider controls */ }
    }
  }
}
```

The generic host owns correlation, declaration/version checks, exact-source
binding, active-frame checks, queued controls before readiness, terminal
settlement, and teardown. Providers own input validation, browser APIs, result
shape, event names, contention/exclusivity, and feature-specific cleanup. A
`replace` decision cancels and settles the matching older session before the
new request opens; use it only when the new user intent honestly supersedes the
old work. The replaced consumer receives an `AbortError` with code
`superseded`, so it can preserve a resumable checkpoint and explain the handoff
instead of presenting a generic failure.

Provider methods must be idempotent under repeated finish/cancel, release every
browser resource, and tolerate cancellation after the app frame has gone away.
They must clamp requests to reviewed declaration limits rather than trusting
app input.

`preserveOnDetach` is exceptional and platform-reviewed. It is reserved for a
background grant whose independent, owner-visible stop surface survives frame
replacement. A preserving provider receives `control('detach')`, must drop the
old frame channel without ending the grant, and must offer a narrow reattach
operation bound to the same app-owned identity. Ordinary providers keep the
default `false` and are cancelled on frame or host teardown.

## Lifecycle and grants

The initial lifecycle vocabulary is deliberately small:

- `active_frame`: the capability may run only while its app is visible. The
  provider chooses whether deactivation finishes useful partial work or
  cancels it.
- A future `background` lifecycle must be a separate reviewed capability and
  must not emerge accidentally by leaving a cached iframe alive.

Browser permission prompts remain authoritative for camera/microphone/location.
Möbius review answers a different question: *may this installed app ask?* A
future grant store may support `once`, `while installed`, and `deny` without
changing the app API. The effective grant is always the intersection of:

```text
manifest request ∩ installed review ∩ owner grant ∩ host support ∩ live context
```

For `media.camera.capture` v1, cancellation or frame teardown settles the app
session immediately even while a browser permission prompt is pending. Browsers
do not expose a way to dismiss that prompt programmatically; if it later grants
access, the provider stops the newly returned tracks without starting a
recorder. Finish before readiness fails rather than manufacturing an empty or
invalid video. Finish after readiness returns the useful partial recording.
A `media.call` v1 session ends with an `aborted` error when its app is hidden,
its frame is torn down, or it is cancelled, including while the shell is
still asking the owner, and with a result when the app finishes it, the owner
presses the shell's End, or `max_call_minutes` passes. Every path closes every
peer connection, stops every device and shared screen, removes every painted
tile and the shell's prompt and indicator, and closes the call's audio
context. A call cancelled while a device prompt is open asks for no further
device.

### Paired devices are allowed one at a time

An app may use a device the owner paired through Connect (a laptop, a server)
without managing Connect. `permissions.use_devices: true` lets it list the
devices' names and whether they are online, nothing more. The owner then
allows one device for one app on the shell's confirm sheet (owner grant
`device`); the answer is stored on the device's own record under the app's
installation id. A withdrawal, unpairing the device, taking back the app's
access or deleting the app ends it, and an app restored from the trash must be
allowed again. Source:
`backend/app/routes/app_devices.py`.

- **Only the reviewed service runs commands.** `POST /api/connect/hosts/{id}/exec`
  and that command's `output` and `cancel` routes accept the app's private
  service token on an allowed device. The app's frame, its jobs, a public
  request, a delegated helper and a shared-browser guest are refused, so page
  code can only ask for what the service's own routes offer. The owner's agents
  and the app's own agent may call the service like the page, with the same
  limit.
- **Only its own commands.** Each command records the installation that started
  it; the service cannot read, stop or list anyone else's. Pairing, renaming,
  unpairing and every other Connect route stay with `connect_manage`.
- **Ending access takes effect at once.** After any of these, the next command
  is refused and the running ones are asked to stop. The same happens when an
  update pauses the app for review or drops the permission, but there the
  owner's answers stay: once the app is accepted, or declares the permission
  again, it finds the same devices allowed.

## First-open consent for Store apps

A Store-installed app is dormant until the owner accepts what it asks for, once,
in one all-or-nothing request shown the first time it is opened. Install only
stages the app. Source: `backend/app/app_consent.py`.

- **Declared vs accepted.** The declared side is the reviewed capability
  contract. The accepted side is `App.accepted_consent`: the rows the owner
  accepted (id and rank), a row-vocabulary `version`, and who, when and how
  (`owner`, `platform` for first-boot apps, `migration` for apps that existed
  before this shipped). Saving rows, not the contract, means rewording or
  re-deriving rows can never turn an old answer into a new question.
- **When it asks.** An app that asks for nothing is never asked. Otherwise it is
  *dormant* (`app_consent.dormant`) until the owner answers: it was never
  accepted, or its contract now asks for a row, or a
  higher level of a row, that the accepted answer does not cover. A narrower or
  equal request never asks. A dormant app gets no app or job token (`409
  consent_required`), no service invocation, no system-prompt fragment and no
  agent tools. Token validation (`deps._enforce_app_scope`) refuses a dormant
  app, and every app, job and service credential carries the id of the
  acceptance it was issued under, so a token from before a revoke stays dead
  after re-accepting. Revoking never touches the app's install identity (token
  nonce, storage generation, publications). The first acceptance starts the
  `initialize_on_install` run that install could not; that job should be
  idempotent, because a revoke followed by a new acceptance starts it again.
  Setup passes skip a dormant app too, so its scripts, system packages and
  Python environment are restored by the pass that every acceptance queues. The
  first run of an app that declares `setup` starts at the end of that pass,
  whether or not its setup succeeded; the acceptance records that it is still
  due (`first_run_due`), so a restart in between does not lose it.
  Install stages the rest the same way: a dormant app's shared skills are set
  aside (inside `_sync_app_skills` and `restore_app_skills`, so install, update, apply and
  recover all follow it; the tombstone is the one uninstall uses) and come
  back on acceptance, scheduled runs log `skipped: waiting for owner approval`
  instead of timing out, and an update that pauses an accepted app sends the
  owner one notification so an app they rarely open does not stop silently.
- **Who can answer.** `POST /api/apps/{id}/consent` takes the digest of the
  request that was shown and accepts only a human owner session
  (`get_current_owner_for_owner_input`): agent runs, delegated helpers, apps and
  shared-browser guests are refused. `DELETE` makes the app dormant again.
- **Rows come from one place.** `rows_from_contract` turns a contract into
  rows with their wording and a platform-defined `critical` flag (an app cannot
  mark itself harmless). The install preview returns the same `access_rows`, so
  the install dialog and the first-open request never keep separate wording.
  `HANDLED_DATA_KEYS` plus a test fail the build when a new contract permission
  has no row.
- **Not yet covered** (next steps): install-time effects (schedules, skills,
  the first-run job) still start at install; a Store update's new grants still
  apply before the owner answers; local and agent-built apps are not gated;
  there is no Settings screen for revoking.

## App agent access

An app's `agent` declaration (`scope`, `allow_tools`, `reason`, `connections`) decides what
every agent it starts can reach (manifest shape in the `building-apps` skill). Source: `backend/app/agent_roles.py`,
`backend/app/agent_gateway.py` and `backend/scripts/mobius_fence.py`.

- **Scopes.** `tools` starts in an empty folder and reaches only what its
  tools give it, `read` reads the app's files and data, `edit` reads and
  changes them, and `admin` has full access and omits `allow_tools`. An app
  that declares no scope keeps full access. The older `agent_role` field, and
  any scope name not in this list, is a manifest error rather than ignored,
  and a stored declaration Möbius cannot read runs as `tools` with no tools.
- **The room.** A Tools, Read or Edit agent runs whole in a room built
  before it starts: Landlock walls (system folders read-only, the app's storage
  directory read-only or writable by scope with ordinary files only, nothing
  else), a seccomp connect guard that admits only the room's door (only TCP
  sockets, plus route netlink to list interfaces; no TCP Fast Open), and
  `no_new_privs`, with signals scoped to the room. Each grant (scope and tools)
  has its own durable home in the chat's folder, holding its sessions, and
  Möbius never writes into it: what it hands the runtime sits in a read-only
  folder beside it. A host that cannot build rooms (Linux
  6.12 or later with libseccomp) does not start the agent.
- **The agent key.** The run's bearer is the app's own credential bound to the
  live run (`auth.create_app_agent_token`), carrying its scope, tools and
  provider. `AgentKeyScope` refuses it everywhere except the Agent Gateway, the
  app's own storage by scope, and the routes of declared tools; route checks
  still apply after it. The room's door is this server on its own loopback
  address (`agent_roles.ROOM_HOST`, 127.0.0.2), and a request that arrives on
  that address must carry only agent keys, so a credential a room finds
  anywhere else (a file, a message) is refused there.
  The server tells a room's request by the address it arrived on, which no
  header can change. The key stops working as soon as the app's scope
  differs from its grant. Any change of scope, tools or consent (apply, Store
  update, revoke) also ends the app's running agent turns through the
  ordinary chat Stop; a Stop that fails is reported.
- **The Agent Gateway.** `/api/agent-gateway/v1/...` serves only the run
  provider's model endpoints (Claude, Codex, Möbius models), drops provider-run
  tools the app did not declare (including any tool the provider would run in
  its own container) and hosted MCP servers, refuses a request that forces a
  removed tool or asks the provider to fetch content from a web address, and
  adds the owner's login outside the room.
- **Tools.** An agent's own tools (shell, file edits, planning) always work,
  inside its room. `allow_tools` adds Möbius tools that reach beyond it. `web` is
  provider-hosted search through the gateway plus `open_page` through the
  guarded `/api/proxy`; each opened page is recorded as an `app_agent_web`
  activity. `notify` is `notify_owner`. `ask` is `owner_input` question and
  approval requests on the run's own chat (a confined key is an agent run of
  that chat; an approval's work claim is namespaced to the app and chat;
  secret and restart requests are refused). Asking never ends the turn: the
  open requests are shown on one card when it ends by itself.
  `screenshot` is `app_screenshot`: Möbius captures the app's own standalone
  page outside the room, with a sign-in bound to the run. That capture browser
  is signed in as the owner, so the app's page could navigate it; the popup's
  consent covers this, and a capture sign-in limited to the app is a planned
  narrowing. `helpers` is `spawn_agent` and its siblings for the run's own chat's
  helpers. `keys` opens only the vault's borrow route (`/api/keys/use/...`):
  the vault attests the app from the agent's key, so the agent uses exactly
  the keys and sites the owner approved for that app, never reads a value and
  never asks for a key; each use is recorded as an `app_agent_web` activity
  (key and site). Routes that hand out keys or secrets (agent and app key
  requests, sealed secret cards) also refuse a confined key themselves
  (`deps.refuse_app_agent`). Every agent an app owns runs at the app's scope: a helper's chat
  belongs to the app that owns the delegation, so its runs get a room and an
  agent key with the same grant (never a delegation token).
  `<app>.<tool>` (such as `memory.search`) offers that one installed-app tool
  through `/api/agent/app-tools`, which serves a confined key only that exact
  app and tool (agent-facing names can collide, so they are never the
  authority). A new tool is one `agent_roles.TOOLS` entry naming its control
  tools, key routes and gateway types.
- **Consent.** One `agent_role` row whose scope names what the declaration
  reaches (`data:read`, `data:write`, `tool:<name>`), so an update asks again
  only when it adds reach, and shows only what it adds. The popup shows the
  scope's label, the platform's description of what it grants, the app's
  reason and the requested tools. Admin and undeclared agent apps use the
  critical `agent_start` row ("Full access to your Möbius"), which covers every
  confined scope; dropping an accepted scope asks for it.
- **The owner's connections.** App chats get none of the owner's MCP
  connections, except that an `admin` declaration may name managed services in
  `connections` (`<manager>/<service>`, such as `google/calendar`; names from
  `connection_managers`). That app's own chats then get exactly those
  connections, and their helpers never more than the chat that started their
  helper tree (`agent_roles.owner_connection_urls`). A chat the app started
  with narrower `agent_access` runs confined and gets none, and a confined
  scope cannot name any. A Store app asks with an `agent_connections` row
  naming each connection, so adding one asks again; for a local app the
  declaration is the owner's grant. For an Admin app this is least privilege
  by default rather than a wall: its agents already have full access.
- **History.** A confined agent continues only its own grant's session. The
  chat transcript is never reseeded into a room, because it may hold what a
  wider grant (or the era before scopes) read.
- **Other programs.** A room sees its own processes and no others: the
  supervisor opens their details in `/proc` for it (`mobius_fence.py`). Another
  process's command line can hold what the owner's private chats are about.
- **Not yet covered:** app jobs and services still run unconfined, and can read
  every process's command line, so nothing secret may be passed as an argument
  (`mapi` and platform scripts send bearers through a pipe); searches that run
  at Anthropic are not recorded one by one; the screenshot capture browser holds
  the owner's sign-in rather than one limited to the app.

## Stable error codes

Providers may use DOM-style names for familiar browser handling, but app logic
should branch on stable codes:

| Code | Meaning |
|---|---|
| `undeclared` | Missing from the installed contract |
| `unavailable` | Host/browser/provider cannot supply it |
| `version_mismatch` | Requested and installed/provider versions differ |
| `not_active` | Request came from a non-visible app |
| `busy` | An exclusive provider already has a live session |
| `invalid_request` | Input failed provider or transport validation |
| `denied` | Owner or browser denied access |
| `aborted` | App, host lifecycle, or teardown cancelled it |
| `limit_exceeded` | A reviewed byte ceiling was exceeded |
| `provider_error` | Unexpected provider failure |

Errors must say what the user can do next when there is an action. They must not
expose shell tokens, paths, browser internals, or another app's activity.

## Capability taxonomy

Add primitives only after a real app needs them. Likely families are:

- `media.microphone.capture`, `media.camera.capture`, `media.call`
- `device.storage`, `device.asset-cache`
- `network.direct` (exact outside origins for images and requests; `media.call`
  names its STUN/TURN servers the same way)
- `files.open`, `files.save`
- `clipboard.read`, `clipboard.write`
- `location.tracking` (phone app), `location.current`, `location.watch`
- `notifications.request`, `share.open`
- `device.midi`, `device.serial`, `device.bluetooth`
- `display.fullscreen`, `display.wake_lock`
- `chat.owner-requests.answer` (the owner answers another chat's request over
  the app)

The current `workspace.screen-control` provider is intentionally narrower than
a general DOM or browser-debugging bridge. Only an app-owned support chat can
be bound to a session. The owner must start current-tab capture from a visible
app gesture, an active-only shell pill keeps Stop available after navigation,
and the provider exposes no arbitrary script execution. The session may remain
active while its app is behind another workspace view so the support agent can
investigate that view; frame teardown, capture stop, relay disconnect, expiry,
or the owner/agent Stop path releases it.

Today external HTTP remains an app-token-authenticated server surface rather
than a host session. Its reviewable permission should describe destinations and
methods; wildcard access can remain possible through explicit owner approval.
Moving credential possession into a generic host request transport would not
change that authorization model. Likewise, app storage and cross-app access are
durable server capabilities, not browser-session providers.

### Direct requests to declared outside sites

Some providers require that searches and media loads come from the person's own
device rather than a server proxy (GIF providers are one example), and the
opaque app frame's policy otherwise allows no outside image or request origin.
`network.direct` lets an app declare up to eight exact HTTPS origins:

```json
"capabilities": {
  "network.direct": {
    "version": 1,
    "reason": "Search and show GIFs from KLIPY.",
    "origins": ["https://api.klipy.com", "https://static.klipy.com"]
  }
}
```

There is no broker call. Once the owner accepted the grant, that app's frame
policy adds the origins to `img-src` and `connect-src` only; scripts, styles,
fonts and frames never widen, so the grant cannot add code. The origins are the
consent row's scope, so a new site asks again and dropping one does not. An app
still waiting for consent gets none, and the frame's validator changes with the
grant so a cached frame never keeps an old policy. Wildcards, paths, plain HTTP,
port 0, IP literals and bare hosts without a public name are refused, and so
are local, private-use and special-use names (`.local`, `.internal`, `.arpa`
including `home.arpa`, `.localhost`, `.test`, `.invalid`, `.example`,
`.onion`, `.alt`). This is a name check at manifest validation, not a network
boundary: the platform does not resolve the names. The owner reads that those
sites see the device's internet address and what the app asks them for.
A published public app runs in the same frame, so its visitors' devices reach
those sites too.

### Small device-local app state

`device.storage` lets an opaque mini-app remember a small JSON value in the
current browser profile without inventing an app-specific `postMessage`
protocol. The shell partitions values by both app id and installation nonce,
so uninstall/reinstall or id reuse cannot expose a previous installation's
state. A public hosted app uses the same capability messages and the same
partition identity as its signed-in view.

Declare a reviewed `max_bytes` ceiling, then use one-shot operations:

```js
await window.mobius.capabilities.invoke('device.storage', {
  operation: 'set', key: 'visitor-bookings', value: bookings,
})
const bookings = await window.mobius.capabilities.invoke('device.storage', {
  operation: 'get', key: 'visitor-bookings',
})
```

Supported operations are `get`, `set`, `remove`, and `list`. Keys are short
app-owned identifiers; values must be JSON. This storage is best-effort and
device-local: clearing site data removes it, it is not synchronized, and it is
not a substitute for `window.mobius.storage` when data belongs to the owner or
must be shared between visitors.

### Large public assets stored on one device

`device.asset-cache` lets an app install checksum-pinned public assets into
the current browser without granting the opaque app frame ambient origin
storage. It is intended for large, regenerable inputs such as an on-device ML
model, not owner-authored data or a server-side application database.

The app declares reviewed byte ceilings and supplies an exact package manifest
for each operation: a package key, public HTTPS asset URLs, total sizes, and a
SHA-256 for every bounded chunk. The shell:

- partitions Cache Storage by installed app id;
- asks for persistent browser storage only during an explicit install gesture;
- downloads bounded byte ranges through an owner-only, SSRF-safe transient
  relay when cross-origin range requests are unavailable;
- verifies every chunk before retaining it and resumes only verified chunks;
- leaves a previous complete package intact until its replacement is complete;
- prunes abandoned partial versions and enforces the reviewed total app partition;
- streams cached chunks back through transferable capability events; and
- purges the app partition on explicit app-data removal and every Möbius cache
  partition on logout.

The Möbius server makes those downloads, so the sites they may come from are
the grant, as with `network.direct`. The declaration lists `origins`, exact
HTTPS origins such as `https://models.example.com`; adding one asks the owner
again. A declaration that omits `origins` uses the app's reviewed
`network.direct` origins, and with neither the app can download nothing. The
relay refuses any asset URL, and any redirect hop, that is not on a reviewed
origin, so list the host a redirect lands on too (a GitHub release download
ends on `https://release-assets.githubusercontent.com`).
When it refuses one, the install fails with the capability error
`origin_not_reviewed`; the owner can review the app's download sites to allow it.

No asset is retained on the server. Browser persistence is best-effort: an app
must state that installation is per device and browser profile, report whether
the browser granted persistent storage, and tolerate user-initiated site-data
removal. `status`, `install`, `read`, and `remove` use the ordinary capability
session API; the app remains responsible for presentation, interpretation, and
licensing of the bytes. A `read` consumer sends `control('next')` after taking
ownership of every `chunk` event, so neither message port accumulates a whole
large package in memory.

### Answering a chat's request from an app

`chat.owner-requests.answer` lets an app that lists decisions waiting in the
owner's chats let the owner answer one without leaving the app. The app never
answers: it asks the owner's own shell to show that chat's open question or
approval on the chat's own card (`OwnerRequestsPanel`) in a sheet over the
app, and only the owner's tap there answers it.

```json
"capabilities": {
  "chat.owner-requests.answer": {
    "version": 1,
    "reason": "Answer waiting decisions without leaving the app."
  }
}
```

```js
// Inside the click handler: the sheet opens only in answer to a live tap.
const { outcome } = await window.mobius.capabilities.invoke('chat.owner-requests.answer', {
  chatId, requestId, revision, suggested: 'Merge',
})
// outcome: 'answered' | 'dismissed' | 'stale' | 'not_found' | 'refused'
```

- **Authority is unchanged.** The shell reads the chat and submits the
  owner's answer with the owner's own session through the chat's ordinary
  answer route (`POST /api/chats/{id}/input-requests/answers`), so the chat
  access check and the request's exact id and revision
  (`owner_input_requests.offered`) stay the boundary. There is no new token,
  grant or answer role; the app learns only the outcome, never the answer.
- **Who and when.** Only the owner's own shell serves it: a shared browser, a
  chat block, a standalone app page or a public app gets `unavailable`. The
  shell also requires its own document's transient user activation (a tap in
  the frame activates its ancestors), so an app cannot raise the sheet
  unprompted (`denied`); a browser that cannot report activation does not
  block. One sheet at a time in the owner's whole shell, whichever app pane
  asks (`busy`); hiding the app or detaching its frame takes the sheet down
  (`aborted`).
- **Which request.** `chatId` and `requestId` name one request the chat
  currently shows the owner (its `owner_requests` entry). Anything else,
  including a chat the owner cannot read, resolves `not_found` without a
  sheet. Restart and secret requests resolve `refused` without a sheet: a
  restart is pressed in its chat and a secret goes to its sealed form, so open
  the chat instead. When the optional `revision` differs from the request's
  current one, the sheet shows the current wording with a notice and without
  the app's suggestion.
- **The suggestion.** `suggested` is an option label as the request offers
  it. The card only tags that option "Suggested by <app>"; nothing is picked,
  and Submit, like on the shell's other sheets over an app, wakes only after
  the sheet has been seen still for a moment.
- **Outcomes.** `answered` once the server accepted the owner's answer here;
  `dismissed` when the owner closed the sheet without sending an answer (once
  an answer is on its way, the sheet stays until the server settles it);
  `stale` when the owner's Submit found that the request had closed, or its
  chat had been deleted or become unreadable, since the sheet opened (what
  the owner typed reaches that chat's message box when it is next opened);
  `refused` as above, or when the server refused the owner's answer.

### Phone location tracking

`location.tracking` controls the location recorder of the Möbius phone app,
which exposes it only to the shell's top frame. The provider wraps the shell's
single controller, so every app sees the same tracking state:

```js
await window.mobius.capabilities.invoke('location.tracking', { operation: 'start' })
```

Operations are `get`, `start`, `stop`, and `set-options` (`options.interval`
in milliseconds, clamped to 1 second–1 hour, and `options.distance` in
metres). Each returns `{available, enabled, status, options}`. In the phone
app these describe that phone. Outside it, `get` reports `available: false`
with the state the owner's phones last reported (each phone reports only its
own record; `enabled` when any phone is tracking), read-only, and the other
operations reject with `unavailable`. Requests are `active_frame`: only a visible app can change
tracking. Once started, recording continues in the background under the
operating system's location indicator; the phone uploads fixes to the owner's
server, and an app reads them from `/api/location/positions` only with the
reviewed `location_history_read` permission. The trail is the installation
owner's own: a shared-browser guest, and any app, service or agent working for
one, gets 403 on every `/api/location` route.

### Passive transcript sessions

`chat.blocks.passive` v1 lets an app's `"interaction": "inline"` chat blocks
run its accepted code in a hidden, inert frame while the block is near the
viewport, so the block can show current status and an in-place Confirm. It is
an execution capability, not an HTTP permission: the app keeps its ordinary
app token and server grants, so this is not a read-only sandbox. Its contract
requires read-only module startup and session hydration, and the app may cause
an effect only after the owner's explicit `confirm`, which it must check again
itself. `activate` and `cancel` are effect-free requests to prepare or
withdraw a confirmation; that is why an unacknowledged `confirm` survives a
document reload as a recovery hold while an unacknowledged `activate` or
`cancel` does not. The review copy says so: after the owner presses Confirm the
app can act, for example publish a change. Omission is no grant; existing
owners are never auto-granted it, and declaring it is a reviewable widening.

Admission is server-owned. `AppOut.passive_block_module_digest` (also injected
into the frame and folded into its ETag) is non-null only when the owner's live
grant exists and the immutable applied runtime manifest declares the
capability; it is the content address of the applied compiled bundle. It is
computed once per (runtime revision, bundle) pair, never from the editable
manifest, and a missing runtime cache is reported as unadmitted rather than
rebuilt during serialization. The frame verifies the transferred module bytes
against that SHA-256 before evaluation; without a digest or WebCrypto it does
not run the module. That integrity check also applies offline, but admission
then reflects the last digest the shell received: a cached app list and frame
can run cached, admitted bytes, so a revocation takes effect once the shell
reaches the server again. An admitted module that does not export
`appBlockSessions = true` is never mounted as its ordinary view on this path;
the block falls back to an explicit, visible open. That verdict belongs to one
applied revision; after an update the block negotiates again.

`chat.blocks.ask` v1 extends an admitted passive session with one more
host-drawn control. The app reports only references (`{id, code, rev}`, 1 to
12, strict ASCII patterns; `rev` is a lower-case hex token naming the reported
state) to things the chat's agent should fix. The host draws its own **Fix in
chat** button, and when the owner presses it, the host sends an owner message
written entirely by the host: a fixed sentence naming the app, then one
`<app slug> · <id> · <code>` line per reference. The app supplies no words,
receives no event, and the press causes no app effect. The host draws an ask
only on the newest block of its app and intent in the chat the transcript
attests, never while an action is confirming or busy or during recovery. The
message's client id is a hash of the chat, the block's saved content and the
sorted references with their revisions, with no clock in it, so the server's
existing duplicate-message check posts the same ref set about the same state
once across retries (including after a lost acknowledgement), reloads, devices
and concurrent taps; a new `rev` makes a new ask possible. The block identity
is its saved content, not its occurrence: identical blocks in one chat share
one ask. It is a deduplication key and grants nothing. The host does not attest
that a reference exists or that its code is accurate; it is the app's report.
Admission mirrors passive execution: `AppOut.passive_block_ask` is true only
when the owner's live grant exists, the immutable applied manifest declares it
and passive execution itself is admitted. Only then does the session list
`ask-v1` in its features. Declaring it is a reviewable widening.

An app's own **components** (`contributes.components`,
`backend/app/app_contributions.py`) use the same session to draw something of
the app's in a reply, or in a window the owner opened from a button. They are
not a runtime capability and ask for no permission of their own: admission is
the accepted contract's `contributes` and the immutable applied manifest's, and
`AppOut.contributes.frame_digest` names the bundle. The frame is visible and
takes input, so the app's other grants work in it as in its ordinary view; it
may navigate only as a view opened in a transcript may, and one in an answer
only right after a press or key in it. Its session lists
`component-v1` and carries `{component, place, data}` unread; `data` is
untrusted, like an intent. It reports a height, which the host bounds, whether
it is in use, and that it is done. Idle ones share the session frames' cap; one
in use, or opened from a button, keeps its frame until it stops, is closed or
its chat leaves the screen, and only one per app may be in use. One placed in
`new-chat` is drawn over a new chat instead, inert and click-through, while its
first message is written (`NewChatLayers.jsx`). Its canvas is never `visible`,
so it reaches no host capability, dialog or clipboard. It is told where things
are and, roughly, that the owner is writing (`layerScene`); the words, the
caret and each edit are the separate capability `chat.draft.read`, sent only
while the accepted contract holds it. As for any capability, a local app's own
manifest is that acceptance. Nothing written after the first message is sent
reaches it. What it is told still shows when a line fills and
when the box is emptied. At most two run in a chat, on the page's own budget: a slow one
can slow writing, and a determined one could time the page's own work.

**Parts** (`contributes.parts`) are outside this boundary by design: their code
wraps or replaces a named piece of the shell, in its page and as the owner, and
no grant can hold it back. Only an app made on this Möbius has any
(`page_code_allowed`), only the owner's own session can fetch the script
(`GET /api/apps/{id}/page-code`), and safe mode (`/shell/?safe=1`) leaves every
contribution out.

Each frame document has a host-assigned generation, echoed by the frame in
`frame-mounted` and every `app-block-state`. Negotiation, reported state
and owner events are bound to it; a reload or version promotion resets idle
controls, and an idle session released offscreen keeps nothing. A document that
reports `retain` (an unacknowledged event, a confirmation, an operation in
progress or an unknown outcome) stays mounted and is not replaced by an app
update until it releases. If admission itself is withdrawn meanwhile (an
update drops the capability or its digest), the retained session stays
mounted with its checkpoint, takes no new owner event, and tells the reader to
open the app to check the result; it becomes a static block once it releases. AppCanvas refuses host requests from a buffered
successor, and from any transcript or session canvas that is not visible (the
hidden session canvas gets no host-request handler at all). An ordinary shell
app keeps its background requests, such as chat status or a projects list,
while another view is on screen. At most 3 idle session frames run per app
(nearest the viewport centre, measured as the page scrolls; a reader-opened
static view is never torn down for a slot). Confirm arms only after the end of
its exact list (a sentinel after the last item, drawn below Confirm) has been
observed on screen after the current showing's layout and Confirm itself has then been on
screen in a visible page for about 500 ms; every new showing starts over. The
wire protocol and the confirmation contract are in
`building-apps.md` "Passive block sessions".

### Live audio and video calls

`media.call` gives an app live audio, video and screen sharing between the
peers it connects. The shell owns the devices, every `RTCPeerConnection`,
audio playback and the painted video, so the app's frame never holds a
`MediaStream`, track, connection or element; the app relays signalling between
participants over its own channels and steers volume and where video appears.
That keeps devices and playback under the shell's control, but it is not
confidentiality from the app: the app chooses the peers and can be one itself
(its service can answer the call), so treat everything the owner sends as
shared with the app and whoever it connects, and the owner's network address
as known to them too. The review copy says so. `max_peers` (default 8,
reviewed range 1–16) bounds the full mesh: each participant sends its media
once per connected peer. `max_call_minutes` (default 60, reviewed range
1–240) ends a call nobody finished. Raising either asks the owner again.

The STUN and TURN servers a call may use are reviewed too, as `origins`, the
way `network.direct` names its sites: the owner's device contacts them and
they see its network address, so the review lists them and adding one asks
again. Each is an exact `stun:`, `stuns:`, `turn:` or `turns:` server on a
host name, with an optional port and, for TURN, `?transport=udp` or `tcp`; at
most 4. Unlike `network.direct` sites, server names are checked only for their
shape: local and special-use names are not refused here. With none, a call
finds only direct routes. At runtime `iceServers` may name only these (compared
in lower case); TURN usernames and credentials stay runtime values of at most
256 characters.

```json
{ "capabilities": { "media.call": {
  "version": 1, "reason": "Talk with players near you.",
  "limits": { "max_peers": 12 },
  "origins": ["stun:stun.l.google.com:19302"]
} } }
```

```js
joinButton.onclick = async () => {
  // Returns at once; `ready` resolves after the owner presses Start on the
  // shell's own prompt and the devices arrive.
  const call = caps.open('media.call', { audio: true, video: true, iceServers: [{ urls: 'stun:stun.l.google.com:19302' }] })
  // Connect before relaying: a peer's signals are dropped until it is
  // connected. Controls sent before `ready` wait for it, in order.
  call.control('connect', { peer: 'p7', polite: myId > 'p7' })
  call.on('signal', ({ peer, data }) => send(peer, data)) // deliver unchanged
  onMessage((peer, data) => call.control('signal', { peer, data }))
  await call.ready // { audio, video, playback, audioError?, videoError? }
  call.control('tiles', { tiles: [{ peer: 'p7', x: 40, y: 60, width: 96, height: 72 }] })
}
```

**Consent.** The reviewed grant only lets the app ask; the owner decides in
the shell's own prompt, which sits over the top centre of the app frame in
the shell's page, where the app can neither press, hide nor paint over it.
`open` shows "<app> wants to start a call with your mic, camera" with
**Start** and **Not now**. Turning on a device the owner has not allowed in
this call (a `local` control for the microphone or camera, or `screen
{share: true}`) shows "<app> wants to turn on your …" with **Allow** and **Not
now**. Each device is asked about once per call: after that the app mutes and
unmutes it freely, a muted device stays open, sharing the screen again goes
straight to the browser's picker, and a device that was unplugged or revoked
is requested again from the browser alone. Requests made while a question is
open join it as a new question, and turning a device off withdraws it. Start
and Allow use the shell's answer guard: they wake only after the question has
been seen, still and untouched for a moment, and a question that changes, or
was hidden while the shell's drawer or one of its dialogs covered the app,
waits again. Nothing reaches a device until the owner allows it. Not now, no
answer within a minute, or the app being hidden refuses it: `open` fails with
`denied` (or `aborted` when hidden), and a refused device raises a `denied`
error event while the call carries on. After the owner's Not now the app
cannot ask again for 10 seconds, doubling with each further one up to five minutes
and forgiven by the next Start or Allow; meanwhile `open` fails, and a device
request raises an error event, with `retry_later`. Ending a call (`finish`, or
cancelling it) while its Start question is still open counts as a Not now, so
an app cannot keep re-raising the prompt. Turning anything off never
asks. While the call is live the same strip names what is held (mic on or
muted, camera on or paused, screen shared, or listening) with an **End**
button, and counts down the last minute before `max_call_minutes`; leave it
clear. A call ends when the app is hidden or its frame is torn down, when the
owner presses End, or at `max_call_minutes`.

`audio` defaults to true and `video` to false; both false joins to listen,
with no device prompt. A missing or refused camera continues audio-only
(`videoError`), a missing microphone camera-only (`audioError`); with nothing
usable `ready` rejects with `denied` or `unavailable`. Up to 4 `iceServers`,
each of the reviewed `origins` (TURN needs a username and credential); any
other server fails `open` with `undeclared`.

| Event | Value |
|---|---|
| `signal` | `{peer, data}`: opaque JSON for that peer's session |
| `peer` | `{peer, state, audio, video, screen}`: `connecting`, `connected`, `disconnected`, `failed` or `closed`, and what is arriving (`screen`: the video is a shared screen) |
| `levels` | `{self, peers}`: 0–1 speaking levels about five times a second |
| `local` | `{audio, video, screen}`: what this side sends |
| `playback` | `{state}`: `running`, or `suspended` until `control('audio-resume')` from a gesture |
| `error` | `{peer, code, message}`: non-fatal, such as `limit_exceeded`, `invalid_request` (including both sides passing the same `polite`), a refused or missing device or screen (`denied`, `unavailable`), or a request inside the Not now back-off (`retry_later`) |

| Control | Value |
|---|---|
| `connect` | `{peer, polite}`. The two sides pass opposite `polite` values: the impolite side makes the offer, the polite side waits for it and answers (it sends a `waiting` signal: an impolite side that has no answer yet sends its offer again, in case the first arrived before this side connected, and two polite sides are reported to both instead of waiting forever). Connect a peer before relaying its signals |
| `signal` | `{peer, data}` from a connected peer. A signal from a peer the app has not connected is dropped, offers included, so nobody receives media the app did not choose; a dropped offer raises `invalid_request`. Up to 32 candidates that arrive before their connection's description wait for it |
| `disconnect` | `{peer}` |
| `volume` | `{gains: {[peer]: 0..1}}`, kept for a peer whose audio has not arrived yet |
| `tiles` | `{tiles: [{peer, x, y, width, height, radius?, mirror?, opacity?}]}`: replaces all tiles; `peer` may be `self`; at most `2 × (max_peers + 1)` tiles |
| `local` | `{audio?, video?}`: mute or unmute; a device not yet allowed in this call asks the owner first. A device the call joined without, or one that was unplugged or revoked, is then requested from the browser. A control that changes nothing raises no event |
| `screen` | `{share}`: `true` asks the owner the first time in a call, then opens the browser's picker (the Möbius tab itself is not offered); the screen replaces the camera until `false` or the browser's stop button |
| `audio-resume`, `finish` | resume audio output; end the call |

The call settles with `{durationMs, reason}`, where `reason` is `finish` (the
app), `owner` (the shell's End) or `time_limit`.

Tiles are in the app frame's CSS pixels (`getBoundingClientRect()`). The shell
paints them as non-interactive video over the frame, clipped to it; later tiles
stack higher, `self` is mirrored, and a shared screen is letterboxed. A tile
with no video arriving paints nothing, so the app's own placeholder underneath
shows. Each connection carries exactly one audio and one video section from
the start, so muting, a device turned on later and screen sharing never
renegotiate; a description with any other sections is refused. A
shell-to-shell data channel carries only each side's `{audio, video, screen}`
state. Signalling includes network candidates (local and public addresses), as
for any WebRTC app, so every connected peer and the app's relay learn the
owner's network address; the review copy says so, and the `reason` should say
who the app connects the owner with. On Safari a call holds the page's
`play-and-record` audio session only while it has or is asking for a
microphone, so a listener keeps ordinary playback.

## Adding a capability

1. Add one definition (name, version, kind, copy, lifecycle, limits) to the
   canonical backend registry.
2. Implement one shell provider using the generic channel.
3. Add a standalone provider only while the standalone route remains a trusted
   top-level host. The intended end state is an installable outer shell hosting
   the same opaque frame, eliminating split semantics.
4. Add contract validation/digest tests, hostile-source broker tests, lifecycle
   cleanup tests, provider tests, and one real app journey.
5. Declare the capability in the app manifest and use
   `window.mobius.capabilities`; never probe a blocked browser API first.
6. Surface the reviewed row in install/update UI.

## Removed patterns

- No feature-specific `moebius:microphone-*` or future camera/file message
  families.
- No `window.mobius.microphone`, `window.mobius.camera`, etc. top-level sprawl.
- No browser-API probe followed by a private fallback bridge.
- No capability inferred from an app name, current screen, or payload app id.
- No raw shell JWT, cookies, DOM handles, `MediaStream`, or general shell-origin
  access passed into an ordinary app.
