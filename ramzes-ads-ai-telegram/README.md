# RAMZES ADS AI — Telegram interface

This service is isolated from Tattoo Manager and RAMZES Content Engine. It talks to the existing `ramzes-ads-ai` backend and does not create, launch, pause, or change-budget operations.

## Render setup

- Runtime: Docker
- Docker context: `ramzes-ads-ai-telegram`
- Dockerfile path: `ramzes-ads-ai-telegram/Dockerfile`
- Region: Frankfurt
- Plan: Free for initial smoke tests
- Required environment variables:
  - `TELEGRAM_BOT_TOKEN` — set privately in Render; never paste into chat or commit it
  - `RAMZES_AGENT_API_KEY` — copy the existing backend's key privately into this service
  - `AGENT_API_URL=https://ramzes-ads-ai.onrender.com`
  - `ALLOWED_TELEGRAM_USER_IDS=347239773`

## Current scope

- Telegram `/start` and navigation menu
- Read-only status, campaign and 7-day statistics calls to the existing API
- Explicitly tells the user that photo persistence, lead attribution, competitor research and budget writes are not yet connected
- `/health` endpoint for Render checks

Photo intake is intentionally not represented as working until durable storage and VK Ads media upload are implemented and tested.
