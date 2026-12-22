# Pulse in Slack

People can ask Pulse about their cluster from Slack. Pulse answers with **their own OpenShift permissions**, exactly as it does in the UI. The monitor can also post what needs attention to a Slack channel.

Status: phase 1 (notifications) and phase 2 (sign-in and read-only chat) are built in the agent. The operator wiring is next. Phase 3 (changes from Slack) is designed below but not built.

## Why sign-in is the hard part

In the UI, oauth-proxy hands the agent each person's OpenShift token, and every chat tool reads the cluster with it (`user_token_context`). A Slack message carries a Slack user ID and no OpenShift token. The options were:

| Option | Verdict |
|---|---|
| A shared service account answers everyone | Rejected. Everyone in Slack would see what the service account sees. That breaks per-user RBAC, which the rest of Pulse is built on. |
| Impersonation by email | Rejected. It needs an `impersonate` grant for the agent, which widens RBAC, and it is only safe when Slack and OpenShift sign in through the same identity provider. |
| **Each person signs in once from Slack** | **Chosen.** Pulse stores that person's token and acts as them. Permissions match the UI. |

## Sign-in

1. Someone DMs the Pulse app, or types `sign in`. Pulse replies with a private link: `https://<slack-auth-host>/slack/oauth/start?s=<state>`.
2. `start` redirects to the cluster's login (authorization code flow with PKCE, S256).
3. The login comes back to `/slack/oauth/callback`. Pulse exchanges the code and asks the cluster who the token belongs to (`SelfSubjectReview`). It stores the token encrypted against that Slack user and DMs them "Signed in as <username>".

There are two back ends, one per cluster authentication mode:

| Cluster | How Pulse signs the person in | Token lifetime |
|---|---|---|
| Built-in OpenShift OAuth server (most clusters) | Its own `OAuthClient`, created by the operator, against the OAuth server's authorize and token endpoints (discovered from `/.well-known/oauth-authorization-server`). The login page may itself be backed by Okta, Entra or LDAP; that doesn't matter here. | The OAuth server issues no refresh tokens. Tokens live for the cluster default (24h) unless the `OAuthClient` sets `accessTokenMaxAgeSeconds`. When a token expires, Pulse asks the person to sign in again. |
| External OIDC ("direct authentication", OCP 4.20 GA, 4.19 tech preview) | Directly against the identity provider (`openid offline_access`). Pulse sends the ID token to the API server. | The identity provider issues refresh tokens, so Pulse refreshes silently. |

External OIDC needs one cluster-admin step: the Slack client ID has to be an accepted audience on the cluster's `Authentication` resource. The back end is chosen by configuration (`PULSE_AGENT_SLACK_AUTH_MODE`: `oauth` or `oidc`). The operator will set it from `authentications.config.openshift.io/cluster` `spec.type`. The agent's own service account is not granted access to read it.

### Rules the sign-in keeps

- **The link belongs to one Slack user.** The `state` is 32 random bytes, stored only as a SHA-256 hash, bound to the Slack team and user, valid for 10 minutes, and used once. It is consumed at `callback`, never at `start`, because Slack fetches links to unfurl them.
- **Tokens are never shown or logged.** They are encrypted with AES-256-GCM using a key from a Secret (`PULSE_AGENT_SLACK_TOKEN_KEY`, 32 bytes, base64). The PKCE verifier is encrypted the same way.
- **The sign-in pages are on their own port** (`PULSE_AGENT_SLACK_AUTH_PORT`, default 8081) and serve only `start`, `callback` and `healthz`. Exposing them never exposes the agent's API.
- `sign out` deletes the stored token. `whoami` says which OpenShift user Pulse acts as, and until when.

## Chat (read-only)

