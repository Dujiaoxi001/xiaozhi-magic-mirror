"""Home Assistant REST 客户端（阶段 5 启用）。"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

import aiohttp

logger = logging.getLogger("webpanel.ha")


def _headers(token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


async def list_entities(base: str, token: str) -> Dict[str, Any]:
    """拉取全部实体状态，按域分组返回精简结构。"""
    async with aiohttp.ClientSession(headers=_headers(token)) as session:
        async with session.get(f"{base}/api/states", timeout=aiohttp.ClientTimeout(total=8)) as resp:
            resp.raise_for_status()
            states: List[Dict[str, Any]] = await resp.json()

    entities: List[Dict[str, Any]] = []
    for st in states:
        entity_id = st.get("entity_id", "")
        domain = entity_id.split(".")[0] if "." in entity_id else ""
        attrs = st.get("attributes", {}) or {}
        entities.append(
            {
                "entity_id": entity_id,
                "domain": domain,
                "state": st.get("state"),
                "name": attrs.get("friendly_name", entity_id),
                "attributes": attrs,
            }
        )
    return {"configured": True, "entities": entities}


async def call_service(base: str, token: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """调用 HA 服务：body = {domain, service, entity_id?, data?}。"""
    domain = body.get("domain")
    service = body.get("service")
    entity_id = body.get("entity_id")
    data: Dict[str, Any] = dict(body.get("data") or {})
    if not domain or not service:
        return {"configured": True, "error": "domain / service 必填"}
    if entity_id:
        data["entity_id"] = entity_id

    async with aiohttp.ClientSession(headers=_headers(token)) as session:
        async with session.post(
            f"{base}/api/services/{domain}/{service}",
            json=data,
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            result = await resp.json()
    return {"configured": True, "result": result}
