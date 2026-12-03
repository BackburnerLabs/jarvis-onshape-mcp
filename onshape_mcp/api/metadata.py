"""Part metadata (properties) read/write. [bbl-patch]

Onshape stores part name, part number, description, vendor, etc. as
metadata properties addressed by an opaque `propertyId`. The ids are
company-specific for custom properties, so the safe workflow is the one
Onshape documents: GET the part's metadata, map property display names to
ids, then POST only the changed values.

    GET  /api/v6/metadata/d/{did}/w/{wid}/e/{eid}/p/{pid}
    POST /api/v6/metadata/d/{did}/w/{wid}/e/{eid}/p/{pid}
         body: {"properties": [{"propertyId": "...", "value": ...}, ...]}

Part ids can contain "/" and "+" (e.g. "JF/"), so they are URL-encoded.
Material is a structured value and is not settable through this endpoint;
set it with FeatureScript `setProperty(... PropertyType.MATERIAL ...)`.
"""

from typing import Any, Dict, List
from urllib.parse import quote

from .client import OnshapeClient

# Friendly aliases -> Onshape property display names (case-insensitive).
ALIASES = {
    "name": "Name",
    "partNumber": "Part number",
    "part_number": "Part number",
    "description": "Description",
    "vendor": "Vendor",
    "revision": "Revision",
    "title1": "Title 1",
    "project": "Project",
    "productLine": "Product line",
    "excludeFromBom": "Exclude from BOM",
}


class PartMetadataManager:
    def __init__(self, client: OnshapeClient):
        self.client = client

    @staticmethod
    def _path(did: str, wid: str, eid: str, pid: str) -> str:
        return f"/api/v6/metadata/d/{did}/w/{wid}/e/{eid}/p/{quote(pid, safe='')}"

    async def get(self, did: str, wid: str, eid: str, pid: str) -> Dict[str, Any]:
        return await self.client.get(self._path(did, wid, eid, pid))

    async def set(
        self, did: str, wid: str, eid: str, pid: str, values: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Set properties by display name or alias. Returns {set, unknown}."""
        current = await self.get(did, wid, eid, pid)
        by_name = {
            str(p.get("name", "")).lower(): p
            for p in current.get("properties", []) or []
        }
        updates: List[Dict[str, Any]] = []
        applied: Dict[str, Any] = {}
        unknown: List[str] = []
        for key, value in values.items():
            display = ALIASES.get(key, key)
            prop = by_name.get(display.lower())
            if prop is None or not prop.get("propertyId"):
                unknown.append(key)
                continue
            if not prop.get("editable", True):
                unknown.append(f"{key} (read-only)")
                continue
            updates.append({"propertyId": prop["propertyId"], "value": value})
            applied[prop.get("name", display)] = value
        if updates:
            await self.client.post(self._path(did, wid, eid, pid), data={"properties": updates})
        return {"partId": pid, "set": applied, "unknown": unknown}