- **Transport.** Socket Mode, so no public endpoint is needed for Slack's events. Pulse opens a websocket to Slack with the app-level token and acknowledges every envelope.
- **Where answers go.** Direct messages by default. A channel is answered only when its ID is in `PULSE_AGENT_SLACK_ALLOWED_CHANNELS` and the app was mentioned. An answer in a channel is visible to everyone there, but it was produced with the asker's permissions, so allowing a channel is an admin decision.
- **Sessions.** One Slack thread is one conversation, kept in memory and capped. A restart starts threads afresh.
- **Each turn.** The skill is chosen as in the UI (`classify_query`). Only read tools are offered. The agent runs with the person's token (`run_agent_streaming(user_token=...)`), and the reply goes in the thread. Components (tables, charts, dashboards) can't render in Slack, so the reply links to Pulse instead (`PULSE_AGENT_SLACK_PULSE_URL`).
- **Changes.** No write tools are offered, so Pulse says to make changes in Pulse and links there.
- **Expired tokens.** For `oidc`, Pulse refreshes first. Otherwise it asks the person to sign in again and drops nothing they typed.
- **Limits.** One turn at a time per person, and a few messages a minute per person.
- **Audit.** Each conversation is saved to chat history under the OpenShift username, with mode `slack`.

## Notifications

`PULSE_AGENT_SLACK_WEBHOOK_URL` is a Slack incoming webhook. It receives the same events as the generic webhook (an episode opening, a fix proposed, a critical finding no episode explains), formatted for Slack with Open in Pulse links. Both webhooks can be on at once.

## Configuration

| Setting | Purpose |
|---|---|
| `PULSE_AGENT_SLACK_ENABLED` | Turns chat on. Off by default. |
| `PULSE_AGENT_SLACK_BOT_TOKEN` | `xoxb-…`, for posting messages |
| `PULSE_AGENT_SLACK_APP_TOKEN` | `xapp-…`, for Socket Mode |
| `PULSE_AGENT_SLACK_ALLOWED_CHANNELS` | Comma-separated channel IDs that may be answered. Empty means DMs only. |
| `PULSE_AGENT_SLACK_WEBHOOK_URL` | Incoming webhook for notifications |
| `PULSE_AGENT_SLACK_PULSE_URL` | Pulse UI URL, for links |
| `PULSE_AGENT_SLACK_AUTH_URL` | Public URL of the sign-in pages (the Route) |
| `PULSE_AGENT_SLACK_AUTH_PORT` | Port the sign-in pages listen on |
| `PULSE_AGENT_SLACK_AUTH_MODE` | `oauth` (built-in OAuth server) or `oidc` (external OIDC) |
| `PULSE_AGENT_SLACK_CLIENT_ID` / `_CLIENT_SECRET` | The OAuthClient (`oauth`) or the identity-provider client (`oidc`) |
| `PULSE_AGENT_SLACK_OIDC_ISSUER` | Issuer URL (`oidc` only) |
| `PULSE_AGENT_SLACK_TOKEN_KEY` | AES-256 key for stored tokens |

Every secret value comes from a Secret that the person installing Pulse creates. The operator only references it.

## Operator (next)

`spec.slack` on `OpenShiftPulse`:
- `enabled`, Secret references, `allowedChannels`, and `tokenLifetime` (sets the OAuthClient's `accessTokenMaxAgeSeconds`).
- A second `OAuthClient`, whose redirect URI is the sign-in Route.
- A Service and Route for the sign-in port only.
- The auth mode, read from the cluster's `Authentication` resource.

## Phase 3: changes from Slack (designed, not built)

- **Write tools return a confirmation, as in the UI.** Pulse posts the preview with Approve and Cancel buttons, carrying the backend nonce.
- **Only the person who asked can approve.** A click from anyone else is refused.
- **Observe mode allows no changes.** The approval is also tied to the cluster the request was made against.
- **Buttons need interactivity.** Socket Mode carries them too, so still no public endpoint.

## Known gap outside Slack

Pulse's own UI signs people in through oauth-proxy and an `OAuthClient`. Both need the built-in OAuth server, which external OIDC removes. On such a cluster the UI login probably doesn't work today. This hasn't been verified on a cluster yet, and it needs its own fix (an OIDC-capable proxy).
