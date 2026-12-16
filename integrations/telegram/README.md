# Telegram rep companion: runbook (ADR-0011, proposed)

The companion is read-only. A rep sends `/day` from their phone and sees what needs attention today: due and overdue accounts, drafts to review, meetings, and hot or at-risk counts. Then they open Sales Mama to act. It never messages customers and cannot approve or send.

```
dedicated clone --publish.ps1|sh every 10 min--> <snapshot folder>/<rep>.json   (only from a clean, up-to-date checkout)
                                                        | read only
allow.json + PAUSED (manager, in person) --> bot.py (one poller, OS lock) <--> private Telegram chats
```

## Try it without a phone
- Run `python integrations/telegram/demo.py` (options `--rep <id>`, `--date YYYY-MM-DD`; default `mei` on 2026-11-03, 09:00 SGT).
- It prints the `/day` answer and the morning digest that rep would get, on fictional data from `examples/demo/`.
- It uses the real snapshot and bot code with an in-memory transport: no token, no network, and nothing written to the repo or `~/.config`.

## Demo (synthetic data, this PC)
1. **Create a bot.** In Telegram, open @BotFather, send `/newbot` and copy the token. In BotFather's bot settings, turn off "Allow Groups".
2. **Save the token.** Run `! python3 scripts/connect.py telegram init` as the manager and type the token. It is stored in `~/.config/sales-mama/telegram.json`, outside the repo.
3. **Publish snapshots.** Run `python3 scripts/rep_digest.py --all --names --out ~/.config/sales-mama/telegram/snapshots`.
   - First the manager creates `knowledge/telegram.yaml` with `pilot: [<rep ids>]`. Only those people get snapshots, and only for accounts in a `live` market.
   - `--names` shows only the names listed in that file under `names:`, as `<account id>: <display name>`.
   - Use it only once the DPO agrees.
   - Any other account is counted but not named.
4. **Start the bot.** Run `python integrations/telegram/bot.py`. Then send `/start` to the bot from your phone; it answers with your numeric ID.
5. **Pair the phone.** Run `python3 scripts/connect.py telegram allow <rep> <id>`, then send `/day` from the phone.

## Run it for a pilot
- **Host.** Use an always-on machine and give the publisher and the bot separate OS accounts.
  - Set `MAMA_TELEGRAM_SNAPSHOTS` to the **same** snapshot-only folder for both. The publisher's account can write it; the bot's account can only read it.
  - **Control folder.** The manager's `connect.py telegram …` and the bot must use the same control folder: set `MAMA_CONFIG_DIR` to it for both. It holds `telegram.json` (token), `telegram/allow.json` (pairings), `telegram/PAUSED` (kill switch) and `telegram/state.json` + `bot.log` (bot state).
  - **Permissions on that folder.** The manager writes `telegram.json` and `allow.json`; the bot only reads them. Both read and write `PAUSED`. Only the bot writes `state.json` and `bot.log`. Nobody else gets access.
  - Before the pilot, check these permissions with the real service accounts, and test a bot install that has no clone.
- **Publisher.** Use a dedicated read-only clone, not someone's working copy.
  - Run `publish.ps1` (Windows) or `publish.sh` every 10 minutes.
  - Each run does `git pull --ff-only`, then `rep_digest.py --all --require-clean-upstream`. That writes nothing unless the checkout is clean and exactly at its upstream.
  - When the check fails, the bot answers "data temporarily unavailable" after 15 minutes.
- **Bot.** Keep it running with Task Scheduler (at startup, restart on failure, do not start a new instance if one is running) or with systemd.
  - Only one bot may poll a token.
  - The OS holds `bot.lock` while the bot runs, so a crashed bot never blocks the restart.
- **Health.**
  - `python3 scripts/connect.py telegram status` shows whether the token is set, who is paired, how old the snapshots are and whether the bot is running.
  - `bot.log` holds fixed event codes only, never message text.

## Day-to-day (manager)
| Task | How |
|---|---|
| Pair a rep | Watch them send `/start`, then run `connect.py telegram allow <rep> <id>`. To reuse an ID, revoke its holder first |
| A rep leaves or loses their phone | Run `connect.py telegram revoke <rep>`. It applies to the very next send |
| Stop everything now | Send `/pause` from your own Telegram, or run `connect.py telegram pause` (it writes `PAUSED`, which the bot checks before every send). A phone `/pause` ends with `/resume`. A computer pause ends only with `connect.py telegram resume`, so a lost phone cannot lift it |
| Rotate the token | Use `/revoke` in @BotFather, then `connect.py telegram init`, then restart the bot |
| Show a company's name | Add `<account id>: <display name>` under `names:` in `knowledge/telegram.yaml` (only after the DPO agrees; never a person's name) |
| Add or remove a pilot member | Edit `pilot:` in `knowledge/telegram.yaml`. On the next publish, anyone removed loses their snapshot. Also run `revoke` |

## Rules
- Do not paste or forward customer messages to the bot. It refuses them, but the content has already reached Telegram's servers.
- No groups. The bot ignores them.
- Anything not yet synced to git is not in `/day`. Every answer says so.
