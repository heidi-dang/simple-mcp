# GitHub PR #1 Agent Bus

Loopback-only components. Do not expose the receiver or worker publicly without a separately reviewed tunnel/auth design.

Environment:
- `GITHUB_WEBHOOK_SECRET` — webhook HMAC secret
- `GITHUB_BOT_LOGIN` — self-echo author login
- `GITHUB_TOKEN` — token used only by `bus.github_client.post_pr_comment`
- `BUS_EVENTS_DB` — optional, defaults to `data/bus_events.sqlite`
- `MUSE_WORKER_URL` — optional, defaults to `http://127.0.0.1:8768/hooks/muse`
- `MUSE_WORKER_COMMAND` — optional local command for the worker; unset means accept-only and keep `wait_for_mention` fallback on port 8765

Start receiver:
```bash
cd /home/asus/Workspace/simple-mcp-pr-bus
python3 -m pip install fastapi uvicorn httpx2
GITHUB_WEBHOOK_SECRET=... GITHUB_BOT_LOGIN=... python3 -m bus.webhook_receiver
```

Start worker:
```bash
cd /home/asus/Workspace/simple-mcp-pr-bus
python3 -m workers.muse_worker
```

Test:
```bash
python3 scripts/test_pr_bus.py
```
