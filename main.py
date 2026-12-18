import os
import io
import time
import base64
import json
import hmac
import uuid
import asyncio
import secrets
import sqlite3
from typing import Optional

import httpx
from pydub import AudioSegment
from py_vapid import Vapid
from pywebpush import webpush, WebPushException
from cryptography.hazmat.primitives import serialization

from fastapi import FastAPI, Request, Form, UploadFile, File, HTTPException
from fastapi.responses import (
    HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse, Response, FileResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import RedirectResponse as StarletteRedirect

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ─── Config ──────────────────────────────────────────────────────────────────
DB_PATH = os.environ.get("DB_PATH", "echopost.db")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")  # optional simple gate
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
APP_SECRET = os.environ.get("APP_SECRET", "")
if not APP_SECRET:
    APP_SECRET = secrets.token_hex(32)
    print("WARNING: APP_SECRET not set. Sessions will not survive restarts.")

SESSION_MAX_AGE = int(float(os.environ.get("SESSION_DAYS", "30")) * 86400)
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "50"))
WEBHOOK_TIMEOUT = float(os.environ.get("WEBHOOK_TIMEOUT", "600"))
# Contact for push services (VAPID "sub" claim). Apple rejects invalid values.
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "mailto:echopost@example.com")
SSE_KEEPALIVE_SECONDS = 20  # below Cloudflare's 100s idle timeout
PRESENCE_TTL_SECONDS = 75   # visible clients send a heartbeat every 30s

serializer = URLSafeTimedSerializer(APP_SECRET, salt="ep-session")

app = FastAPI(title="EchoPost")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")

