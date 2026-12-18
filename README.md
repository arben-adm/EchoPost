# EchoPost

Self-hosted chat UI with webhook integration. FastAPI + SQLite, single Docker container.

Send text, audio recordings, or files through a clean chat interface and receive processed responses back via webhooks.

## Features

- **Unlimited channels** — organize conversations by workflow or topic
- **Outgoing webhooks** — forward text, audio, and files to any webhook endpoint
- **Incoming webhooks** — external services can push messages back into any channel
- **Persistent chat history** — all messages stored in SQLite
- **Live updates** — incoming messages appear instantly in every open window (Server-Sent Events), with unread badges per channel
- **Installable app (PWA)** — add EchoPost to the home screen on Android, iOS and desktop
- **Push notifications** — get notified on your phone when a workflow posts to a channel, mutable per channel
- **Browser audio recording** — record and send voice messages directly (auto-converted to MP3)
- **File upload** — send documents and files for processing
- **Dark theme UI** — minimal, modern interface
- **Mobile responsive** — works on desktop and mobile devices
- **Single-file backend** — one Python file, one HTML template

## Quick Start

```bash
docker compose up --build
# → http://localhost:3010
```

1. Click **+** to create a channel
2. Set the **Outgoing Webhook** URL
3. Start chatting — messages are forwarded and responses appear in the chat

## Deployment

### Option A: Git Repo (Coolify / similar)

1. Push this repo to your Git host
2. In Coolify: **New Resource → Dockerfile**
3. Build context: repository root
4. Port: `3010`
5. Add a volume mount: `/data` → persistent storage

### Option B: Docker Image

```bash
docker build -t echopost .
docker tag echopost registry.example.com/echopost:latest
docker push registry.example.com/echopost:latest
```

Then deploy as a Docker image in your platform of choice.

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `DB_PATH` | `/data/echopost.db` | Path to the SQLite database file |
| `APP_PASSWORD` | _(empty)_ | Optional login password |
| `APP_SECRET` | _(auto-generated)_ | Secret for session signing |
| `WEBHOOK_SECRET` | _(empty)_ | Shared secret for webhook authentication (recommended: 128-char hex) |
| `SESSION_DAYS` | `30` | How long a login stays valid |
| `VAPID_SUBJECT` | `mailto:echopost@example.com` | Contact the push services see; set your own `mailto:` or `https://` URL |
| `VAPID_PRIVATE_KEY` | _(auto-generated)_ | Optional PEM key for push. If unset, a key is generated once and stored in the database |
| `MAX_UPLOAD_MB` | `50` | Size limit for uploads and recordings |
| `WEBHOOK_TIMEOUT` | `600` | Seconds to wait for the outgoing webhook to answer |

## Webhook Integration

### Outgoing (EchoPost → external)

Set the **Outgoing Webhook** URL in the channel settings.

**Text messages:**
```json
{ "type": "text", "text": "user message" }
```

**Audio recordings** (browser WebM/Opus is auto-converted to MP3 before sending):
```
multipart/form-data
  file: recording.mp3 (audio/mpeg)
  type: "audio"
```

**File uploads:**
```
multipart/form-data
  file: <binary file>
  type: "file"
  filename: "document.pdf"
```

**Expected response** (any of these fields work):
```json
{ "text": "response" }
{ "output": "response" }
{ "message": "response" }
{ "response": "response" }
```

Plain text responses are also accepted.

### Webhook Authentication

When `WEBHOOK_SECRET` is set, all outgoing webhook requests include the header `X-Webhook-Secret` with the secret value. Incoming webhook requests must also include the same header — requests with a missing or incorrect secret receive a `403` response.

Generate a secret: `python -c "import secrets; print(secrets.token_hex(64))"`

### Incoming (external → EchoPost)

Push messages into any channel by POSTing to:

```
POST https://your-domain.com/incoming/{channel_id}
Content-Type: application/json
X-Webhook-Secret: your-secret-here  # required if WEBHOOK_SECRET is set

{ "text": "Hello from external service" }
```

The channel ID is shown in the channel edit dialog.

## Live Updates, App & Push Notifications

Every open EchoPost window keeps a live connection (`GET /events`, Server-Sent Events). Messages from `/incoming/{channel_id}` and replies show up immediately; other channels get an unread badge.

**Install as app:** open EchoPost over HTTPS, then
- Android / Chrome / Edge: menu → *Install app*
- iPhone / iPad (iOS 16.4+): Share → *Add to Home Screen*. Push only works in the installed app.

**Enable push:** in the sidebar, click *Benachrichtigungen aktivieren* on each device, then *Test-Benachrichtigung senden*. Push messages are sent for incoming webhook messages and for late replies, but only when no EchoPost window is open and visible. Each channel can be muted in its settings.

Push needs HTTPS (or `localhost`). Behind an auth proxy such as Cloudflare Access, the manifest is requested with credentials, so it works without extra bypass rules.

## Home Server Deployment (Cloudflare Tunnel + n8n)

`deploy/homeserver/` contains a compose file that builds EchoPost directly from GitHub and joins an external Docker network shared with `cloudflared` and n8n:

```bash
sudo mkdir -p /opt/stacks/public/echopost /opt/appdata/echopost
sudo chown -R $USER: /opt/stacks/public/echopost /opt/appdata/echopost
cd /opt/stacks/public/echopost
curl -fsSLO https://raw.githubusercontent.com/arben-adm/EchoPost/main/deploy/homeserver/compose.yml
curl -fsSL https://raw.githubusercontent.com/arben-adm/EchoPost/main/deploy/homeserver/.env.example -o .env
chmod 600 .env   # fill in the secrets
docker compose up -d --build
```

- Tunnel public hostname → `http://echopost:3010`
- Channel *Outgoing Webhook* → `http://n8n:5678/webhook/<path>` (stays inside Docker, no tunnel round trip)
- n8n *HTTP Request* node → `POST http://echopost:3010/incoming/<channel_id>` with header `X-Webhook-Secret`
- Update: `docker compose build --pull && docker compose up -d`

### n8n voice workflow example

1. **Webhook** node: POST, *Respond: Using 'Respond to Webhook' Node*, *Header Auth* on `X-Webhook-Secret`
2. **If** `{{$json.body.type}}` is `audio` → transcribe the binary property `file` (e.g. OpenAI *Transcribe a Recording*)
3. **AI Agent** / LLM node with the text
4. **Respond to Webhook**: JSON `{ "text": "{{ $json.output }}" }`

## Development

```bash
pip install -r requirements.txt pytest
pytest
uvicorn main:app --reload --port 3010
```

## Tech Stack

- **Backend:** FastAPI, Uvicorn, SQLite, httpx, pydub, pywebpush
- **Frontend:** Vanilla JS, Jinja2 templates, Inter font, Service Worker
- **Container:** Python 3.12-slim, ffmpeg, single Dockerfile

## License

This project is released under the [MIT License](LICENSE).
