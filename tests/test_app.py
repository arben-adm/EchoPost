import importlib
import json
import shutil
import subprocess
import sys

import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def app_module(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("APP_PASSWORD", "pw")
    monkeypatch.setenv("APP_SECRET", "x" * 32)
    monkeypatch.setenv("WEBHOOK_SECRET", "hook")
    sys.modules.pop("main", None)
    mod = importlib.import_module("main")
    pushes = []
    monkeypatch.setattr(mod, "_send_push_sync", lambda payload: pushes.append(json.loads(payload)))
    mod._pushes = pushes
    return mod


def fake_webhook(mod, monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(mod.httpx, "AsyncClient", factory)


def login(client):
    r = client.post("/auth", data={"password": "pw", "next": "/"}, follow_redirects=False)
    assert r.status_code == 303


def make_channel(client, url="https://n8n.test/webhook/x"):
    r = client.post("/channel/create", data={"name": "Bot", "webhook_out": url, "notify": "1"}, follow_redirects=False)
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_public_pwa_files_and_auth(app_module):
    c = TestClient(app_module.app)
    assert c.get("/manifest.webmanifest").json()["display"] == "standalone"
    assert "showNotification" in c.get("/sw.js").text
    assert c.get("/static/icons/icon-192.png").status_code == 200
    assert c.get("/push/key").status_code == 401
    assert c.get("/", follow_redirects=False).status_code == 307


def test_open_redirect_blocked(app_module):
    assert app_module.safe_next("//evil.com") == "/"
    assert app_module.safe_next("/\\evil.com") == "/"
    assert app_module.safe_next("/channel/1") == "/channel/1"


def test_send_text_roundtrip(app_module, monkeypatch):
    seen = {}

    def handler(request):
        seen["secret"] = request.headers.get("x-webhook-secret")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=[{"output": "pong"}])

    fake_webhook(app_module, monkeypatch, handler)
    c = TestClient(app_module.app)
    login(c)
    ch = make_channel(c)
    data = c.post(f"/channel/{ch}/send", json={"text": "ping"}).json()
    assert data["ok"] and data["reply"] == "pong"
    assert data["user_message"]["content"] == "ping"
    assert seen == {"secret": "hook", "body": {"type": "text", "text": "ping"}}
    msgs = c.get(f"/channel/{ch}/messages?after=0").json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]


def test_incoming_requires_secret_and_pushes(app_module):
    c = TestClient(app_module.app)
    login(c)
    ch = make_channel(c)
    assert c.post(f"/incoming/{ch}", json={"text": "hi"}).status_code == 403
    r = c.post(f"/incoming/{ch}", json={"text": "Film importiert"}, headers={"X-Webhook-Secret": "hook"})
    assert r.json()["ok"]
    assert app_module._pushes and app_module._pushes[0]["body"] == "Film importiert"
    assert app_module._pushes[0]["url"] == f"/channel/{ch}"


def test_no_push_when_muted_or_watching(app_module):
    c = TestClient(app_module.app)
    login(c)
    ch = make_channel(c)
    app_module.hub.connect("tab1")  # a visible open window
    c.post(f"/incoming/{ch}", json={"text": "a"}, headers={"X-Webhook-Secret": "hook"})
    assert app_module._pushes == []
    app_module.hub.set_visible("tab1", False)
    c.post(f"/channel/{ch}/update", data={"name": "Bot"})  # notify unchecked → muted
    c.post(f"/incoming/{ch}", json={"text": "b"}, headers={"X-Webhook-Secret": "hook"})
    assert app_module._pushes == []


def test_hub_publishes_messages(app_module):
    q = app_module.hub.connect("tab")
    app_module.add_message(1, "assistant", "hello", origin="other")
    ev = q.get_nowait()
    assert ev["type"] == "message" and ev["message"]["content"] == "hello" and ev["origin"] == "other"


def test_push_subscription_crud(app_module):
    c = TestClient(app_module.app)
    login(c)
    sub = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "k", "auth": "a"}}
    assert c.post("/push/subscribe", json=sub).json()["ok"]
    assert c.post("/push/subscribe", json={"endpoint": "http://x"}).status_code == 400
    assert len(c.get("/push/key").json()["publicKey"]) > 80
    assert c.post("/push/unsubscribe", json={"endpoint": sub["endpoint"]}).json()["ok"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")
@pytest.mark.parametrize("ext", ["webm", "mp4"])
def test_audio_conversion_formats(app_module, tmp_path, ext):
    src = tmp_path / f"a.{ext}"
    codec = ["-c:a", "libopus"] if ext == "webm" else ["-c:a", "aac"]
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=1", *codec, str(src)], check=True)
    mp3 = app_module.to_mp3(src.read_bytes(), f"recording.{ext}")
    assert mp3[:3] == b"ID3" or mp3[:2] == b"\xff\xfb"
