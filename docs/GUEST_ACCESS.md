# Guest Access to the App — Client Contract

The server side is ready: LocuGard creates guest accounts and authorizes their devices, while Apogeus accepts a guest session only on three routes and keeps guest chat isolated from the owner. This document is the specification for the client application (`aethon-app`). For LocuGard endpoint details, see `docs/INTEGRATION.md` in the LocuGard repository, section 3.5.

## 1. Roles and Flow

| Step | Who | Action |
| --- | --- | --- |
| 1 | Owner | "Settings → Guests → Invite": LocuGard `POST /api/guest-invitations {"display_name"}` → invitation code (`enrollment_id`, `secret`, `target_account_id`, valid for 5 minutes). |
| 2 | Guest | "Sign in with invitation" on the login screen: enters the code; the app generates a key in the OS keystore and registers the device (`/auth/app/register/options` → `/auth/app/register/submit`, `requested_role: "guest"`). |
| 3 | Owner | Sees the pending registration (`GET /api/guest-accounts` → `registrations`) and approves it (`POST /api/guest-registrations/{request_id}/approve`). |
| 4 | Guest | Signs in (`/auth/app/login/options` → `/auth/app/login/verify`, `audience: "apogeus"`, `user_verified: true`), then calls `GET /api/v1/session`. Until the owner opens the chat, this returns `403 guest_access_denied` — display "waiting for owner access" and retry. |
| 5 | Owner | "Open chat": `/guest app-add acc_<id> <Name>` → confirmation card with an "Assign" button. |
| 6 | Guest | Regular chat: `POST /api/v1/guest/messages`. |
| 7 | Owner | "Revoke": LocuGard `POST /api/guest-accounts/{id}/revoke` (closes sessions) and `/guest remove acc_<id>` (closes history in Apogeus). |

A guest session is a regular LocuGard access token with `role = "guest"`. The role is determined strictly by the server: the client displays the guest UI only after `GET /api/v1/session` returns `role = "guest"`, and stores nothing belonging to the owner while in guest mode.

## 2. Apogeus Owner API — Guest Role

Uses the same origin as the owner, with `Authorization: Bearer <access_token>`. Error shape: `{"error": {"code", "message"}}`.

### `GET /api/v1/session`

`200 {"role": "guest", "account_id": "acc_…", "device_id": "dev_…", "instance_id": "…"}`.

| Status | Code | Meaning |
| --- | --- | --- |
| 401 | `unauthorized` | Token is invalid, revoked, or expired — refresh via `/auth/app/refresh` |
| 403 | `guest_access_denied` | Guest device is registered, but the owner has not opened the chat yet (or has already closed it) |
| 503 | `identity_service_unavailable` | LocuGard is unavailable |

### `GET /api/v1/guest/messages?after=<seq>`

Guest history: `200 {"turns": [{"seq", "client_key", "text", "reply"}]}` — up to the last 50 turns in ascending `seq` order; `reply` is always populated. For the next page, pass `after` equal to the last `seq`.

### `POST /api/v1/guest/messages`

Request: `Idempotency-Key` header (1–128 characters, fresh per message), body `{"text": "…"}` — 1–2000 characters, no attachments.

Response `200 {"seq", "client_key", "text", "reply"}` — returned once the model has answered (no streaming; set a request timeout of at least 90 seconds). Retrying with the same key returns the stored response without invoking the model again.

| Status | Code | Client Action |
| --- | --- | --- |
| 409 | `key_conflict` | Same key with different text — resend with a new key |
| 409 | `turn_interrupted` | Previous attempt with this key was interrupted — retry with a new key |
| 429 | `guest_daily_limit` | Guest daily quota exceeded; refusal text is sent once per day |
| 403 | `guest_access_denied` | Access was closed, including while processing the message |
| 422 | `invalid_value` | Empty text, longer than 2000 characters, or missing key |

Every other endpoint (`/api/v1/events`, `messages`, `settings`, `snapshot`, `guests`, …) returns `403 owner_required` for a guest: no WebSocket is opened for guests, and new data arrives only in responses to their messages. In-text commands: `/help`, `/memory`, `/forget <fragment>`, `/notes`, `/recs`, `/remark <text>`; `/tell` and `/ship` work only if granted by the owner.

## 3. Apogeus Owner API — Guest Management (Owner)

### `GET /api/v1/guests`

`200 {"guests": [{"account_id", "name", "flags": {"tell", "folders", "deploy"}, "limit", "used_today"}]}` — app guests only (Telegram guests are not listed here). For the management screen, join with LocuGard `GET /api/guest-accounts` on `account_id`: an account absent here has been invited, but its chat has not been opened yet.

### Assigning, Limits, Permissions, and Removal — via Chat Commands

Sent as regular owner messages: `POST /api/v1/messages {"text": "/guest …"}` with `Idempotency-Key`. The assistant responds with a normal message containing confirmation buttons; confirm via the existing `POST /api/v1/messages/<id>/button {"data": "perm:yes:<code>"}`.

| Command | Result |
| --- | --- |
| `/guest app-add acc_<id> <Name>` | "Assign" / "Cancel" card; after approval, the guest passes `GET /api/v1/session` |
| `/guest limit acc_<id> <N>` | Daily limit 1–500, "Change" card |
| `/guest set acc_<id> tell\|folders\|deploy on\|off` | Permission flag, "Grant" / "Revoke" card |
| `/guest remove acc_<id>` | Close chat, "Remove" card |

Names may be up to 40 characters without markup. All guest commands accept `account_id` — it is unambiguous, whereas two guests may share the same display name.

## 4. Client Verification Checklist

- Switching from owner to guest on the same device: a guest session never reads the owner's local history, settings, or files; owner history never leaks into guest history.
- Revoking access while chat is open: the guest's next request receives 401/403 and the UI returns to the login screen.
- Retrying after a timeout with the same `Idempotency-Key` does not duplicate the message.
- An owner without a fresh verification (older than 10 minutes) receives `403 fresh_verification_required` from LocuGard — re-authenticate with `user_verified: true`.
