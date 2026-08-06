# hermes-linq-plugin

A **Linq iMessage** gateway adapter for [Hermes Agent](https://github.com/NousResearch/hermes-agent).
Send and receive real iMessage "blue bubbles" through the hosted
[Linq](https://linqapp.com) partner API — **no Mac and no BlueBubbles server
required**.

This is the Hermes counterpart to the
[OpenClaw Linq channel plugin](https://github.com/linq-team/openclaw-linq-plugin):
same Linq Blue v3 API, ported to Hermes' Python gateway/platform plugin system.
It sits alongside Hermes' bundled **BlueBubbles** and **Photon** iMessage
channels as a third independent way to reach iMessage.

## How it compares to the other iMessage channels

| | BlueBubbles | Photon | **Linq (this plugin)** |
|---|---|---|---|
| Requires a Mac | ✅ yes | ❌ no | ❌ no |
| Outbound transport | BlueBubbles REST | Node `spectrum-ts` **sidecar** | **direct Linq REST** |
| Inbound transport | webhook | signed webhook | **signed webhook** |
| Extra runtime deps | BlueBubbles server | Node 18+ | none beyond Hermes |

Because Linq exposes a public send endpoint, this adapter needs **no Node
sidecar** — every outbound message, typing indicator, and read receipt is a
direct `httpx` call.

## Installation

### Option A — drop-in plugin directory

Copy this directory to `~/.hermes/plugins/linq/` (or a project-local
`.hermes/plugins/linq/`), then enable it:

```bash
hermes plugins enable linq-platform
```

The webhook listener needs `aiohttp`, which is an *optional* Hermes
dependency (it ships with the `hermes-agent[messaging]` extra, not the
core install). If `hermes linq status` reports a missing dependency:

```bash
pip install aiohttp
```

### Option B — pip install

```bash
pip install hermes-linq-plugin
hermes plugins enable linq-platform
```

Hermes discovers it through the `hermes_agent.plugins` entry point.

## Setup

Run the one-time setup (stores your token + from-phone in `~/.hermes/auth.json`):

```bash
hermes linq setup
```

You'll be asked for:

1. **Linq API token** — from your [linqapp.com](https://linqapp.com) dashboard
   (or set `LINQ_API_TOKEN` in your environment instead).
2. **From-phone** (optional) — the Linq number this agent sends from, in E.164
   (`+15551234567`). Only needed to pin a multi-number account to one line.

Linq also surfaces in the unified wizard:

```bash
hermes gateway setup        # pick "Linq iMessage"
```

### Register the inbound webhook

Linq delivers inbound iMessages as webhooks. Point your Linq dashboard at the
gateway's public URL:

```bash
hermes linq webhook show --public-url https://your-public-host
# → register  https://your-public-host/linq/webhook?version=2026-02-03
```

The version query pins the subscription to LINQ's current `message.received`
schema instead of relying on the account's creation-date default. The listener
continues to accept legacy payloads for existing webhook subscriptions.

Then export the signing secret the dashboard gives you so deliveries are
verified:

```bash
export LINQ_WEBHOOK_SECRET=<secret-from-linq-dashboard>
```

### Start the gateway

```bash
hermes gateway start --platform linq
```

Verify any time with:

```bash
hermes linq status     # credential state + live connectivity probe
```

## Configuration

Everything is configurable by environment variable, by `~/.hermes/config.yaml`,
or in `~/.hermes/auth.json`. Precedence is **env → config.yaml → auth.json**.

### `config.yaml`

```yaml
platforms:
  linq:
    enabled: true
    extra:
      from_phone: "+15551234567"
      webhook_port: 8790
      webhook_path: /linq/webhook
      send_read_receipts: true
      require_mention: false
      mention_patterns:
        - '(?<![\w@])@?hermes\b[,:\-]?'
```

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `LINQ_API_TOKEN` | — | **Required.** Linq partner API bearer token |
| `LINQ_FROM_PHONE` | — | Pin a multi-number account to one Linq line (E.164) |
| `LINQ_WEBHOOK_SECRET` | — | Signing secret for Standard Webhooks and legacy HMAC verification |
| `LINQ_WEBHOOK_PORT` | `8790` | Local webhook listener port |
| `LINQ_WEBHOOK_PATH` | `/linq/webhook` | Local webhook listener path |
| `LINQ_WEBHOOK_BIND` | `0.0.0.0` | Webhook listener bind address |
| `LINQ_API_BASE` | `https://api.linqapp.com/api/partner/v3` | Linq API base URL |
| `LINQ_SEND_READ_RECEIPTS` | `true` | Send read receipts + typing on inbound |
| `LINQ_ALLOWED_USERS` | — | Comma-separated allowlist of E.164 senders |
| `LINQ_ALLOW_ALL_USERS` | `false` | Allow any sender (dev only) |
| `LINQ_REQUIRE_MENTION` | `false` | Gate group chats on a wake word |
| `LINQ_MENTION_PATTERNS` | Hermes wake words | Group mention regexes |
| `LINQ_HOME_CHANNEL` | — | Default chat id for cron / notification delivery |
| `LINQ_IMESSAGE_APP_NAME` | — | Real Messages extension display name; enables app-card sends |
| `LINQ_IMESSAGE_APP_TEAM_ID` | — | 10-character Apple team id for the extension |
| `LINQ_IMESSAGE_APP_BUNDLE_ID` | — | Messages extension bundle id |
| `LINQ_IMESSAGE_APP_STORE_ID` | — | Optional numeric App Store id |
| `LINQ_EXPERIENCE_DB` | `~/.hermes/linq-experiences.sqlite3` | Durable Party experience SQLite path; back up the database, adjacent `.key`, and any active `-wal`/`-shm` sidecars as one set |
| `LINQ_CALL_HANDOFF_URL` | — | Public HTTPS realtime-call handoff; call cards stay unavailable without it and reveal the URL only after one audited handoff |

For compact tool-call updates in one edited bubble, enable Hermes' native
progress renderer for LINQ:

```yaml
display:
  platforms:
    linq:
      tool_progress: new
      tool_progress_grouping: accumulate
```

LINQ permits five edits to a message during the first 15 minutes. The plugin
tracks that limit locally so an unusually long turn degrades predictably.

## Authorization

The gateway denies unknown senders by default. Authorize them one of two ways
(same model as every Hermes platform):

1. **DM pairing** — a new sender gets a code; approve it:
   ```bash
   hermes pairing approve linq <CODE>
   ```
2. **Pre-authorize** — `export LINQ_ALLOWED_USERS=+15551234567,+15557654321`

Set `LINQ_ALLOW_ALL_USERS=true` only for local development.

## Features

- Real iMessage blue bubbles via the Linq API — no Mac
- Inbound via Standard Webhooks signatures, with legacy HMAC compatibility
- Replay protection with a five-minute timestamp drift window
- At-least-once delivery dedup on `message.id`
- Historical reconciled messages acknowledged without triggering agent replies
- Outbound text, rich links, uploaded media, documents, typing, and read receipts
- Native message edits wired into Hermes tool-progress and status updates
- iMessage screen/bubble effects plus animated and styled text
- Built-in and custom Unicode emoji reactions; inbound reaction events become agent turns
- Native iMessage polls for trivia, branching choices, and turn-based play
- Poll tally, option-add, and agent-vote tools
- Native voice-memo delivery for generated local audio and public audio URLs
- Consent-gated location requests and GeoJSON location reads
- Capability checks before iMessage-only interactions
- Conditional iMessage app-card send and in-place redraw support
- Inbound image attachments downloaded locally for the vision tools
- Inbound rich-link and iMessage app-card parts described to the agent
- Group-chat mention gating (parity with the Photon / BlueBubbles channels)
- E.164 phone numbers treated as PII and redacted before reaching the LLM
- Cron / `send_message` delivery, including out-of-process (`standalone_sender`)
- Unified `hermes gateway setup` onboarding + a dedicated `hermes linq` CLI

## Architecture

```
Inbound:   iMessage → Linq → signed webhook → aiohttp listener → MessageEvent → agent
Outbound:  agent → LinqClient (httpx) → Linq REST API → iMessage
```

- `adapter.py` — `LinqAdapter(BasePlatformAdapter)`, the webhook server, and the
  `register(ctx)` plugin entry point.
- `linq_api.py` — async Linq REST client for messages, edits, rich content,
  polls, reactions, app cards, location, voice memos, typing/read state, and probes.
- `tools.py` — session-scoped Hermes tools that target the current LINQ chat
  without exposing chat ids, phone numbers, or credentials to the model.
- `signing.py` — dependency-free webhook-signature verification, mention gating,
  and payload parsing (unit-tested in isolation).
- `auth.py` — credential storage in `~/.hermes/auth.json`.
- `cli.py` — `hermes linq {setup,status,probe,webhook show}`.

## Development

The security-critical and parsing logic lives in `signing.py` and `auth.py`,
which import nothing from Hermes, so the test suite runs anywhere:

```bash
python -m unittest discover -s tests -v
```

`adapter.py`, `cli.py`, and `linq_api.py` import the host `gateway.*` package
and Hermes' `BasePlatformAdapter`, so they exercise fully only inside a Hermes
runtime.

## Native games and rich experiences

The agent can play immediately through native iMessage polls. Ask it for
trivia, a choose-your-path story, a tactical turn, or a vote. It sends the
question as a text bubble followed by Apple's poll bubble, can read the tally,
and can cast its own line's vote. A tapback on an agent message also starts a
new agent turn, enabling reaction-driven interactions.

`imessage_app` cards are a separate tier. They can redraw a game board in
place, but the interactive surface is rendered by a real Messages app
extension installed on the recipient's device. Configure the four
`LINQ_IMESSAGE_APP_*` identity values only for an extension you ship. The send
tool stays hidden without a valid identity; the plugin never fabricates one.

The currently registered model tools are:

- `linq_list_capabilities` for a runtime-truthful inventory before the agent describes or denies installed features
- `linq_send_rich_message`, `linq_react`, and `linq_send_voice_memo`
- `linq_create_poll`, `linq_get_poll`, `linq_add_poll_options`, and `linq_vote_poll`
- `linq_check_imessage`, `linq_request_location`, and `linq_get_location`
- `linq_send_app_card` (identity-gated) and `linq_update_app_card`
- `linq_start_tic_tac_toe` and `linq_play_tic_tac_toe` (both identity-gated)
- `linq_start_experience`, `linq_read_experience`, and `linq_advance_experience`
- `linq_send_experience_card` and `linq_update_experience_card` (identity-gated)

## Hermes Party experiences

Hermes Party cards are durable SQLite-backed, opaque-ID experiences scoped to
the active LINQ chat. They support connect-four, trivia, dungeon/party GM,
mission approvals, collaborative creation, pet/profile progression, location-quest
progress, task dashboards, collectibles/stickers, commerce-cart approvals, and
call handoff. The store retains only an HMAC ownership hash rather than a chat
id, bounds JSON and commands, persists revisions across restart, and makes a
repeated command idempotent. Cross-chat tool reads/updates are denied.
The ownership HMAC key is generated once beside the database with owner-only
permissions, so rotating a LINQ API token does not orphan existing cards. The
store fails closed when a nonempty database exists without that key; restore
or back up the files together instead of regenerating any one of them. SQLite
uses WAL mode with a bounded busy timeout; stop the gateway before backup and
include any `-wal` or `-shm` sidecars that are still present.

Public fallback routes are `GET /linq/apps/experience/{opaque-id}`, `GET
/linq/apps/experience/{opaque-id}/state`, and `POST
/linq/apps/experience/{opaque-id}/action`. Card URLs add only `v=1` and an
integer revision. State responses use the same versioned envelope as the
Messages extension, and actions require the current revision plus an
idempotent command id. The routes have `no-store` and a strict CSP; state rejects
credentials, phone/email handles, raw location coordinates, and payment
instrument details. Public actions use the opaque card capability plus revision
and command-id concurrency safeguards.

Commerce cards record approval only: this plugin has no charge or refund tool.
Location quests store phase/progress only, never coordinates. Call handoff is
unavailable unless `LINQ_CALL_HANDOFF_URL` (or `call_handoff_url`) is a public
HTTPS URL. Collectible images must be served from the exact trusted Hermes
Party host, `linq.symbaiex.com`; arbitrary third-party image hosts are rejected.
Sending experience cards still requires a verified Messages app
identity, exactly like other interactive cards.

On a dedicated LINQ agent, keep Hermes progressive tool disclosure disabled
(`tools.tool_search.enabled: off`) so the small LINQ toolset stays directly
visible on every turn. The platform hint and `linq_list_capabilities` still
support tool-search deployments, but eager visibility prevents a model from
answering an upgrade/capability question from stale conversation memory before
it discovers the installed plugin tools.

Tic-tac-toe uses the public, versioned state URL
`https://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=---------&turn=x`.
The human plays X; Hermes plays deterministic optimal O moves. The page is a
non-sensitive static fallback and intentionally has no authentication, no
storage, and `no-store` security headers. Only the exact version-1 URL shape
(`v`, nine-cell `board`, and `turn`) is accepted.

## Capability boundaries

- Message edits are text-only, capped at five, and expire after 15 minutes.
- App-card updates visually replace the card but return a new message id; use
  that new id for the next update and serialize redraws.
- Interactive app cards require the named Messages extension to be installed.
  A static layout/preview can render without it.
- Native polls are iMessage-only and require an existing chat. Apple polls
  have no title, so the plugin sends the question immediately before them.
- LINQ's current canonical webhook-event list does not include poll-vote or
  poll-update events. The agent reads the authoritative tally when asked or on
  the next conversational turn; a vote alone cannot wake the agent yet.
- Custom Unicode emoji reactions are supported. Outbound sticker reactions
  and Genmoji assets are not exposed by the documented API.
- Location requests work only in 1:1 iMessage chats and always display Apple's
  consent prompt. Location reads expose only data the participant shared.

## Compatibility notes

- **Webhook payloads.** New registrations pin the current `2026-02-03` payload
  with the URL query shown above. The normalizer also accepts the legacy nested
  message shape so existing subscriptions continue working.
- **Group detection.** Current payloads use the documented `chat.is_group`
  field. Legacy payloads fall back to `is_group`, `group_id`, `group_name`, or
  participant-count hints.
- **Reconciled messages.** LINQ may deliver historical messages with
  `reconciled_at` after service recovery. The plugin acknowledges those events
  but intentionally does not dispatch them to Hermes, preventing stale
  automatic replies.
- **Outbound media.** Public URLs are sent directly. Local generated files are
  uploaded through LINQ's presigned attachment flow before delivery.
- **Webhook signatures.** Current deliveries use Standard Webhooks
  (`webhook-id`, `webhook-timestamp`, and `webhook-signature`). LINQ also sends
  deprecated `X-Webhook-*` headers, which remain supported for existing
  subscriptions.

## License

MIT — see [LICENSE](./LICENSE).
