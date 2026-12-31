# Slack mention receiver

Simple loopback receiver that queues Slack `@muse` mentions in SQLite so
they can be picked up by polling. It does not reply by itself.

- Receiver: `slack_receiver.py`, listens on `127.0.0.1:8769`
- Webhook: `POST /webhooks/slack` (only this path is exposed by the tunnel)
- Health: `GET /healthz`
- Queue (loopback only): `GET /queue`, `POST /queue/ack` with `{"event_id": "..."}`

## Setup

1. Go to https://api.slack.com/apps and choose **Create New App**, then
   **From an app manifest**. Pick the workspace and paste
   `slack-app-manifest.yaml` from this repo.
2. Install the app to the workspace. Invite it to channels where it should
   hear mentions: `/invite @muse`.
3. On the app page under **Basic Information**, copy the **Signing Secret**
   into `~/.config/slack-receiver.env` on the laptop as
   `SLACK_SIGNING_SECRET=...` (file mode 600). Never commit it.
4. Optionally add `SLACK_BOT_USER_ID=U...` (the bot user ID) so plain
   message events mentioning the bot are queued too.
5. Restart the service: `systemctl --user restart slack-receiver.service`.
6. Back in the Slack app settings under **Event Subscriptions**, save or
   re-verify the request URL
   `https://workflow.tnaprovider.com.au/webhooks/slack`. It only verifies
   after the signing secret is set, because the receiver fails closed
   without it. Turn event subscriptions on if Slack asks.

Until the signing secret is set the webhook fails closed with HTTP 503.
Signatures are verified with the Slack `v0` HMAC scheme and requests older
than five minutes are rejected. Duplicate event IDs are dropped.

## Pending count

`GET https://workflow.tnaprovider.com.au/webhooks/slack/status` returns
only `{"pending": N}`. It exposes no message content or identifiers, so a
watcher can poll it and wake the worker only when the count is above zero.
The full queue remains loopback-only.
