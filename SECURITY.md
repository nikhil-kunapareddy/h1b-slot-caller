# Security policy

## Reporting a problem

Report security problems privately through GitHub:
**Security → Report a vulnerability** on this repository. Don't open a public issue.

Expect a reply within 7 days. Only the latest version on `main` gets fixes.

Never paste a Cloudflare token, Twilio Auth Token, Telegram bot token or ntfy topic into an issue, pull request or
log you share. If you did, rotate it straight away (see [docs/production.md](docs/production.md#rotate-a-secret)).

## How secrets are handled

| Secret | Where it lives | Where it never goes |
|---|---|---|
| Twilio Account SID and Auth Token | Cloudflare Worker secrets, sent over HTTPS during deploy | Your disk, the repo, logs |
| Telegram bot token, ntfy topic | Cloudflare Worker secrets | Your disk, the repo, logs |
| Cloudflare API token | `$CLOUDFLARE_API_TOKEN`, or `~/.config/h1b-slot-caller/cloudflare-token` (mode 600) only if you say yes in setup | The repo, the deployed worker |
| Phone numbers, account ID, settings | `slotwatch.config.json` (gitignored) and Worker variables | The repo |

Other safeguards:

- The worker has no public URL (`workers.dev` is turned off), so it can't be called from the internet. It only
  runs on its schedule.
- Deploy errors are printed with secret values replaced by `***`.
- Text from logs is shown escaped in `python3 -m slotwatch logs`, so a crafted log line can't run terminal commands.
- No third-party packages run anywhere: the CLI and the worker use only the Python standard library.

## Scope

The watcher reads public pages on checkvisaslots.com and never logs in to it, the US visa portal or any other
account of yours. It can't book or change appointments.
