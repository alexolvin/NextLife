# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows a calendar scheme inspired by [Semantic Versioning](https://semver.org/):
`YYYY.MM.PATCH`, where `YYYY` is the year, `MM` is the month, and `PATCH` is the
monthly revision — it increments on each change and resets to `0` when the month
rolls over.

## [2026.12.0] - 2026-12-03

Current public release of NextLife — an open recommerce management platform and
OpenClaw skill for multi-marketplace inventory selling, listing management,
customer communication, and deal tracking.

### Added

- **Stock & inventory** — manage physical items, pricing research, descriptions,
  defects, and a shipping constructor in a single non-linear workflow.
- **Multi-marketplace listings** — automated listing preparation, cross-platform
  category and translation localization, approval gates, and background
  publishing with closed-loop marketplace verification.
- **Unified customer messages** — grouped buyer dialogs, LLM-powered reply
  suggestions, and calendar scheduling integration (Notion API).
- **Buy & kit analysis** — automated candidate search and component kit
  evaluation to discover profitable resale opportunities.
- **Action dashboard** — a prioritized task queue surfacing unread messages,
  pending dispatches, payment confirmations, and expired listings.
- **Background worker & resilience** — asynchronous job processing with a
  transparent task drawer, an error-recovery catalog, and structured batch
  reports.
- **REST & OpenClaw API** — a full JSON API and OpenClaw gateway (`/api/oc/*`)
  for autonomous agent operation.
- **Photo media pipeline** — original/variant storage, AI-assisted editing, and
  quality checks for listing photos.

See [README.md](README.md) for setup and usage, and [README.ru.md](README.ru.md)
for the Russian documentation.