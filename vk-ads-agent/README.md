# RAMZES ADS AI

Separate read-only reporting service for RAMZES Tattoo. It does not modify, create, pause, or launch campaigns.

## Environment variables
- `VK_ADS_CLIENT_ID`
- `VK_ADS_CLIENT_SECRET`

Set both only in the Render service's Environment settings. Never commit or send them in chat.

## Endpoints
- `/health` — service health
- `/api/status` — whether credentials are configured (does not reveal values)
- `/api/vk/check` — authenticated API connectivity check
- `/api/vk/campaigns` — read campaign list
- `/api/vk/statistics?date_from=YYYY-MM-DD&date_to=YYYY-MM-DD` — daily campaign statistics (maximum 31 days)

## Deploy
Render web service:
- Root directory: `vk-ads-agent`
- Build command: `pip install -r requirements.txt`
- Start command: `uvicorn app:app --host 0.0.0.0 --port $PORT`
- Health check: `/health`

This is the connection/reporting foundation. AI recommendations and write operations are intentionally not enabled until API access and returned data are verified.
