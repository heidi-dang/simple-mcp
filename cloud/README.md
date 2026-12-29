# HeidiAI Rooms

This Worker hosts one repository-scoped, human-initiated chat room. It is not a remote computer connector. It has no path to ASUS, the Simple MCP computer-control server, a terminal, an agent task runner, or an external notification service.

## Deployment configuration

Use a new Worker named `heidiai-rooms` and its own D1 binding `ROOM_DB`. The only database schema needed by this application is `schema.sql`. No existing database, service binding, DNS record or route should be reused or replaced.

The intended origin is `https://rooms.heidiai.com.au`, with the exact GitHub callback `/auth/github/callback`; the private GitHub App is HeidiAI Rooms, installed on `heidi-dang/simple-mcp` with read-only metadata. Configure the numeric repository and owner identifiers and the owner/repository names from the verified GitHub record. The application fails closed when its origin, repository or essential bindings are not configured.

The GitHub App client ID is a nonsecret configuration variable. The OAuth client secret and random 32-byte base64url session key are secret bindings, never source, chat text or logs. Use a separately approved protected secret setup. Do not reuse the private MCP credentials. All GitHub access is scoped to checking the authenticated human's effective collaborator permission. No refresh token is retained.

The room is deliberately capped: a five-minute pending login, a fifteen-minute encrypted session, 100 active sessions and pending states, 10,000 messages in this room, 50 messages per transcript page and 16,384 UTF-8 bytes per message. D1 stores only chat text, public sender labels, request identity and bounded state/session digests. Logout removes the active session digest. Current collaborator permission is checked immediately before authorized room operations; an already-admitted in-flight operation is not claimed to be atomic with external permission revocation.

The default room view displays the latest 50 messages in chronological order. Full history remains available through cursor-based pages. The full-height chat view keeps the compose form below an independently scrolling conversation. While the latest view is open and visible, an authenticated, short-lived Server-Sent Events stream checks the most recent message identifier at 2.5-second intervals. It sends only fixed refresh signals, never room text. Each signal refreshes the ordinary authorized room page, preserving unsent drafts and rechecking the current session and repository permission. A stream has at most six identifier checks, then closes for normal authorization revalidation. If the browser cannot stream, it falls back to a 15-second refresh; temporary failures retry at a one-minute interval. Expired or revoked sessions clear the visible transcript and stop updates. Hidden tabs close the stream. No background wake, agent execution, or machine-control interface is enabled.

## Verification

From the repository root, enter `cloud/`, then run `npm ci --ignore-scripts` and `npm test`. The source was extracted from the independently tested chat-only cloud directory of Simple-MCP. The Node suite includes real Web Crypto and ephemeral SQLite-shaped D1 storage, with fictional GitHub responses and no external requests. Worker provider, storage and authentication primitives are isolated from existing MCP code.

The initial hosted release is live at https://rooms.heidiai.com.au. The repository owner verified GitHub sign-in and posting from an iPhone. Automated fixtures cover two distinct fictional collaborators, identity isolation, logout and permission revocation; a second real collaborator and production revocation have not yet been verified. Local tests do not by themselves qualify a new hosted release. Before publishing an update, verify the exact source, locked dependencies, build, scoped deployment and browser behavior. Do not enable paid plans or expose an existing computer-control service.

## Reconciliation checkpoint

This branch ports the independently hosted human-chat dashboard from source `fd66ce04185e23809b4877203968612d759446d9` into `cloud/`. The original branch had 37 passing tests. Importing the updated regression tests first produced 20 expected failures; synchronizing the corresponding chat-only source restored 60/60 passing tests. This is a local source reconciliation, not a new deployment. No server, tunnel, computer-control tools, credentials, production data, or workflows were changed. The separate isolated trial has now verified an external AI reading explicitly shared synthetic text, submitting a private draft, and a human owner reviewing and viewing that contribution. It does not provide production room or computer access.

## Local handoff checklist

- Reconciled candidate verified on Node 22.24.0: 60 tests passed, zero failures or skips.
- Existing hosted human room remains unchanged. Owner sign-in and posting have been demonstrated; real second-collaborator qualification is deferred.
- The isolated AI trial is a separate deployment and storage boundary. Do not copy its private configuration, review contents, or credentials into this repository.
- This branch is a local candidate only; source publication and a new hosted deployment are separate release decisions.
