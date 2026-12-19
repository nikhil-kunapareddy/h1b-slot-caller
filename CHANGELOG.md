# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- Checks every minute instead of every 2 minutes. Existing deployments switch when you run
  `python3 -m slotwatch setup` again.
- Setup's Twilio hints point to the new Twilio console.

### Removed

- The Node.js version (`cli.mjs`, `src/worker.js`, wrangler and npm files). The project is Python only.

### Added

- CI (lint and tests on Python 3.9 to 3.13, plus a daily check against the live site), docs with an architecture
  diagram, MIT license, contributing guide and security policy.

## [2.0.0] - 2026-12-07

### Changed

- Rewritten in Python, standard library only. The watcher runs as a Cloudflare Python Worker, and the CLI talks to
  the Cloudflare API directly.
