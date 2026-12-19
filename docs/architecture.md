# How it works

![What you set up once, and what then runs 24/7 in your own accounts](architecture.svg)

After you clone the repo, the watcher runs in **your own** Cloudflare and Twilio accounts. There's no shared
server, and your computer is only needed for setup.

## What you set up, once

| Step | You do | Why |
|---|---|---|
| 1 | Clone the repo | The code, on your computer |
| 2 | Get a Twilio number, and a Cloudflare API token | Twilio places the calls; the token lets setup deploy to Cloudflare |
| 3 | Run `python3 -m slotwatch setup` | Checks your keys and deploys the watcher |
| 4 | Save the Twilio number as a favorite contact | The call rings through Do Not Disturb |

## What setup creates

In your Cloudflare account (free plan):

- **A Worker** named `h1b-slot-caller`: `worker.py`, `slotwatch/__init__.py` and `slotwatch/core.py`. It has no
  public URL, so it only runs on its schedule.
- **A Cron Trigger** that starts it every minute, the shortest interval Cloudflare allows.
- **A KV namespace** `h1b-slot-caller-state` that remembers what it has already seen.
- **Secrets** (Twilio and Telegram/ntfy keys) and **settings** (visa types, posts, repeat gap).

On your computer: `slotwatch.config.json` with non-secret settings. In Twilio: nothing new.

## Each run

1. If you ran `test-call` or `test-message`, do that.
2. Ask Twilio how recent calls ended. A busy, unanswered or failed call sends you a message.
3. Read each visa type's page on checkvisaslots and get every post's "last seen" time.
4. A post whose "last seen" time moved forward is a new sighting. The first run only records, so you never get
   calls about old sightings. Posts you don't watch, or that rang in the last `REPEAT_GAP_MIN` minutes, don't ring.
5. Call you once for all new posts, interviews first, read out 3 times:
   *"Visa slot alert. H 1B, Chennai consulate interview, 1 date. Open the visa portal now."*
6. Once a day, check that your Twilio login works and your credit is above `LOW_BALANCE`.

State is saved only when something changed, plus every 30 minutes, which keeps it inside the free plan's 1,000 KV
writes a day.

## When something goes wrong

| Problem | You get |
|---|---|
| The site is down, blocked or redesigned | A message after 3 failed checks in a row (about 3 minutes), every 6 hours while broken, then "working again" |
| A slot call couldn't be placed | A message right away, with the slot details |
| A call didn't connect | A message on the next run, with the slot details |
| Twilio credit low, or Twilio login broken | A message once a day |
| The worker crashed | A message at most once an hour |

With no error channel set, a site outage gets you one phone call a day instead.
