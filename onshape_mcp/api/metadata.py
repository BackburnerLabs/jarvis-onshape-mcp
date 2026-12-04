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

from typing import Any, Dict, List, Optional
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

    # [bbl-patch] Assembly BOM behavior is an element-level enum.
    async def set_assembly_bom_behavior(self, did: str, wid: str, eid: str, behavior: str) -> Dict[str, Any]:
        path = f"/api/v6/metadata/d/{did}/w/{wid}/e/{eid}"
        metadata = await self.client.get(path)
        if metadata.get("mimeType") != "onshape/assembly":
            raise ValueError("Expected an assembly element")
        prop = next((p for p in metadata["properties"] if p.get("name") == "Subassembly BOM behavior"), None)
        if not prop or not prop.get("editable"):
            raise ValueError("Subassembly BOM behavior is missing or read-only")
        choices = {e["label"].casefold(): e for e in prop.get("enumValues") or []}
        choice = choices.get(behavior.strip().casefold())
        if choice is None:
            raise ValueError("Available behaviors: " + ", ".join(e["label"] for e in choices.values()))
        changed = prop.get("value") != choice["value"]
        if changed:
            await self.client.post(path, data={"properties": [
                {"propertyId": prop["propertyId"], "value": choice["value"]}
            ]})
            saved = await self.client.get(path)
            if not any(p.get("propertyId") == prop["propertyId"] and p.get("value") == choice["value"]
                       for p in saved["properties"]):
                raise ValueError("Saved subassembly BOM behavior did not match the requested value")
        return {"ok": True, "behavior": choice["label"], "changed": changed}

    @staticmethod
    def _path(did: str, wid: str, eid: str, pid: Optional[str]) -> str:
        # [bbl-patch] Assembly metadata belongs to the element itself.
        path = f"/api/v6/metadata/d/{did}/w/{wid}/e/{eid}"
        return path if pid is None else f"{path}/p/{quote(pid, safe='')}"

    async def get(self, did: str, wid: str, eid: str, pid: Optional[str]) -> Dict[str, Any]:
        return await self.client.get(self._path(did, wid, eid, pid))

    async def set(
        self, did: str, wid: str, eid: str, pid: Optional[str], values: Dict[str, Any],
        require_assembly: bool = True,
    ) -> Dict[str, Any]:
        """Set properties by display name or alias. Returns {set, unknown}.

        With pid None the element's own metadata is edited. [bbl-patch]
        require_assembly=False allows any element type (Part Studio, drawing,
        ...); its "Name" property is the element's tab name.
        """
        current = await self.get(did, wid, eid, pid)
        if pid is None and require_assembly and current.get("mimeType") != "onshape/assembly":
            raise ValueError("assemblyProperties requires an assembly element")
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
        target = {"elementId": eid} if pid is None else {"partId": pid}
        return {**target, "set": applied, "unknown": unknown}
