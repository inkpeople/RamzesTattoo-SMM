# RAMZES ADS AI

Separate VK Ads management backend for RAMZES Tattoo.

## Environment variables
- `VK_ADS_CLIENT_ID`
- `VK_ADS_CLIENT_SECRET`
- `RAMZES_AGENT_API_KEY` — long random secret used to protect draft-creation requests. Set it only in Render Environment. Never commit or send it in chat.

## Read/report endpoints
- `/health`
- `/api/status`
- `/api/vk/check`
- `/api/vk/campaigns`
- `/api/vk/packages`
- `/api/vk/statistics?date_from=YYYY-MM-DD&date_to=YYYY-MM-DD`

## Draft creation
`POST /api/drafts/campaign` requires the `X-Agent-Key` header and an explicit `confirmation: "CREATE_BLOCKED_DRAFT"` in the JSON body.

It creates:
1. A campaign with status `blocked`.
2. An ad group with status `blocked`, linked to the campaign and selected package.

The endpoint validates that the package is active and supports the selected objective. Adult-only targeting is enforced when age targeting is supplied.

Important safety limits in this release:
- No active campaign or active group is created.
- No banners/creatives are uploaded.
- No launch, pause, edit, or budget-change endpoints exist.
- If group creation fails after campaign creation, the campaign remains blocked and its ID is returned in the error.

## Deploy
Render web service:
- Root directory: `vk-ads-agent` (current service also has root-level compatibility entrypoints)
- Build command: `pip install -r requirements.txt`
- Start command: `uvicorn app:app --host 0.0.0.0 --port $PORT`
- Health check: `/health`
