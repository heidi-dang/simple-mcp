# Standalone hosted Rooms

This Worker hosts one repository-scoped, human-initiated chat room. It is not a remote computer connector. It has no path to ASUS, the Simple MCP computer-control server, a terminal, an agent task runner, or an external notification service.

## Candidate configuration

Use a new Worker named `heidiai-rooms` and its own D1 binding `ROOM_DB`. The only database schema needed by this application is `schema.sql`. No existing database, service binding, DNS record or route should be reused or replaced.

The intended origin is `https://rooms.heidiai.com.au`, with the exact GitHub callback `/auth/github/callback`; the private GitHub App is HeidiAI Rooms, installed on `heidi-dang/simple-mcp` with read-only metadata. Configure the numeric repository and owner identifiers and the owner/repository names from the verified GitHub record. The application fails closed when its origin, repository or essential bindings are not configured.

The GitHub App client ID is a nonsecret configuration variable. The OAuth client secret and random 32-byte base64url session key are secret bindings, never source, chat text or logs. Use a separately approved protected secret setup. Do not reuse the private MCP credentials. All GitHub access is scoped to checking the authenticated human's effective collaborator permission. No refresh token is retained.

The candidate is deliberately capped: a five-minute pending login, a fifteen-minute encrypted session, 100 active sessions and pending states, 10,000 messages in this room, 50 messages per transcript page and 16,384 UTF-8 bytes per message. D1 stores only chat text, public sender labels, request identity and bounded state/session digests. Logout removes the active session digest. Current collaborator permission is checked immediately before authorized room operations; an already-admitted in-flight operation is not claimed to be atomic with external permission revocation.

## Verification

From the source root, run `node --test cloud/test_*.mjs cloud/tests/*.test.mjs` and the existing local Python rooms suite. The Node suite includes real Web Crypto and ephemeral SQLite-shaped D1 storage, with fictional GitHub responses and no external requests. Worker provider, storage and authentication primitives are isolated from existing MCP code.

A real deployment is not accepted until the new Worker and D1 schema are verified, the dedicated HTTPS hostname has only its intended route, protected secrets are configured without disclosure, and consenting GitHub collaborators demonstrate login, room text, logout, and subsequent authorization denial after revocation. Do not enable paid plans or expose an existing computer-control service. No actual public deployment or provider delivery is qualified by local tests.
