import asyncio
import os
import time
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field, ConfigDict

VK_API = "https://ads.vk.com/api/v2"
app = FastAPI(
    title="RAMZES ADS AI",
    version="0.3.0",
    description="VK Ads campaign, group, banner and statistics reporting; confirmation-gated drafts only",
)
_token: str | None = None
_refresh_token: str | None = None
_token_expires_at = 0.0
_token_lock = asyncio.Lock()
_vk_api_lock = asyncio.Lock()
_vk_next_request_at = 0.0
_history_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_HISTORY_CACHE_TTL = 15 * 60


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


def authenticated_agent(x_agent_key: str | None = Header(default=None, alias="X-Agent-Key")) -> None:
    require_agent_key(x_agent_key)


async def access_token() -> str:
    global _token, _refresh_token, _token_expires_at
    if _token and time.time() < _token_expires_at - 120:
        return _token
    async with _token_lock:
        if _token and time.time() < _token_expires_at - 120:
            return _token
        client_id, client_secret = credentials()
        async with httpx.AsyncClient(timeout=25) as client:
            # Refresh an existing token instead of minting another token instance.
            if _refresh_token:
                response = await client.post(
                    f"{VK_API}/oauth2/token.json",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": _refresh_token,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            else:
                response = await client.post(
                    f"{VK_API}/oauth2/token.json",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            if response.is_error and _refresh_token:
                # A rejected refresh token may be stale/revoked; fall back to one new grant.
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
        _refresh_token = data.get("refresh_token") or _refresh_token
        _token_expires_at = time.time() + int(data.get("expires_in", 86400))
        return _token


async def vk_request(method: str, path: str, payload: dict[str, Any] | None = None,
                     params: dict[str, Any] | None = None, api_version: str = "v2") -> Any:
    global _vk_next_request_at
    token = await access_token()
    # VK rate limits apply across concurrent handlers. Serialize all API calls
    # in this worker and leave a conservative gap between requests.
    async with _vk_api_lock:
        response = None
        async with httpx.AsyncClient(timeout=35) as client:
            for attempt in range(3):
                wait_for_slot = _vk_next_request_at - time.monotonic()
                if wait_for_slot > 0:
                    await asyncio.sleep(wait_for_slot)
                response = await client.request(
                    method,
                    f"https://ads.vk.com/api/{api_version}/{path.lstrip('/')}",
                    params=params or {},
                    json=payload,
                    headers={"Authorization": f"Bearer {token}"},
                )
                _vk_next_request_at = time.monotonic() + 1.25
                if response.status_code != 429:
                    break
                if attempt < 2:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = max(1.0, float(retry_after)) if retry_after else 4.0 * (2 ** attempt)
                    except ValueError:
                        delay = 4.0 * (2 ** attempt)
                    await asyncio.sleep(min(delay, 30.0))
    if response is None:
        raise HTTPException(502, "VK API request did not return a response")
    if response.status_code == 429:
        raise HTTPException(429, f"VK Ads временно ограничил частоту запросов. Повторите попытку позже. Детали: {response.text[:500]}")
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


async def vk_v1_get(path: str, params: dict[str, Any] | None = None) -> Any:
    """Read VK Ads API v1 resources using the same OAuth token and rate limiter."""
    return await vk_request("GET", path, params=params, api_version="v1")


def response_items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return [item for item in data["items"] if isinstance(item, dict)]
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


async def collect_items(path: str, params: dict[str, Any] | None = None, cap: int = 1000) -> tuple[list[dict[str, Any]], bool]:
    """Read paginated VK collections with a hard cap to protect API limits."""
    base = dict(params or {})
    limit = min(int(base.pop("limit", 100)), 100)
    offset = int(base.pop("offset", 0))
    items: list[dict[str, Any]] = []
    truncated = False
    while len(items) < cap:
        page_size = min(limit, cap - len(items))
        data = await vk_get(path, {**base, "limit": page_size, "offset": offset})
        page = response_items(data)
        items.extend(page)
        count = data.get("count") if isinstance(data, dict) else None
        offset += len(page)
        if len(page) < page_size or (isinstance(count, int) and offset >= count):
            break
    else:
        truncated = True
    return items, truncated


async def fetch_details(path: str, items: list[dict[str, Any]], id_key: str = "id", cap: int = 50) -> list[dict[str, Any]]:
    """Fetch full read-only details for a bounded set of collection items."""
    selected = items[:cap]
    semaphore = asyncio.Semaphore(8)

    async def one(item: dict[str, Any]):
        object_id = item.get(id_key)
        if not object_id:
            return item
        async with semaphore:
            try:
                detail = await vk_get(f"{path}/{int(object_id)}.json")
                # Merge detail over the list record: detail endpoints can return a
                # sparse object and must not erase fields already requested in the list.
                return {**item, **detail} if isinstance(detail, dict) else item
            except HTTPException as exc:
                # Keep the list record and expose a non-secret detail-read warning.
                return {**item, "detail_error": str(exc.detail)[:300]}

    return await asyncio.gather(*(one(item) for item in selected))


class DraftCampaignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=3, max_length=120)
    package_id: int = Field(gt=0)
    objective: str = Field(min_length=2, max_length=60)
    daily_budget: Decimal = Field(gt=0, le=Decimal("1000000"))
    group_name: str = Field(min_length=3, max_length=120)
    targetings: dict[str, Any]
    confirmation: str


@app.get("/")
async def root():
    return {"service": "RAMZES ADS AI", "status": "online", "mode": "read-only-plus-drafts"}


@app.get("/health")
async def health():
    return {"ok": True, "service": "ramzes-ads-ai"}


@app.get("/api/vk/check", dependencies=[Depends(authenticated_agent)])
async def check_connection():
    data = await vk_get("ad_plans.json", {"limit": 1})
    return {"connected": True, "campaigns_response_received": isinstance(data, (dict, list))}


@app.get("/api/vk/campaigns", dependencies=[Depends(authenticated_agent)])
async def campaigns(
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    # Keep the campaign list request minimal for compatibility with VK Ads.
    # Extended fields are requested only on the campaign detail endpoint.
    return await vk_get("ad_plans.json", {
        "limit": limit,
        "offset": offset,
        "sorting": "-id",
    })


@app.get("/api/vk/campaigns/{campaign_id}", dependencies=[Depends(authenticated_agent)])
async def campaign_detail(campaign_id: int):
    if campaign_id <= 0:
        raise HTTPException(400, "campaign_id must be positive")
    campaign = await vk_get(f"ad_plans/{campaign_id}.json", {
        "fields": "id,name,status,vkads_status,date_start,date_end,budget_limit_day,budget_limit",
    })
    if not isinstance(campaign, dict):
        raise HTTPException(502, "VK returned an unexpected campaign detail response")

    # Query groups directly by their parent campaign. VK maps this to
    # _ad_plan_id__in and returns the requested status/metadata fields.
    groups, groups_truncated = await collect_items(
        "ad_groups.json",
        {
            "_ad_plan_id__in": campaign_id,
            "fields": "id,name,status,ad_plan_id,package_id,issues,targetings,budget_limit_day,budget_limit,date_start,date_end",
            "limit": 50,
        },
        cap=1000,
    )
    group_details = await fetch_details("ad_groups", groups, cap=50)

    # Banners belong to ad groups. Fetch by the actual group IDs and explicitly
    # request creative/moderation/delivery fields (the default response is sparse).
    group_ids = [str(g["id"]) for g in groups if g.get("id")]
    banners: list[dict[str, Any]] = []
    if group_ids:
        banners, _ = await collect_items(
            "banners.json",
            {
                "_ad_group_id__in": ",".join(group_ids),
                "fields": "id,name,status,ad_group_id,content,textblocks,urls,moderation_status,delivery,issues",
                "limit": 50,
            },
            cap=1000,
        )
    banner_details = await fetch_details("banners", banners, cap=50)

    return {
        "campaign": campaign,
        "ad_groups": group_details,
        "banners": banner_details,
        "limits": {
            "groups_truncated": groups_truncated,
            "groups_returned": len(group_details),
            "banners_truncated": len(banners) > 50,
            "banners_returned": len(banner_details),
        },
    }


@app.get("/api/vk/ad-groups", dependencies=[Depends(authenticated_agent)])
async def ad_groups(
    campaign_id: int | None = Query(default=None, gt=0),
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    if campaign_id is None:
        return await vk_get("ad_groups.json", {
            "limit": limit,
            "offset": offset,
            "fields": "id,name,status,ad_plan_id,package_id,delivery,issues,targetings,budget_limit_day,budget_limit,date_start,date_end",
        })
    items, truncated = await collect_items(
        "ad_groups.json",
        {"fields": "id,name,status,ad_plan_id,package_id,delivery,issues,targetings,budget_limit_day,budget_limit,date_start,date_end"},
        cap=2000,
    )
    matched = [item for item in items if str(item.get("ad_plan_id")) == str(campaign_id)]
    return {
        "count": len(matched),
        "offset": offset,
        "items": matched[offset:offset + limit],
        "truncated": truncated,
    }


@app.get("/api/vk/banners", dependencies=[Depends(authenticated_agent)])
async def banners(
    campaign_id: int | None = Query(default=None, gt=0),
    ad_group_id: int | None = Query(default=None, gt=0),
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    if campaign_id is not None:
        data = await vk_get("banners.json", {"_campaign_id": campaign_id, "limit": limit, "offset": offset})
        return data
    items, truncated = await collect_items("banners.json", cap=2000)
    if ad_group_id is not None:
        items = [item for item in items if str(item.get("ad_group_id")) == str(ad_group_id)]
    return {
        "count": len(items),
        "offset": offset,
        "items": items[offset:offset + limit],
        "truncated": truncated,
    }


@app.get("/api/vk/packages", dependencies=[Depends(authenticated_agent)])
async def packages():
    """List account-available package options; a package is required for every ad group."""
    return await vk_get("packages.json")



def community_credentials() -> tuple[str, int]:
    token = os.getenv("VK_COMMUNITY_ACCESS_TOKEN", "").strip()
    group_id = int(os.getenv("VK_COMMUNITY_ID", "165526060"))
    if not token:
        raise HTTPException(503, "VK_COMMUNITY_ACCESS_TOKEN is not configured; community messages are not connected")
    if group_id != 165526060:
        raise HTTPException(400, "VK_COMMUNITY_ID does not match the RAMZES community")
    return token, group_id


async def vk_community_get(method: str, params: dict[str, Any] | None = None) -> Any:
    """Read-only VK community API request; separate token from VK Ads OAuth."""
    token, group_id = community_credentials()
    request_params = {"access_token": token, "v": "5.199", "group_id": group_id, **(params or {})}
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.get(f"https://api.vk.com/method/{method}", params=request_params)
    if response.is_error:
        raise HTTPException(502, f"VK Community API HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise HTTPException(502, "VK Community API returned invalid JSON") from exc
    if isinstance(payload, dict) and payload.get("error"):
        error = payload["error"]
        code = error.get("error_code", "unknown") if isinstance(error, dict) else "unknown"
        message = error.get("error_msg", "VK API error") if isinstance(error, dict) else "VK API error"
        raise HTTPException(502, f"VK Community API error {code}: {str(message)[:250]}")
    if not isinstance(payload, dict) or not isinstance(payload.get("response"), dict):
        raise HTTPException(502, "VK Community API returned an unexpected response")
    return payload["response"]


@app.get("/api/vk/community/status", dependencies=[Depends(authenticated_agent)])
async def community_status():
    if not os.getenv("VK_COMMUNITY_ACCESS_TOKEN", "").strip():
        return {"configured": False, "connected": False, "community_id": 165526060, "mode": "read-only"}
    try:
        data = await vk_community_get("messages.getConversations", {"count": 1, "filter": "all"})
        return {"configured": True, "connected": True, "community_id": 165526060, "mode": "read-only", "sample_count": len(data.get("items") or [])}
    except HTTPException as exc:
        return {"configured": True, "connected": False, "community_id": 165526060, "mode": "read-only", "error": str(exc.detail)[:350]}


@app.get("/api/vk/community/conversations", dependencies=[Depends(authenticated_agent)])
async def community_conversations(
    filter: str = Query(default="unanswered", pattern="^(all|unanswered|unread|important)$"),
    count: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
):
    """Read-only inbox listing; never sends or marks messages read."""
    data = await vk_community_get("messages.getConversations", {"count": count, "offset": offset, "filter": filter, "extended": 1})
    return {
        "count": data.get("count", 0), "unread_count": data.get("unread_count", 0),
        "items": data.get("items") or [], "profiles": data.get("profiles") or [],
        "groups": data.get("groups") or [], "filter": filter,
        "community_id": 165526060, "read_only": True,
    }


@app.get("/api/vk/community/history-batch", dependencies=[Depends(authenticated_agent)])
async def community_history_batch(peer_ids: str = Query(..., min_length=1, max_length=4000)):
    """Read recent message history for up to 50 community conversations; never marks messages read."""
    raw_ids = [value.strip() for value in peer_ids.split(",") if value.strip()]
    if not raw_ids or len(raw_ids) > 50:
        raise HTTPException(400, "peer_ids must contain between 1 and 50 IDs")
    if any(not value.lstrip("-").isdigit() for value in raw_ids):
        raise HTTPException(400, "peer_ids must be numeric")
    results = {}
    for index, value in enumerate(dict.fromkeys(raw_ids)):
        peer_id = int(value)
        try:
            history = await vk_community_get("messages.getHistory", {
                "peer_id": peer_id, "count": 30, "rev": 0, "extended": 1,
            })
            results[str(peer_id)] = {
                "count": history.get("count", 0),
                "items": history.get("items") or [],
                "profiles": history.get("profiles") or [],
            }
        except HTTPException as exc:
            results[str(peer_id)] = {"error": str(exc.detail)[:250], "items": []}
        if index < len(raw_ids) - 1:
            await asyncio.sleep(0.35)
    return {"items": results, "read_only": True, "history_limit_per_dialog": 30}


@app.get("/api/vk/lead-forms", dependencies=[Depends(authenticated_agent)])
async def lead_forms(
    limit: int = Query(default=50, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
):
    """Read VK Ads lead forms. No forms are created or changed by this endpoint."""
    return await vk_v1_get("lead_ads/lead_forms.json", {
        "limit": limit,
        "offset": offset,
        "sorting": "-id",
        "get_active_form_ad_plans": 1,
    })


@app.get("/api/vk/leads", dependencies=[Depends(authenticated_agent)])
async def lead_ads_leads(
    limit: int = Query(default=50, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    form_id: int | None = Query(default=None, gt=0),
    campaign_id: int | None = Query(default=None, gt=0),
    created_from: str | None = Query(default=None, max_length=19),
    created_to: str | None = Query(default=None, max_length=19),
):
    """Read lead-form submissions with campaign attribution from VK Ads."""
    params: dict[str, Any] = {"limit": limit, "offset": offset, "sorting": "-created_at"}
    if form_id is not None:
        params["_form_ids__in"] = str(form_id)
    if campaign_id is not None:
        params["_ad_plan_ids__in"] = str(campaign_id)
    for name, value, operator in (
        ("created_from", created_from, "gte"),
        ("created_to", created_to, "lte"),
    ):
        if value:
            try:
                from datetime import datetime
                datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
            except ValueError as exc:
                raise HTTPException(400, f"{name} must use YYYY-MM-DD HH:MM:SS") from exc
            params[f"_created_at__{operator}"] = value
    return await vk_v1_get("lead_ads/leads.json", params)


@app.get("/api/vk/statistics", dependencies=[Depends(authenticated_agent)])
async def statistics(
    date_from: date = Query(default_factory=lambda: date.today() - timedelta(days=7)),
    date_to: date = Query(default_factory=date.today),
    level: str = Query(default="ad_plans", pattern="^(ad_plans|ad_groups|banners)$"),
    ids: str | None = Query(default=None, max_length=2000),
):
    if date_to < date_from:
        raise HTTPException(400, "date_to must be on or after date_from")
    if (date_to - date_from).days > 31:
        raise HTTPException(400, "Maximum date range is 31 days in this initial release")
    params: dict[str, Any] = {
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
    }
    if ids:
        id_values = [value.strip() for value in ids.split(",") if value.strip()]
        if not id_values or len(id_values) > 100 or any(not value.isdigit() or int(value) <= 0 for value in id_values):
            raise HTTPException(400, "ids must be a comma-separated list of up to 100 positive numeric IDs")
        params["id"] = ",".join(id_values)
    return await vk_get(f"statistics/{level}/day.json", params)



@app.get("/api/vk/statistics/history", dependencies=[Depends(authenticated_agent)])
async def historical_statistics(date_to: date = Query(default_factory=date.today)):
    """Read cached historical daily statistics for every campaign, chunked to VK's 31-day limit."""
    cache_key = date_to.isoformat()
    cached = _history_cache.get(cache_key)
    if cached and time.time() - cached[0] < _HISTORY_CACHE_TTL:
        return {**cached[1], "cached": True}

    campaigns_data = await vk_get("ad_plans.json", {"limit": 100, "offset": 0, "sorting": "-id"})
    campaign_items = response_items(campaigns_data)
    if not campaign_items:
        result = {"campaigns": [], "date_from": None, "date_to": date_to.isoformat(), "chunks": 0, "note": "VK returned no campaigns", "cached": False}
        _history_cache[cache_key] = (time.time(), result)
        return result

    # The daily-statistics API itself is available only since 2025-10-05.
    # Per-campaign detail calls are unnecessary and used to exhaust the VK rate limit.
    campaign_map: dict[str, dict[str, Any]] = {}
    starts: list[date] = []
    for item in campaign_items:
        campaign_id = str(item.get("id") or "")
        if not campaign_id:
            continue
        raw_start = item.get("date_start")
        if raw_start:
            try:
                starts.append(date.fromisoformat(str(raw_start)[:10]))
            except ValueError:
                pass
        campaign_map[campaign_id] = {
            "id": campaign_id,
            "name": item.get("name") or f"Кампания {campaign_id}",
            "status": item.get("status"),
            "vkads_status": item.get("vkads_status"),
            "date_start": raw_start,
            "totals": {},
            "rows": 0,
        }

    if not campaign_map:
        raise HTTPException(502, "VK returned campaigns without usable IDs")
    vk_min_statistics_date = date(2025, 10, 5)
    requested_start = min(starts) if starts else vk_min_statistics_date
    # VK daily statistics are limited to the most recent 366 days.
    vk_max_daily_start = date_to - timedelta(days=365)
    date_from = max(requested_start, vk_min_statistics_date, vk_max_daily_start)
    if date_to < date_from:
        return {"campaigns": list(campaign_map.values()), "date_from": date_from.isoformat(), "date_to": date_to.isoformat(), "chunks": 0, "note": "VK daily statistics are available only from 2025-10-05 onward."}
    if (date_to - date_from).days > 1095:
        raise HTTPException(400, "Historical range exceeds the 3-year safety limit")

    # VK daily statistics requests are limited to 31 days. Fetch sequentially to
    # avoid bursts/rate-limit pressure and aggregate numeric metrics by campaign.
    cursor = date_from
    chunks = 0
    metric_keys: set[str] = set()
    while cursor <= date_to:
        chunk_end = min(cursor + timedelta(days=30), date_to)
        data = await vk_get("statistics/ad_plans/day.json", {
            "date_from": cursor.isoformat(),
            "date_to": chunk_end.isoformat(),
            "id": ",".join(campaign_map.keys()),
        })
        rows = response_items(data)
        for row in rows:
            object_id = str(row.get("id") or row.get("ad_plan_id") or row.get("campaign_id") or "")
            target = campaign_map.get(object_id)
            if not target:
                continue
            target["rows"] += len(row.get("rows") or []) if isinstance(row.get("rows"), list) else 1
            # VK returns statistics as items[].total.base (and daily details in rows[]).
            # Read the aggregate object first; the old parser inspected only the
            # outer item and silently converted valid nested metrics into zeros.
            total = row.get("total") if isinstance(row.get("total"), dict) else {}
            base = total.get("base") if isinstance(total.get("base"), dict) else row.get("base")
            if not isinstance(base, dict):
                base = total if total else row
            for key, value in base.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    target["totals"][key] = target["totals"].get(key, 0) + value
                    metric_keys.add(key)
        chunks += 1
        cursor = chunk_end + timedelta(days=1)

    result = {
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "chunks": chunks,
        "campaign_count": len(campaign_map),
        "metric_keys": sorted(metric_keys),
        "campaigns": list(campaign_map.values()),
        "note": "Totals are sums of VK daily rows; missing metrics are not inferred as zero.",
        "cached": False,
    }
    _history_cache[cache_key] = (time.time(), result)
    return result


@app.post("/api/drafts/campaign")
async def create_campaign_draft(
    request: DraftCampaignRequest,
    x_agent_key: str | None = Header(default=None, alias="X-Agent-Key"),
):
    """Creates a BLOCKED campaign and a BLOCKED ad group only."""
    require_agent_key(x_agent_key)
    if request.confirmation != "CREATE_BLOCKED_DRAFT":
        raise HTTPException(
            400,
            "Explicit confirmation required: show the complete preview, then send confirmation='CREATE_BLOCKED_DRAFT'",
        )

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


@app.get("/api/status", dependencies=[Depends(authenticated_agent)])
async def status():
    configured = bool(os.getenv("VK_ADS_CLIENT_ID")) and bool(os.getenv("VK_ADS_CLIENT_SECRET"))
    agent_key_configured = bool(os.getenv("RAMZES_AGENT_API_KEY"))
    vk_connected = False
    vk_error = None
    if configured:
        try:
            # A configured client_id/secret is not proof that VK accepts them.
            await vk_get("ad_plans.json", {"limit": 1})
            vk_connected = True
        except HTTPException as exc:
            vk_error = str(exc.detail)[:500]
    return {
        "configured": configured,
        "vk_connected": vk_connected,
        "vk_error": vk_error,
        "mode": "read-only-plus-drafts",
        "write_operations_enabled": agent_key_configured,
        "draft_creation_enabled": agent_key_configured,
        "launch_operations_enabled": False,
        "budget_change_operations_enabled": False,
        "campaign_detail_enabled": True,
        "ad_groups_read_enabled": True,
        "banners_read_enabled": True,
        "statistics_levels": ["ad_plans", "ad_groups", "banners"],
    }
