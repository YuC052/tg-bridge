#!/usr/bin/env python3
# Telegram <-> GitHub relay using issue comments as the message bus.
# Triggered by issue_comment on issue #1:
#   comment "OUTBOX <enc(JSON)>" -> decrypt & send Telegram messages via Bot API
#   then poll Telegram for RUN_SECONDS -> new messages posted as "INBOX <enc(JSON)>" comments
#   media (document/photo/video/voice/...) downloaded encrypted into files/<update_id>.<ext>.enc
#   item also carries "kind" (document/photo/.../text/other) and "keys" for unknown kinds.
# Also mirrors the latest INBOX payload (encrypted) into inbox_latest.txt for easy fetch.
import os, json, time, base64, hashlib, sys, requests

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ENC_KEY = os.environ.get("ENC_KEY", "").strip()
REPO = os.environ.get("REPO", "").strip()
GH_TOKEN = os.environ.get("GH_TOKEN", "").strip()
ISSUE_NUM = int(os.environ.get("ISSUE_NUM", "1"))
COMMENT_BODY = os.environ.get("COMMENT_BODY", "")
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "270"))

TG = "https://api.telegram.org/bot" + BOT_TOKEN
GH = "https://api.github.com"


def _hdr():
    return {
        "Authorization": f"Bearer {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def post_comment(body):
    try:
        r = requests.post(f"{GH}/repos/{REPO}/issues/{ISSUE_NUM}/comments",
                          headers=_hdr(), json={"body": body}, timeout=20)
        if r.status_code >= 300:
            print("comment err", r.status_code, r.text[:200])
    except Exception as e:
        print("comment exception", e)


post_comment("ALIVE " + str(int(time.time())))

if not BOT_TOKEN or not REPO or not GH_TOKEN:
    post_comment("DIAG missing env: bot=%s repo=%s gh=%s" % (bool(BOT_TOKEN), bool(REPO), bool(GH_TOKEN)))
    sys.exit(1)

try:
    me = requests.get(f"{TG}/getMe", timeout=20).json()
    post_comment("DIAG getMe ok=%s user=%s" % (me.get("ok"), (me.get("result") or {}).get("username")))
except Exception as e:
    post_comment("DIAG getMe exception " + repr(e)[:120])


def gh_get(path):
    r = requests.get(f"{GH}/repos/{REPO}/contents/{path}", headers=_hdr(), timeout=30)
    if r.status_code == 404:
        return None, None
    r.raise_for_status()
    j = r.json()
    raw = base64.b64decode(j.get("content", "") or "")
    return raw, j.get("sha")


def gh_put(path, data, sha, msg):
    body = {"message": msg, "content": base64.b64encode(data).decode()}
    if sha:
        body["sha"] = sha
    r = requests.put(f"{GH}/repos/{REPO}/contents/{path}", headers=_hdr(), json=body, timeout=60)
    if r.status_code in (200, 201):
        return r.json().get("content", {}).get("sha")
    print("gh_put", path, r.status_code, r.text[:200])
    return sha


def sync_latest_inbox():
    """Mirror the latest INBOX comment payload into inbox_latest.txt."""
    try:
        r = requests.get(f"{GH}/repos/{REPO}/issues/{ISSUE_NUM}/comments",
                         headers=_hdr(), params={"per_page": 100}, timeout=30)
        if r.status_code != 200:
            print("sync comments err", r.status_code)
            return
        latest = None
        for c in r.json():
            b = c.get("body") or ""
            if b.startswith("INBOX "):
                latest = b[6:].strip()
        if not latest:
            return
        raw, sha = gh_get("inbox_latest.txt")
        if raw is not None and raw.decode("utf-8", "ignore").strip() == latest:
            return
        gh_put("inbox_latest.txt", latest.encode("utf-8"), sha, "inbox_latest")
    except Exception as e:
        print("sync_latest_inbox err", e)


sync_latest_inbox()


def _stream(key, n):
    out = b""
    c = 0
    while len(out) < n:
        out += hashlib.sha256(key + c.to_bytes(8, "big")).digest()
        c += 1
    return out[:n]


def enc(text):
    data = text.encode("utf-8")
    if not ENC_KEY:
        return "b64:" + base64.b64encode(data).decode()
    key = hashlib.sha256(ENC_KEY.encode()).digest()
    nonce = os.urandom(12)
    out = bytes(a ^ b for a, b in zip(data, _stream(key + nonce, len(data))))
    return "x:" + base64.b64encode(nonce + out).decode()


def dec(s):
    if s.startswith("b64:"):
        return base64.b64decode(s[4:]).decode("utf-8")
    raw = base64.b64decode(s[2:])
    if not ENC_KEY:
        return raw.decode("utf-8")
    nonce, data = raw[:12], raw[12:]
    key = hashlib.sha256(ENC_KEY.encode()).digest()
    out = bytes(a ^ b for a, b in zip(data, _stream(key + nonce, len(data))))
    return out.decode("utf-8")


def encb(data):
    if not ENC_KEY:
        return base64.b64encode(data)
    key = hashlib.sha256(ENC_KEY.encode()).digest()
    nonce = os.urandom(12)
    out = bytes(a ^ b for a, b in zip(data, _stream(key + nonce, len(data))))
    return nonce + out


def tg_get(method, params):
    return requests.get(f"{TG}/{method}", params=params, timeout=30).json()


def tg_post(method, payload):
    return requests.post(f"{TG}/{method}", json=payload, timeout=30).json()


def load_json(path, default):
    raw, sha = gh_get(path)
    if raw is None:
        return json.loads(json.dumps(default)), sha
    try:
        return json.loads(raw.decode("utf-8")), sha
    except Exception:
        return json.loads(json.dumps(default)), sha


def fetch_tg_file(file_id, dest_path, max_bytes=20 * 1024 * 1024):
    """Download a Telegram file and store it encrypted in the repo. Returns path or None."""
    try:
        g = requests.get(f"{TG}/getFile", params={"file_id": file_id}, timeout=30).json()
        if not g.get("ok"):
            print("getFile err", g.get("description"))
            return None
        file_path = (g.get("result") or {}).get("file_path")
        if not file_path:
            return None
        url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
        r = requests.get(url, timeout=120)
        if r.status_code != 200:
            print("file download err", r.status_code)
            return None
        data = r.content
        if len(data) > max_bytes:
            print("file too big", len(data))
            return None
        packed = encb(data)
        gh_put(dest_path, packed, None, f"file {dest_path}")
        return dest_path
    except Exception as e:
        print("fetch_tg_file exception", e)
        return None


def media_of(msg):
    """Return (kind, payload, ext) for a media message, else None."""
    if msg.get("document"):
        return "document", msg["document"], ".bin"
    if msg.get("photo"):
        return "photo", msg["photo"][-1], ".jpg"
    if msg.get("video"):
        return "video", msg["video"], ".mp4"
    if msg.get("animation"):
        return "animation", msg["animation"], ".mp4"
    if msg.get("audio"):
        return "audio", msg["audio"], ".mp3"
    if msg.get("voice"):
        return "voice", msg["voice"], ".ogg"
    if msg.get("video_note"):
        return "video_note", msg["video_note"], ".mp4"
    if msg.get("sticker"):
        return "sticker", msg["sticker"], ".webp"
    return None


def main():
    if COMMENT_BODY.startswith("OUTBOX "):
        try:
            payload = json.loads(dec(COMMENT_BODY[7:].strip()))
            for item in payload.get("items", []):
                chat = int(dec(item["chat"]))
                text = dec(item["enc"])
                tg_post("sendMessage", {"chat_id": chat, "text": text})
                time.sleep(0.3)
        except Exception as e:
            print("outbox err", e)

    state, state_sha = load_json("state.json", {"offset": 0})
    offset = int(state.get("offset", 0))
    deadline = time.time() + RUN_SECONDS
    print("bridge start, offset=", offset, "run=", RUN_SECONDS)

    while time.time() < deadline:
        try:
            r = tg_get("getUpdates", {"offset": offset, "timeout": 8, "allowed_updates": json.dumps(["message"])})
        except Exception as e:
            print("tg poll err", e)
            time.sleep(3)
            continue
        batch = []
        if r.get("ok"):
            for upd in r.get("result", []):
                offset = int(upd["update_id"]) + 1
                msg = upd.get("message") or {}
                chat = (msg.get("chat") or {}).get("id")
                if chat is None:
                    continue
                text = msg.get("text") or msg.get("caption") or ""
                m = media_of(msg)
                kind = "text" if (text and not m) else ("other" if not m else m[0])
                file_meta = None
                if m:
                    mk, payload_m, ext = m
                    path = f"files/{upd['update_id']}{ext}.enc"
                    if fetch_tg_file(payload_m["file_id"], path):
                        fname = payload_m.get("file_name") or (mk + ext)
                        file_meta = {
                            "name": enc(fname),
                            "mime": payload_m.get("mime_type") or "",
                            "size": int(payload_m.get("file_size") or 0),
                            "path": path,
                        }
                if not text and not file_meta and not m:
                    text = "[non-text message]"
                name = (msg.get("from") or {}).get("first_name") or ""
                item = {
                    "id": upd["update_id"],
                    "chat": enc(str(chat)),
                    "from": enc(name),
                    "enc": enc(text),
                    "ts": int(time.time()),
                    "kind": kind,
                }
                if file_meta:
                    item["file"] = file_meta
                if kind == "other":
                    item["keys"] = sorted(msg.keys())
                batch.append(item)
        if batch:
            payload = enc(json.dumps(batch, ensure_ascii=False))
            post_comment("INBOX " + payload)
            raw, sha = gh_get("inbox_latest.txt")
            gh_put("inbox_latest.txt", payload.encode("utf-8"), sha, "inbox_latest")
            state["offset"] = offset
            data = json.dumps(state, ensure_ascii=False).encode("utf-8")
            state_sha = gh_put("state.json", data, state_sha, "state offset")
        time.sleep(1)

    print("bridge end, offset=", offset)


if __name__ == "__main__":
    main()
