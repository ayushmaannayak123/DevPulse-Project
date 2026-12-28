from __future__ import annotations

import logging
from typing import Optional

import httpx

from app.services.static_analysis import Dep

logger = logging.getLogger(__name__)
OSV_BATCH_URL = "https://api.osv.dev/v1/querybatch"
MAX_QUERIES = 100


async def check_vulnerabilities(deps: list[Dep]) -> Optional[dict]:
    """
    Checks versioned dependencies against OSV.dev (free, no API key).
    Returns None if OSV is unreachable so callers can say 'unavailable' instead of 'clean'.
    """
    queryable = [d for d in deps if d.version][:MAX_QUERIES]
    if not queryable:
        return {"checked": 0, "vulnerable": []}
    payload = {
        "queries": [
            {"package": {"name": d.name, "ecosystem": d.ecosystem}, "version": d.version}
            for d in queryable
        ]
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(OSV_BATCH_URL, json=payload)
            resp.raise_for_status()
            results = resp.json().get("results", [])
    except Exception:
        logger.warning("OSV query failed", exc_info=True)
        return None

    vulnerable = []
    for dep, result in zip(queryable, results):
        vulns = (result or {}).get("vulns") or []
        if vulns:
            vulnerable.append(
                {"name": dep.name, "version": dep.version, "ids": [v.get("id", "?") for v in vulns[:3]]}
            )
    return {"checked": len(queryable), "vulnerable": vulnerable}
