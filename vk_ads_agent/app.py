import os
import time
from datetime import date, timedelta
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

VK_API = "https://ads.vk.com/api/v2"
app = FastAPI(title="RAMZES ADS AI", version="0.1.0", description="Read-only VK Ads reporting API")
_token: str | None = None
_token_expires_at = 0.0

def credentials() -> tuple[str, str]:
    client_id = os.getenv("VK_ADS_CLIENT_ID", "").strip()
    client_secret = os.getenv("VK_ADS_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise HTTPException(503, "VK Ads API credentials are not configured on the server")
    return client_id, client_secret

async def access_token() -> str:
    global _token, _token_expires_at
    if _token and time.time() < _token_expires_at - 120:
        return _token
    client_id, client_secret = credentials()
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.post(
            f"{VK_API}/oauth2/token.json",
            data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if response.is_error:
        raise HTTPException(502, f"VK OAuth failed ({response.status_code}): {response.text[:500]}")
    data = response.json()
    token = data.get("access_token")
    if not token:
        raise HTTPException(502, "VK OAuth response did not contain access_token")
    _token = token
    _token_expires_at = time.time() + int(data.get("expires_in", 86400))
    return _token

async def vk_get(path: str, params: dict[str, Any] | None = None) -> Any:
    token = await access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(
            f"{VK_API}/{path.lstrip('/')}",
            params=params or {},
            headers={"Authorization": f"Bearer {token}"},
        )
    if response.is_error:
        raise HTTPException(502, f"VK API returned {response.status_code}: {response.text[:700]}")
    return response.json()

@app.get("/")
async def root():
    return {"service": "RAMZES ADS AI", "status": "online", "mode": "read-only"}

@app.get("/health")
async def health():
    return {"ok": True, "service": "ramzes-ads-ai"}

@app.get("/api/vk/check")
async def check_connection():
    # A lightweight authenticated request; returns only account metadata exposed by VK.
    data = await vk_get("ad_plans.json")
    return {"connected": True, "campaigns_response_received": isinstance(data, (dict, list))}

@app.get("/api/vk/campaigns")
async def campaigns():
    return await vk_get("ad_plans.json")

@app.get("/api/vk/statistics")
async def statistics(
    date_from: date = Query(default_factory=lambda: date.today() - timedelta(days=7)),
    date_to: date = Query(default_factory=date.today),
):
    if date_to < date_from:
        raise HTTPException(400, "date_to must be on or after date_from")
    # Keep the first release read-only and restrict the requested window.
    if (date_to - date_from).days > 31:
        raise HTTPException(400, "Maximum date range is 31 days in this initial release")
    return await vk_get("statistics/ad_plans/day.json", {
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
    })

@app.get("/api/status")
async def status():
    configured = bool(os.getenv("VK_ADS_CLIENT_ID")) and bool(os.getenv("VK_ADS_CLIENT_SECRET"))
    return {"configured": configured, "mode": "read-only", "write_operations_enabled": False}
