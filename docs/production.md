# Running it long-term

The [README](../README.md) gets the watcher running. This page makes it dependable and covers what to do when
something changes.

## Before you rely on it

- [ ] **Pick Telegram or ntfy for error messages.** US carriers often block texts from Twilio numbers that aren't
  registered for A2P 10DLC, so SMS errors may never arrive.
- [ ] **Turn on Twilio auto-recharge** (Billing) with a threshold above `LOW_BALANCE` (default $3), so calls don't
  stop when credit runs out.
- [ ] **Let the call through Do Not Disturb.** iPhone: contact → Edit → Ringtone → **Emergency Bypass**.
  Android: star the contact, then allow starred contacts under Do Not Disturb.
- [ ] **Don't save the Cloudflare token on disk.** Say no when setup asks; keep it in a password manager. The
  watcher keeps running without it. You only need it for `setup`, `status`, `logs` and `remove`.
- [ ] **Check `python3 -m slotwatch status` once a week.** If Cloudflare ever stops the schedule, the watcher can't
  tell you itself.

## Deploy without prompts

Every setup prompt can come from an environment variable. Add `--yes` to accept defaults for the rest.

| Variable | Default | Meaning |
|---|---|---|
| `CLOUDFLARE_API_TOKEN` | asked | Cloudflare token |
| `CLOUDFLARE_ACCOUNT_ID` | asked if you have several | Account to deploy to |
| `TWILIO_SID`, `TWILIO_TOKEN` | asked | Twilio credentials |
| `TWILIO_FROM` | your only number | Needed only if your account has several numbers |
| `TO_NUMBER` | asked | Phone to call, like `+16505550123` |
| `VISA_TYPES` | `h-1b-regular` | Page names from checkvisaslots, comma-separated |
| `WATCH` | `all` | Posts that can ring you, like `HYDERABAD,CHENNAI VAC` |
| `REPEAT_GAP_MIN` | `10` | Minutes before the same post can ring again; `0` rings every time |
| `NOTIFY` | asked | Error messages: `telegram`, `ntfy`, `sms` or `none` |
| `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID` | asked | For `NOTIFY=telegram` |
| `NTFY_TOPIC` | random | For `NOTIFY=ntfy` |
| `LOW_BALANCE` | `3` | Message you when Twilio credit drops below this |
| `WORKER_NAME` | `h1b-slot-caller` | Worker name on Cloudflare |

```sh
CLOUDFLARE_API_TOKEN=... TWILIO_SID=AC... TWILIO_TOKEN=... TO_NUMBER=+16505550123 \
NOTIFY=telegram TELEGRAM_TOKEN=... TELEGRAM_CHAT_ID=... WATCH=HYDERABAD,CHENNAI \
python3 -m slotwatch setup --yes
```

## Update to a new version

```sh
git pull
python3 -m slotwatch setup
```

Setup offers to keep your saved answers. What the watcher has already seen carries over, so an update never calls
you about old slots.

## Rotate a secret

| Secret | Steps |
|---|---|
| Twilio Auth Token | Make a new one in the Twilio console. Run `setup`, say **no** to keeping the saved Twilio details, paste the new one |
| Telegram bot token | Send `/revoke` to @BotFather, then run `setup` and choose Telegram again |
| ntfy topic | Run `setup` and choose ntfy again; it makes a new topic |
| Cloudflare token | Create a new one and revoke the old one in the dashboard. If you saved the old one, delete `~/.config/h1b-slot-caller/cloudflare-token` |

## Troubleshooting

Start with `python3 -m slotwatch status`, then `python3 -m slotwatch logs`.

| You see | Fix |
|---|---|
| "can't read checkvisaslots ... no slot rows found" | The site changed its layout. Run `git pull` for a fix, then `setup`. If there's none yet, `parse_slots` in `slotwatch/core.py` needs updating |
| "couldn't reach your Twilio account" | Your Auth Token changed: see [Rotate a secret](#rotate-a-secret) |
| Twilio credit low | Add credit and check auto-recharge |
| Last check-in hours ago | The schedule stopped. Run `setup` to redeploy |
| Calls placed but "didn't connect" | Your phone is blocking the number: check Do Not Disturb |

## Pause or remove

- **Pause:** in the Cloudflare dashboard, open the worker → **Settings → Triggers** and delete the cron trigger.
  Run `setup` to turn it back on.
- **Remove:** `python3 -m slotwatch remove` deletes the worker, its storage, your local settings and the saved
  token. Close your Twilio account separately if you're done.
