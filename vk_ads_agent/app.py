import os
import time
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field, ConfigDict

VK_API = "https://ads.vk.com/api/v2"
app = FastAPI(
    title="RAMZES ADS AI",
    version="0.2.0",
    description="VK Ads reporting and confirmation-gated draft creation",
)
_token: str | None = None
_token_expires_at = 0.0


def credentials() -> tuple[str, str]:
    client_id = os.getenv("VK_ADS_CLIENT_ID", "").strip()
    client_secret = os.getenv("VK_ADS_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise HTTPException(503, "VK Ads API credentials are not configured on the server")
    return client_id, client_secret


def require_agent_key(value: str | None) -> None:
    expected = os.getenv("RAMZES_AGENT_API_KEY", "").strip()
    if not expected:
        raise HTTPException(503, "RAMZES_AGENT_API_KEY is not configured; write endpoints are locked")
    if not value or value != expected:
        raise HTTPException(401, "Invalid agent API key")


async def access_token() -> str:
    global _token, _token_expires_at
    if _token and time.time() < _token_expires_at - 120:
        return _token
    client_id, client_secret = credentials()
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.post(
            f"{VK_API}/oauth2/token.json",
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
            },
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


async def vk_request(method: str, path: str, payload: dict[str, Any] | None = None,
                     params: dict[str, Any] | None = None) -> Any:
    token = await access_token()
    async with httpx.AsyncClient(timeout=35) as client:
        response = await client.request(
            method,
            f"{VK_API}/{path.lstrip('/')}",
            params=params or {},
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
        )
    if response.is_error:
        # Keep VK's validation details, but never expose credentials.
        raise HTTPException(502, f"VK API {method} {path} returned {response.status_code}: {response.text[:1200]}")
    if not response.content:
        return {"ok": True}
    try:
        return response.json()
    except ValueError:
        return {"raw_response": response.text[:1000]}


async def vk_get(path: str, params: dict[str, Any] | None = None) -> Any:
    return await vk_request("GET", path, params=params)


class DraftCampaignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=3, max_length=120)
    package_id: int = Field(gt=0)
    objective: str = Field(min_length=2, max_length=60)
    daily_budget: Decimal = Field(gt=0, le=Decimal("1000000"))
    group_name: str = Field(min_length=3, max_length=120)
    targetings: dict[str, Any]
    # The caller must echo the exact confirmation phrase after showing a full preview.
    confirmation: str


@app.get("/")
async def root():
    return {"service": "RAMZES ADS AI", "status": "online", "mode": "read-only-plus-drafts"}


@app.get("/health")
async def health():
    return {"ok": True, "service": "ramzes-ads-ai"}


@app.get("/api/vk/check")
async def check_connection():
    data = await vk_get("ad_plans.json", {"limit": 1})
    return {"connected": True, "campaigns_response_received": isinstance(data, (dict, list))}


@app.get("/api/vk/campaigns")
async def campaigns():
    return await vk_get("ad_plans.json")


@app.get("/api/vk/packages")
async def packages():
    """List account-available package options; a package is required for every ad group."""
    return await vk_get("packages.json")


@app.get("/api/vk/statistics")
async def statistics(
    date_from: date = Query(default_factory=lambda: date.today() - timedelta(days=7)),
    date_to: date = Query(default_factory=date.today),
):
    if date_to < date_from:
        raise HTTPException(400, "date_to must be on or after date_from")
    if (date_to - date_from).days > 31:
        raise HTTPException(400, "Maximum date range is 31 days in this initial release")
    return await vk_get("statistics/ad_plans/day.json", {
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
    })


@app.post("/api/drafts/campaign")
async def create_campaign_draft(
    request: DraftCampaignRequest,
    x_agent_key: str | None = Header(default=None, alias="X-Agent-Key"),
):
    """
    Creates a BLOCKED campaign and a BLOCKED ad group only.
    No banner is created, and no launch/activation endpoint exists in this release.
    """
    require_agent_key(x_agent_key)
    if request.confirmation != "CREATE_BLOCKED_DRAFT":
        raise HTTPException(
            400,
            "Explicit confirmation required: show the complete preview, then send confirmation='CREATE_BLOCKED_DRAFT'",
        )

    # Validate selected package and objective against the live account package list.
    package_data = await vk_get("packages.json")
    package_items = package_data.get("items", []) if isinstance(package_data, dict) else []
    package = next((p for p in package_items if int(p.get("id", -1)) == request.package_id), None)
    if not package or package.get("status") != "active":
        raise HTTPException(400, "Selected package is not available/active for this VK Ads account")
    allowed_objectives = package.get("objective") or []
    if request.objective not in allowed_objectives:
        raise HTTPException(400, f"Objective is not supported by package {request.package_id}; allowed: {allowed_objectives}")

    if not request.targetings:
        raise HTTPException(400, "At least one targeting setting must be supplied")
    if "age" in request.targetings:
        age = request.targetings["age"]
        age_list = age.get("age_list", []) if isinstance(age, dict) else []
        if age_list and min(age_list) < 18:
            raise HTTPException(400, "RAMZES Tattoo targeting is restricted to adults (18+)")

    campaign_payload = {
        "name": request.name,
        "status": "blocked",
        "objective": request.objective,
        "ad_groups": [],
    }
    campaign = await vk_request("POST", "ad_plans.json", campaign_payload)
    campaign_id = campaign.get("id") if isinstance(campaign, dict) else None
    if not campaign_id:
        raise HTTPException(502, f"VK did not return a campaign id; response: {campaign}")

    group_payload = {
        "name": request.group_name,
        "status": "blocked",
        "ad_plan_id": campaign_id,
        "package_id": request.package_id,
        "objective": request.objective,
        "budget_limit_day": str(request.daily_budget),
        "targetings": request.targetings,
    }
    try:
        group = await vk_request("POST", "ad_groups.json", group_payload)
    except HTTPException as exc:
        # Campaign is still BLOCKED. Report its ID so it can be inspected/removed manually if needed.
        raise HTTPException(
            502,
            f"Blocked campaign {campaign_id} was created, but blocked ad group creation failed. "
            f"No ads can run from this incomplete draft. Details: {exc.detail}",
        ) from exc

    return {
        "created": True,
        "mode": "blocked_draft_only",
        "campaign": {"id": campaign_id, "status": "blocked", "name": request.name},
        "ad_group": {
            "id": group.get("id") if isinstance(group, dict) else None,
            "status": "blocked",
            "name": request.group_name,
            "daily_budget": str(request.daily_budget),
            "package_id": request.package_id,
            "objective": request.objective,
            "targetings": request.targetings,
        },
        "launch_performed": False,
        "banner_created": False,
        "next_step": "Review draft in VK Ads. Launch is not implemented and requires a separate explicit confirmation flow.",
    }


@app.get("/api/status")
async def status():
    configured = bool(os.getenv("VK_ADS_CLIENT_ID")) and bool(os.getenv("VK_ADS_CLIENT_SECRET"))
    agent_key_configured = bool(os.getenv("RAMZES_AGENT_API_KEY"))
    return {
        "configured": configured,
        "mode": "read-only-plus-drafts",
        "write_operations_enabled": agent_key_configured,
        "draft_creation_enabled": agent_key_configured,
        "launch_operations_enabled": False,
        "budget_change_operations_enabled": False,
    }
