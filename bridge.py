#!/usr/bin/env python3
# Telegram <-> GitHub relay (issue comments as bus; issue TITLE carries snapshot URL).
# - Triggered by issue_comment on issue #1; keeps polling RUN_SECONDS after.
# - "OUTBOX <enc(JSON)>" comment -> decrypt & send Telegram messages.
# - Telegram messages -> INBOX comment + inbox_latest.txt.
# - Media downloaded encrypted -> files/<id>.<ext>.enc; uploaded (encrypted) to
#   catbox.moe (permanent) with litterbox fallback; URL included in metadata.
# - Issue #1 TITLE becomes "inbox-relay <url>" where url points to
#   enc(JSON snapshot {"urls":{id:url}, "items":[...], "probe":{...}}).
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
LITTER = "https://litterbox.catbox.moe/resources/internals/api.php"
CATBOX = "https://catbox.moe/user/api.php"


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


def patch_issue(title=None, body=None):
    payload = {}
    if title is not None:
        payload["title"] = title
    if body is not None:
        payload["body"] = body
    if not payload:
        return
    try:
        r = requests.patch(f"{GH}/repos/{REPO}/issues/{ISSUE_NUM}",
                           headers=_hdr(), json=payload, timeout=20)
        if r.status_code >= 300:
            print("patch issue err", r.status_code, r.text[:200])
    except Exception as e:
        print("patch issue exception", e)


if not BOT_TOKEN or not REPO or not GH_TOKEN:
    sys.exit(1)

try:
    me = requests.get(f"{TG}/getMe", timeout=20).json()
    print("getMe ok=%s user=%s" % (me.get("ok"), (me.get("result") or {}).get("username")))
except Exception as e:
    print("getMe exception", repr(e)[:120])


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


def list_repo_dir(path):
    r = requests.get(f"{GH}/repos/{REPO}/contents/{path}", headers=_hdr(), timeout=30)
    if r.status_code != 200:
        return []
    try:
        return r.json() or []
    except Exception:
        return []


def get_issue_comments():
    r = requests.get(f"{GH}/repos/{REPO}/issues/{ISSUE_NUM}/comments",
                     headers=_hdr(), params={"per_page": 100}, timeout=30)
    if r.status_code != 200:
        return []
    try:
        return r.json()
    except Exception:
        return []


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


def catbox_upload(data, fname):
    try:
        r = requests.post(CATBOX, data={"reqtype": "fileupload"},
                          files={"fileToUpload": (fname, data)}, timeout=120)
        t = (r.text or "").strip()
        if r.status_code == 200 and t.startswith("http"):
            return t
        print("catbox bad resp", r.status_code, t[:100])
    except Exception as e:
        print("catbox err", e)
    return None


def litterbox_upload(data, fname):
    try:
        r = requests.post(LITTER,
                          data={"reqtype": "fileupload", "time": "72h"},
                          files={"fileToUpload": (fname, data)},
                          timeout=120)
        t = (r.text or "").strip()
        if r.status_code == 200 and t.startswith("http"):
            return t
        print("litterbox bad resp", r.status_code, t[:100])
    except Exception as e:
        print("litterbox err", e)
    return None


def upload_any(data, fname):
    u = catbox_upload(data, fname)
    if u:
        return u
    return litterbox_upload(data, fname)


def fetch_tg_file(file_id, dest_path, fname, max_bytes=20 * 1024 * 1024):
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
        lb = upload_any(packed, os.path.basename(dest_path))
        return {"path": dest_path, "url": lb}
    except Exception as e:
        print("fetch_tg_file exception", e)
        return None


def build_snapshot():
    urls = {}
    files = list_repo_dir("files")
    for f in files:
        name = f.get("name") or ""
        if not name.endswith(".enc"):
            continue
        if name.endswith(".bin.enc"):
            key = name[:-8]
        else:
            key = name[:-4]
        if not key.isdigit():
            continue
        if key in urls:
            continue
        try:
            raw, _ = gh_get(f"files/{name}")
            if raw is None:
                continue
            lb = upload_any(raw, name)
            if lb:
                urls[key] = lb
        except Exception as e:
            print("upload file err", name, e)

    items = {}
    for c in get_issue_comments():
        b = c.get("body") or ""
        if b.startswith("INBOX "):
            try:
                payload = json.loads(dec(b[6:].strip()))
                for it in payload:
                    items[it["id"]] = it
            except Exception as e:
                print("decode inbox comment err", e)
    out = []
    for i in sorted(items):
        it = items[i]
        u = urls.get(str(i))
        if u:
            it.setdefault("file", {})
            it["file"]["url"] = u
        out.append(it)
    probe = {"catbox": catbox_upload(b"probe", "probe.txt"),
             "litterbox": litterbox_upload(b"probe", "probe.txt")}
    return {"urls": urls, "items": out, "probe": probe}


def update_issue_snapshot():
    try:
        snap = build_snapshot()
        data = enc(json.dumps(snap, ensure_ascii=False)).encode("utf-8")
        url = upload_any(data, "snap.enc")
        if url:
            patch_issue(title="inbox-relay " + url, body="snapshot url in title")
        else:
            patch_issue(body=enc(json.dumps(snap, ensure_ascii=False)))
        print("snapshot: items=%d urls=%d url=%s" % (len(snap.get("items", [])), len(snap.get("urls", {})), url))
    except Exception as e:
        print("update_issue_snapshot err", e)


update_issue_snapshot()


def media_of(msg):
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
                    fname = payload_m.get("file_name") or (mk + ext)
                    got = fetch_tg_file(payload_m["file_id"], path, fname)
                    if got:
                        file_meta = {
                            "name": enc(fname),
                            "mime": payload_m.get("mime_type") or "",
                            "size": int(payload_m.get("file_size") or 0),
                            "path": got["path"],
                            "url": got["url"],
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
            update_issue_snapshot()
        time.sleep(1)

    print("bridge end, offset=", offset)


if __name__ == "__main__":
    main()
