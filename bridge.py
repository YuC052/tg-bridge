#!/usr/bin/env python3
# Telegram <-> GitHub relay for DSH agent (private-repo, on-demand).
# Triggered by a push; polls Telegram for RUN_SECONDS, stores messages
# (encrypted, incl. chat id) into inbox.json, sends pending outbox.json replies.
import os, json, time, base64, hashlib, sys, requests

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ENC_KEY = os.environ.get("ENC_KEY", "").strip()
REPO = os.environ.get("REPO", "").strip()
GH_TOKEN = os.environ.get("GH_TOKEN", "").strip()
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "270"))

if not BOT_TOKEN or not REPO or not GH_TOKEN:
    print("missing env (BOT_TOKEN/REPO/GH_TOKEN)")
    sys.exit(1)

TG = "https://api.telegram.org/bot" + BOT_TOKEN
GH = "https://api.github.com"


def gh_headers():
    return {
        "Authorization": f"Bearer {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def gh_get(path):
    r = requests.get(f"{GH}/repos/{REPO}/contents/{path}", headers=gh_headers(), timeout=30)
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
    r = requests.put(f"{GH}/repos/{REPO}/contents/{path}", headers=gh_headers(), json=body, timeout=30)
    if r.status_code in (200, 201):
        return r.json().get("content", {}).get("sha")
    print("gh_put", path, r.status_code, r.text[:200])
    return sha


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


def main():
    state, state_sha = load_json("state.json", {"offset": 0})
    inbox, inbox_sha = load_json("inbox.json", {"messages": []})
    offset = int(state.get("offset", 0))
    deadline = time.time() + RUN_SECONDS
    dirty_inbox = False
    dirty_state = False
    print("bridge start, offset=", offset, "run=", RUN_SECONDS, "s")

    while time.time() < deadline:
        try:
            r = tg_get("getUpdates", {"offset": offset, "timeout": 8, "allowed_updates": json.dumps(["message"])})
        except Exception as e:
            print("tg poll err", e)
            time.sleep(3)
            continue
        if r.get("ok"):
            for upd in r.get("result", []):
                offset = int(upd["update_id"]) + 1
                msg = upd.get("message") or {}
                chat = (msg.get("chat") or {}).get("id")
                text = msg.get("text") or msg.get("caption") or ""
                if chat is None:
                    continue
                if not text:
                    text = "[non-text message]"
                name = (msg.get("from") or {}).get("first_name") or ""
                inbox.setdefault("messages", []).append({
                    "id": upd["update_id"],
                    "chat": enc(str(chat)),
                    "from": enc(name),
                    "enc": enc(text),
                    "ts": int(time.time()),
                })
                dirty_inbox = True
                dirty_state = True
            state["offset"] = offset

        if dirty_inbox:
            data = json.dumps(inbox, ensure_ascii=False).encode("utf-8")
            inbox_sha = gh_put("inbox.json", data, inbox_sha, f"inbox: {len(inbox['messages'])} msg(s)")
            dirty_inbox = False
        if dirty_state:
            data = json.dumps(state, ensure_ascii=False).encode("utf-8")
            state_sha = gh_put("state.json", data, state_sha, "state offset")
            dirty_state = False

        try:
            outbox, outbox_sha = load_json("outbox.json", {"replies": []})
            pending = [x for x in outbox.get("replies", []) if not x.get("sent")]
            if pending:
                for item in pending:
                    try:
                        sent_text = dec(item.get("enc", ""))
                        chat_id = int(dec(item.get("chat", "")))
                        tg_post("sendMessage", {"chat_id": chat_id, "text": sent_text})
                    except Exception as e:
                        print("send err", e)
                    item["sent"] = True
                data = json.dumps(outbox, ensure_ascii=False).encode("utf-8")
                gh_put("outbox.json", data, outbox_sha, "outbox sent")
        except Exception as e:
            print("outbox err", e)

        time.sleep(1)

    print("bridge end, offset=", offset)


if __name__ == "__main__":
    main()
