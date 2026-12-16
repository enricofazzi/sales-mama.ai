# ADR-0011: Telegram rep companion (read-only, internal)

- **Status:** proposed (2026-11-27). Demo on synthetic data only. Before real staff or account data: manager decision on the host and on Telegram/BYOD, DPO sign-off (below), and a 2-week pilot with 2 SG reps.
- **Context:** Reps want to know "is there something I need to act on today?" from their phone, between meetings, without opening Claude Code. Telegram's Bot API works by long polling (no public URL, no server to expose). The official Claude Code Telegram channel plugin was rejected: it relays every permission prompt to the chat with an Allow button that works without showing the command, so `send.py --send` could be approved from a phone that saw only "Permission: Bash" (against ADR-0007). A Telegram bot also cannot start a chat with a stranger, and Singapore's Spam Control Act covers bulk commercial instant messages, so Telegram is not a customer channel here.
- **Decision:**
  - **Scope.** An optional, internal, deterministic companion: `/day`, `/help`, and one counts-only digest on Singapore weekday mornings. No customer messages, approvals, sends, writes, forwarding or media. No model behind the bot.
  - **Two processes.**
    - **Publisher.** `scripts/rep_digest.py`, run on a clone every 5–15 minutes, writes one allowlisted JSON snapshot per person to a folder outside the repo.
    - **Bot.** `integrations/telegram/bot.py` is the single poller for the token. It reads only those snapshots, its allowlist and its own state. It has no clone, git credential, shell, send credential or model. A compromised bot exposes counts and company names for the paired people, not the CRM.
  - **Data.**
    - A snapshot carries counts, the next appointment's time and status, when the repo was checked, and at most three company display names per list.
    - Only people in the manager's pilot roster (`knowledge/telegram.yaml` `pilot:`) get a snapshot, and only for their accounts in a market listed in `markets.yaml` `live`. Snapshots of anyone who leaves the roster are deleted.
    - Names appear only with `--names`, only after the DPO agrees, and only for accounts the manager listed under `names:` in the same file. Any other account is counted but not named, so a sole proprietor's own name never leaves by accident.
    - It never carries contact names, emails, phone numbers, locations, draft or reply text, or account slugs. `integrations/telegram/schema.py` rejects anything else, both before writing and before rendering, and reports fixed codes rather than echoing the content.
    - The proactive digest is counts only.
    - The publisher stops if `git pull` fails, and writes only from a checkout that is clean (untracked files count as changes) and exactly at its upstream. Snapshots older than 15 minutes are not shown; the bot says "data temporarily unavailable" instead.
    - An appointment history that is out of order (two clones merged with `merge=union`) is flagged, and those meetings are not counted.
  - **Access.**
    - Private chats only, by numeric sender ID. Groups, channels, bots, forwards and media are ignored or refused.
    - Pairing is in person: the rep sends `/start`, the bot shows their numeric ID, and the manager, looking at the phone, runs `connect.py telegram allow <rep> <id>`.
    - The allowlist and the `PAUSED` flag file are re-read before every send and every retry. A revoked, paused or rebound chat never receives an answer built for someone else, and an ID can be reused only after a revoke.
    - Forwarded messages are refused before any command is read, so a forwarded `/resume` does nothing.
    - A pause set on the manager's computer can be lifted only there. A `/pause` from the manager's phone can be lifted by a `/resume` sent after it.
    - Every answer carries the expiry of its snapshot, and nothing is delivered after it, not even after a 429 wait.
    - One poller per token, enforced by an OS-held lock that a crash releases. Network failures back off; a rejected token stops the bot with a fixed message.
    - Token, pairings and state live in `~/.config/sales-mama/` (mode 600), never in the repo. guard and lint block Telegram tokens and `telegram*.json`, and `integrations/` is a protected directory.
  - **Amendments.**
    - **ADR-0002:** off-repo companion state (allowlist, offset, digest keys, snapshots) is allowed. Git stays authoritative for every sales record.
    - **ADR-0004:** the companion uses the vendor's Bot API by outbound polling, with no MCP server.
    - **ADR-0006:** the console is untouched and out of this path.
    - **ADR-0007 and AGENTS rule 1** need one sentence each, proposed for the manager to add: "Internal, deterministic companion notifications to paired staff are not customer messages; nothing from Telegram can approve or send."
- **Consequences:**
  - Reps see their day on the phone, but only what has been synced. Every answer says so and sends them to `/mama-day` to act.
  - The manager owns enrollment, revocation, the kill switch and the host.
  - One more vendor (Telegram) handles staff data. Telegram keeps cloud chats on its servers, they are not end-to-end encrypted, and there is no developer DPA.
- **DPO must confirm before real data:**
  1. The transfer basis and retention for staff Telegram IDs and chat contents.
  2. Whether company display names and meeting times may appear in `/day`.
  3. Staff notice and BYOD rules.
  4. Offboarding: revoke, and delete the chat if needed.
  5. Sign-off: name, role and date. Then set the status to `accepted`.
