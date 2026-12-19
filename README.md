# H-1B slot caller

[![CI](https://github.com/nikhil-kunapareddy/h1b-slot-caller/actions/workflows/ci.yml/badge.svg)](https://github.com/nikhil-kunapareddy/h1b-slot-caller/actions/workflows/ci.yml)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776AB)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Calls your phone within a minute when [checkvisaslots.com](https://checkvisaslots.com/latest-us-visa-availability/h-1b-regular/)
reports a new US visa appointment slot. It runs 24/7 in your own free Cloudflare account, so your computer can be
off. H-1B by default; any visa type on that site works.

![What you set up, and what runs 24/7](docs/architecture.svg)

## What you need

- **Python 3.9+ and git.** Check with `python3 --version`.
- **A Twilio account with a phone number.** Twilio's free trial calls from a shared number the watcher can't use,
  so upgrade (about $20 of credit) and buy a US number.
- **A free Cloudflare account.**

## Start (about 15 minutes)

1. **Get the code**

   ```sh
   git clone https://github.com/nikhil-kunapareddy/h1b-slot-caller.git
   cd h1b-slot-caller
   ```

2. **Get a Twilio number.** In the [Twilio console](https://console.twilio.com), click **Upgrade**, then go to
   **Communications → Phone numbers & senders → Set up a new phone number** and buy a US number with voice.
   Your **Account SID** and **Auth Token** are on the console home page under **API keys & auth tokens**.

3. **Make a Cloudflare token.** Open [API Tokens](https://dash.cloudflare.com/profile/api-tokens), click
   **Create Token**, and pick the **Edit Cloudflare Workers** template.

4. **Run setup**

   ```sh
   python3 -m slotwatch setup
   ```

   Paste your keys, then pick the visa type and the consulates you can travel to. Setup checks each answer,
   deploys the watcher, and rings your phone once to prove it works.

5. **Let it ring at night.** Save the Twilio number as a contact and let it through Do Not Disturb
   (iPhone: contact → Edit → Ringtone → **Emergency Bypass**).

Done. The watcher now checks every minute and calls you when a slot is reported.

## Commands

| Command | Does |
|---|---|
| `python3 -m slotwatch setup` | Deploy, or change any setting |
| `python3 -m slotwatch status` | Is it running, last alert, last error |
| `python3 -m slotwatch test-call` | Ring your phone once |
| `python3 -m slotwatch test-message` | Send one test error message |
| `python3 -m slotwatch logs` | Watch it live |
| `python3 -m slotwatch remove` | Stop and delete everything |

## Good to know

- **Sightings are crowdsourced.** A call means someone saw the slot within the last minute or so. Book fast.
- **Problems reach you too.** If the site can't be read or a call fails, you get a message on Telegram, ntfy or SMS
  (you pick in setup).
- **Cost:** Cloudflare is free. Twilio is about $1 to $2 a month for the number, plus a few cents per call.
- **Your keys stay yours.** They're stored as secrets in your Cloudflare account and never written to disk.

## More

- [How it works](docs/architecture.md)
- [Running it long-term](docs/production.md): updates, troubleshooting, deploying without prompts
- [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md)

MIT licensed. Not affiliated with checkvisaslots or the US government.
