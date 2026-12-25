# tg-bridge

Telegram <-> DSH bridge via GitHub Actions.

- Telegram messages -> Actions (getUpdates) -> `inbox.json` (encrypted with ENC_KEY)
- Replies -> `outbox.json` (encrypted) -> Actions -> Telegram sendMessage

Secrets needed (repo Settings -> Secrets and variables -> Actions):
- `BOT_TOKEN` — token from @BotFather
- `ENC_KEY` — shared symmetric key

Workflow file: `.github/workflows/bridge.yml`