# ─── Auth Middleware ──────────────────────────────────────────────────────────
PUBLIC_PATHS = ("/login", "/auth", "/logout", "/manifest.webmanifest", "/sw.js", "/healthz")


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if not APP_PASSWORD:
            return await call_next(request)

        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith("/incoming") or path.startswith("/static/"):
            return await call_next(request)

        token = request.cookies.get("ep_session")
        if token:
            try:
                serializer.loads(token, max_age=SESSION_MAX_AGE)
                return await call_next(request)
            except (BadSignature, SignatureExpired):
                pass

        if request.method != "GET" or path == "/events" or path.startswith("/push/"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return StarletteRedirect(f"/login?next={path}")


app.add_middleware(AuthMiddleware)

# ─── Database ─────────────────────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                name      TEXT NOT NULL,
                description TEXT DEFAULT '',
                webhook_out TEXT DEFAULT '',
                webhook_in  TEXT DEFAULT '',
                created_at  TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                role       TEXT NOT NULL,
                content    TEXT NOT NULL,
                msg_type   TEXT DEFAULT 'text',
                created_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                endpoint   TEXT PRIMARY KEY,
                p256dh     TEXT NOT NULL,
                auth       TEXT NOT NULL,
                user_agent TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(channels)")}
        if "notify" not in cols:
            conn.execute("ALTER TABLE channels ADD COLUMN notify INTEGER NOT NULL DEFAULT 1")
        conn.commit()


init_db()

# ─── VAPID keys (generated once, stored in the DB unless set via env) ────────
def load_vapid() -> Vapid:
    pem = os.environ.get("VAPID_PRIVATE_KEY", "").strip().replace("\\n", "\n")
    if not pem:
        with get_db() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key='vapid_private_pem'").fetchone()
            if row:
                pem = row["value"]
            else:
                v = Vapid()
                v.generate_keys()
                pem = v.private_pem().decode()
                conn.execute("INSERT INTO settings (key, value) VALUES ('vapid_private_pem', ?)", (pem,))
                conn.commit()
    return Vapid.from_pem(pem.encode())


VAPID = load_vapid()
VAPID_PUBLIC_KEY = (
    base64.urlsafe_b64encode(
        VAPID.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    ).decode().rstrip("=")
)

# ─── Helpers ──────────────────────────────────────────────────────────────────
def db_channels():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM channels ORDER BY name").fetchall()
    return [dict(r) for r in rows]


def db_channel(channel_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
    return dict(row) if row else None


def db_messages(channel_id: int):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE channel_id=? ORDER BY id",
            (channel_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def safe_next(path: str) -> str:
    """Only allow same-site relative redirects (blocks //evil.com and /\\evil.com)."""
    if path.startswith("/") and not path.startswith("//") and not path.startswith("/\\"):
        return path
    return "/"


# ─── Live events (Server-Sent Events) ─────────────────────────────────────────
class Hub:
    """In-memory fan-out to connected browsers. One process, so no broker needed."""

    def __init__(self):
        self.clients: dict[str, dict] = {}

    def connect(self, client_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.clients[client_id] = {"queue": q, "visible": True, "seen": time.monotonic()}
        return q

    def disconnect(self, client_id: str, q: asyncio.Queue):
        c = self.clients.get(client_id)
        if c and c["queue"] is q:
            del self.clients[client_id]

    def set_visible(self, client_id: str, visible: bool):
        if client_id in self.clients:
            self.clients[client_id]["visible"] = visible
            self.clients[client_id]["seen"] = time.monotonic()

    def anyone_watching(self) -> bool:
        # Mobile browsers can drop a connection without closing it; a stale
        # "visible" flag must not swallow notifications forever.
        now = time.monotonic()
        return any(c["visible"] and now - c["seen"] < PRESENCE_TTL_SECONDS for c in self.clients.values())

    def publish(self, event: dict):
        for c in list(self.clients.values()):
            try:
                c["queue"].put_nowait(event)
            except asyncio.QueueFull:
                pass  # slow client; it reloads history on reconnect


hub = Hub()


def add_message(channel_id: int, role: str, content: str, msg_type: str = "text",
                origin: Optional[str] = None) -> dict:
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO messages (channel_id, role, content, msg_type) VALUES (?,?,?,?)",
            (channel_id, role, content, msg_type)
        )
        conn.commit()
        row = conn.execute("SELECT * FROM messages WHERE id=?", (cur.lastrowid,)).fetchone()
    msg = dict(row)
    hub.publish({"type": "message", "origin": origin, "message": msg})
    return msg


# ─── Web Push ─────────────────────────────────────────────────────────────────
def _send_push_sync(payload: str):
    with get_db() as conn:
        subs = [dict(r) for r in conn.execute("SELECT * FROM push_subscriptions")]
    dead = []
    for s in subs:
        try:
            webpush(
                subscription_info={"endpoint": s["endpoint"], "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}},
                data=payload,
                vapid_private_key=VAPID,
                vapid_claims={"sub": VAPID_SUBJECT},
                ttl=86400,
                timeout=10,
            )
        except WebPushException as e:
            status = getattr(e.response, "status_code", None)
            if status in (404, 410):
                dead.append(s["endpoint"])
            else:
                print(f"Push failed ({status}): {e}")
        except Exception as e:  # network errors must never break messaging
            print(f"Push failed: {e}")
    if dead:
        with get_db() as conn:
            conn.executemany("DELETE FROM push_subscriptions WHERE endpoint=?", [(d,) for d in dead])
            conn.commit()


async def notify(channel: dict, msg: dict, force: bool = False):
    """Push to all subscribed devices unless an EchoPost window is open and visible."""
    if not force and (not channel.get("notify", 1) or hub.anyone_watching()):
        return
    body = msg["content"]
    payload = json.dumps({
        "title": channel["name"],
        "body": body if len(body) <= 240 else body[:237] + "…",
        "url": f"/channel/{channel['id']}",
        "tag": f"channel-{channel['id']}",
    }, ensure_ascii=False)
    await asyncio.to_thread(_send_push_sync, payload)


def spawn_notify(channel: dict, msg: dict):
    asyncio.get_running_loop().create_task(notify(channel, msg))


# ─── Webhook forwarding ───────────────────────────────────────────────────────
def extract_reply(resp: httpx.Response) -> str:
    if "application/json" in resp.headers.get("content-type", ""):
        data = resp.json()
        if isinstance(data, list) and data and isinstance(data[0], dict):
            data = data[0]
        if isinstance(data, dict):
            for key in ("text", "output", "message", "response"):
                if data.get(key):
                    return data[key] if isinstance(data[key], str) else json.dumps(data[key], ensure_ascii=False, indent=2)
        return json.dumps(data, ensure_ascii=False, indent=2)
    return resp.text


async def forward(channel: dict, origin: Optional[str], user_msg: dict, err_prefix: str = "Webhook-Fehler", **post_kwargs):
    webhook = (channel.get("webhook_out") or "").strip()
    if not webhook:
        return JSONResponse({"error": "no_webhook", "message": "Kein ausgehender Webhook konfiguriert.",
                             "user_message": user_msg})
    headers = {"X-Webhook-Secret": WEBHOOK_SECRET} if WEBHOOK_SECRET else {}
    try:
        async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT) as client:
            resp = await client.post(webhook, headers=headers, **post_kwargs)
        resp.raise_for_status()
        reply = extract_reply(resp)
        msg = add_message(channel["id"], "assistant", reply, "text", origin)
        # Long-running workflows: the user may have switched away meanwhile.
        spawn_notify(channel, msg)
        return JSONResponse({"ok": True, "reply": reply, "message": msg, "user_message": user_msg})
    except (httpx.HTTPError, ValueError) as e:
        err = f"{err_prefix}: {e}"
        msg = add_message(channel["id"], "error", err, "text", origin)
        return JSONResponse({"error": "http_error", "message": err, "error_message": msg,
                             "user_message": user_msg})


async def read_limited(file: UploadFile) -> bytes:
    data = await file.read(MAX_UPLOAD_MB * 1024 * 1024 + 1)
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"Datei größer als {MAX_UPLOAD_MB} MB")
    return data


def to_mp3(audio_bytes: bytes, filename: str) -> bytes:
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    fmt = {"webm": "webm", "ogg": "ogg", "mp4": "mp4", "m4a": "mp4", "mp3": "mp3", "wav": "wav"}.get(ext)
    out = io.BytesIO()
    # format=None lets ffmpeg sniff the container (Safari records audio/mp4)
    AudioSegment.from_file(io.BytesIO(audio_bytes), format=fmt).export(out, format="mp3")
    return out.getvalue()


# ─── Routes: Auth ─────────────────────────────────────────────────────────────
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/"):
    return templates.TemplateResponse(request, "login.html", context={
        "next": safe_next(next), "error": None,
    })


@app.post("/auth")
async def auth(request: Request, password: str = Form(...), next: str = Form("/")):
    if APP_PASSWORD and hmac.compare_digest(password.encode(), APP_PASSWORD.encode()):
        token = serializer.dumps({"ok": True})
        response = RedirectResponse(safe_next(next), status_code=303)
        secure = request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https"
        response.set_cookie(
            "ep_session", value=token, httponly=True,
            samesite="lax", max_age=SESSION_MAX_AGE, secure=secure,
        )
        return response
    return templates.TemplateResponse(request, "login.html", context={
        "next": safe_next(next), "error": "Falsches Passwort",
    }, status_code=401)


@app.post("/logout")
async def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie("ep_session")
    return response


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


# ─── Routes: PWA ──────────────────────────────────────────────────────────────
@app.get("/manifest.webmanifest")
async def manifest():
    return JSONResponse({
        "name": "EchoPost",
        "short_name": "EchoPost",
        "description": "Chat mit deinen Webhooks und Automationen",
        "start_url": "/",
        "scope": "/",
        "id": "/",
        "display": "standalone",
        "background_color": "#09090b",
        "theme_color": "#09090b",
        "lang": "de",
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }, media_type="application/manifest+json")


@app.get("/sw.js")
async def service_worker():
    return FileResponse(
        os.path.join(BASE_DIR, "static", "sw.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


# ─── Routes: Pages ────────────────────────────────────────────────────────────
def render_index(request: Request, current: Optional[dict]):
    return templates.TemplateResponse(request, "index.html", context={
        "channels": db_channels(),
        "current": current,
        "messages": db_messages(current["id"]) if current else [],
        "webhook_active": bool(WEBHOOK_SECRET),
        "password_active": bool(APP_PASSWORD),
    })


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    channels = db_channels()
    return render_index(request, channels[0] if channels else None)


@app.get("/channel/{channel_id}", response_class=HTMLResponse)
async def channel_view(request: Request, channel_id: int):
    current = db_channel(channel_id)
    if not current:
        return RedirectResponse("/")
    return render_index(request, current)


@app.get("/channel/{channel_id}/messages")
async def channel_messages(channel_id: int, after: int = 0):
    """Catch-up after an SSE reconnect."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE channel_id=? AND id>? ORDER BY id", (channel_id, after)
        ).fetchall()
    return {"messages": [dict(r) for r in rows]}


# ─── Routes: Live events ──────────────────────────────────────────────────────
@app.get("/events")
async def events(request: Request, client_id: str = ""):
    client_id = client_id[:64] or uuid.uuid4().hex
    q = hub.connect(client_id)

    async def stream():
        try:
            yield "retry: 3000\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(q.get(), timeout=SSE_KEEPALIVE_SECONDS)
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            hub.disconnect(client_id, q)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
    })


@app.post("/presence")
async def presence(request: Request):
    body = await request.json()
    hub.set_visible(str(body.get("client_id", ""))[:64], bool(body.get("visible")))
    return {"ok": True}


# ─── Routes: Push subscriptions ───────────────────────────────────────────────
@app.get("/push/key")
async def push_key():
    return {"publicKey": VAPID_PUBLIC_KEY}


@app.post("/push/subscribe")
async def push_subscribe(request: Request):
    sub = await request.json()
    endpoint = sub.get("endpoint", "")
    keys = sub.get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise HTTPException(400, "Ungültiges Abo")
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO push_subscriptions (endpoint, p256dh, auth, user_agent) VALUES (?,?,?,?)",
            (endpoint, keys["p256dh"], keys["auth"], request.headers.get("user-agent", "")[:200])
        )
        conn.commit()
    return {"ok": True}


@app.post("/push/unsubscribe")
async def push_unsubscribe(request: Request):
    body = await request.json()
    with get_db() as conn:
        conn.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (body.get("endpoint", ""),))
        conn.commit()
    return {"ok": True}


@app.post("/push/test")
async def push_test():
    await notify({"id": 0, "name": "EchoPost", "notify": 1},
                 {"content": "Push funktioniert ✓"}, force=True)
    return {"ok": True}


# ─── Routes: Channel CRUD ─────────────────────────────────────────────────────
@app.post("/channel/create")
async def channel_create(
    name: str = Form(...),
    description: str = Form(""),
    webhook_out: str = Form(""),
    webhook_in: str = Form(""),
    notify: Optional[str] = Form(None),
):
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO channels (name, description, webhook_out, webhook_in, notify) VALUES (?,?,?,?,?)",
            (name.strip(), description.strip(), webhook_out.strip(), webhook_in.strip(), 1 if notify else 0)
        )
        conn.commit()
        new_id = cur.lastrowid
    return RedirectResponse(f"/channel/{new_id}", status_code=303)


@app.post("/channel/{channel_id}/update")
async def channel_update(
    channel_id: int,
    name: str = Form(...),
    description: str = Form(""),
    webhook_out: str = Form(""),
    webhook_in: str = Form(""),
    notify: Optional[str] = Form(None),
):
    with get_db() as conn:
        conn.execute(
            "UPDATE channels SET name=?, description=?, webhook_out=?, webhook_in=?, notify=? WHERE id=?",
            (name.strip(), description.strip(), webhook_out.strip(), webhook_in.strip(),
             1 if notify else 0, channel_id)
        )
        conn.commit()
    return RedirectResponse(f"/channel/{channel_id}", status_code=303)


@app.post("/channel/{channel_id}/delete")
async def channel_delete(channel_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM messages WHERE channel_id=?", (channel_id,))
        conn.execute("DELETE FROM channels WHERE id=?", (channel_id,))
        conn.commit()
    return RedirectResponse("/", status_code=303)


@app.post("/channel/{channel_id}/clear")
async def channel_clear(channel_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM messages WHERE channel_id=?", (channel_id,))
        conn.commit()
    hub.publish({"type": "cleared", "channel_id": channel_id})
    return RedirectResponse(f"/channel/{channel_id}", status_code=303)


# ─── Routes: Messaging ────────────────────────────────────────────────────────
@app.post("/channel/{channel_id}/send")
async def send_message(channel_id: int, request: Request):
    """Send text message → forward to outgoing webhook → store response."""
    channel = db_channel(channel_id)
    if not channel:
        raise HTTPException(404)
    body = await request.json()
    text = str(body.get("text", "")).strip()
    if not text:
        raise HTTPException(400, "Empty message")
    origin = request.headers.get("x-client-id")
    user_msg = add_message(channel_id, "user", text, "text", origin)
    return await forward(channel, origin, user_msg, json={"type": "text", "text": text})


@app.post("/channel/{channel_id}/send-audio")
async def send_audio(channel_id: int, request: Request, file: UploadFile = File(...)):
    """Convert recording to MP3, forward to outgoing webhook, store result."""
    channel = db_channel(channel_id)
    if not channel:
        raise HTTPException(404)
    origin = request.headers.get("x-client-id")
    audio_bytes = await read_limited(file)
    try:
        mp3_bytes = await asyncio.to_thread(to_mp3, audio_bytes, file.filename or "")
    except Exception as e:
        msg = add_message(channel_id, "error", f"Audio-Konvertierung fehlgeschlagen: {e}", "text", origin)
        return JSONResponse({"error": "audio_error", "message": msg["content"], "error_message": msg})

    filename = "recording.mp3"
    label = str(request.query_params.get("label") or f"🎙 {filename}")[:80]
    user_msg = add_message(channel_id, "user", label, "audio", origin)
    return await forward(
        channel, origin, user_msg,
        files={"file": (filename, mp3_bytes, "audio/mpeg")},
        data={"type": "audio"},
    )


@app.post("/channel/{channel_id}/upload")
async def upload_file(channel_id: int, request: Request, file: UploadFile = File(...)):
    """Upload file → forward to outgoing webhook."""
    channel = db_channel(channel_id)
    if not channel:
        raise HTTPException(404)
    origin = request.headers.get("x-client-id")
    file_bytes = await read_limited(file)
    filename = file.filename or "upload"
    user_msg = add_message(channel_id, "user", f"📎 {filename}", "file", origin)
    return await forward(
        channel, origin, user_msg, err_prefix="Upload-Fehler",
        files={"file": (filename, file_bytes, file.content_type or "application/octet-stream")},
        data={"type": "file", "filename": filename},
    )


# ─── Incoming webhook endpoint ────────────────────────────────────────────────
@app.post("/incoming/{channel_id}")
async def incoming_webhook(channel_id: int, request: Request):
    """External services can POST to this endpoint to push messages into a channel."""
    if WEBHOOK_SECRET:
        provided = request.headers.get("X-Webhook-Secret", "")
        if not hmac.compare_digest(provided.encode(), WEBHOOK_SECRET.encode()):
            raise HTTPException(403, "Invalid webhook secret")

    channel = db_channel(channel_id)
    if not channel:
        raise HTTPException(404)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {"text": json.dumps(body, ensure_ascii=False)}
    content = body.get("text") or body.get("message") or body.get("output") or json.dumps(body, ensure_ascii=False)
    msg = add_message(channel_id, "assistant", str(content), "text")
    spawn_notify(channel, msg)
    return JSONResponse({"ok": True, "id": msg["id"]})
