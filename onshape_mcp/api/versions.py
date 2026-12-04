"""Document versions: summarize changes since the last version, then create one.

[bbl-patch] New module. Two sources describe what changed in a workspace since
its last version:

1. The document history (one line per edit, newest first). Onshape returns at
   most 50 entries, so a long edit session can be truncated.
2. A net diff of the version against the workspace: elements added, removed or
   renamed; Part Studio and Assembly features added, removed, renamed, edited
   or (un)suppressed; assembly instances added or removed. This is
   authoritative but cannot see part renames or property edits, which the
   history covers.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .client import OnshapeClient

# Onshape caps the document history response at this many entries.
HISTORY_CAP = 50
# Onshape rejects longer version descriptions.
MAX_DESCRIPTION_CHARS = 10000
# Feature fields that change on every save and say nothing about the model.
_VOLATILE_KEYS = {"nodeId", "namespace", "sourceMicroversion", "importMicroversion"}


def _strip_volatile(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_volatile(v) for k, v in value.items() if k not in _VOLATILE_KEYS}
    if isinstance(value, list):
        return [_strip_volatile(v) for v in value]
    return value


def _feature_index(features_payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Map featureId -> {name, type, suppressed, body} from a /features response."""
    out: Dict[str, Dict[str, Any]] = {}
    for item in features_payload.get("features", []) or []:
        msg = item.get("message", item)
        fid = msg.get("featureId")
        if not fid:
            continue
        body = {k: v for k, v in msg.items() if k not in ("name", "suppressed", "featureId")}
        out[fid] = {
            "name": msg.get("name") or fid,
            "type": msg.get("featureType") or item.get("typeName") or "",
            "suppressed": bool(msg.get("suppressed")),
            "body": json.dumps(_strip_volatile(body), sort_keys=True),
        }
    return out


def diff_features(
    old: Dict[str, Dict[str, Any]], new: Dict[str, Dict[str, Any]]
) -> Dict[str, List[str]]:
    """Net feature changes between two feature indexes (by featureId)."""
    added = [new[f]["name"] for f in new if f not in old]
    removed = [old[f]["name"] for f in old if f not in new]
    renamed, edited, suppressed, unsuppressed = [], [], [], []
    for fid in new:
        if fid not in old:
            continue
        a, b = old[fid], new[fid]
        if a["name"] != b["name"]:
            renamed.append(f"{a['name']} -> {b['name']}")
        if a["body"] != b["body"]:
            edited.append(b["name"])
        if a["suppressed"] != b["suppressed"]:
            (suppressed if b["suppressed"] else unsuppressed).append(b["name"])
    result = {
        "added": added,
        "removed": removed,
        "renamed": renamed,
        "edited": edited,
        "suppressed": suppressed,
        "unsuppressed": unsuppressed,
    }
    return {k: v for k, v in result.items() if v}


def _history_action(description: str) -> Tuple[str, str]:
    """Split 'Element :: Action : Target' into (element, 'Action : Target')."""
    if " :: " in description:
        element, action = description.split(" :: ", 1)
        return element.strip(), action.strip()
    return "", description.strip()


def _is_feature_action(action: str) -> bool:
    """True for history lines the feature or tab diff already covers."""
    return bool(
        re.search(r"feature|^edit\b|suppress|^reorder|sketch|\btab", action, re.IGNORECASE)
    )


def next_version_name(versions: List[Dict[str, Any]]) -> str:
    """Onshape's own default: V<n>, where the 'Start' version counts as V0."""
    highest = len(versions) - 1
    for v in versions:
        m = re.fullmatch(r"\s*[Vv](\d+)\s*", v.get("name") or "")
        if m:
            highest = max(highest, int(m.group(1)))
    return f"V{highest + 1}"


class VersionManager:
    """[bbl-patch] List versions, summarize workspace changes, create versions."""

    def __init__(self, client: OnshapeClient):
        self.client = client

    async def list_versions(self, document_id: str) -> List[Dict[str, Any]]:
        versions = await self.client.get(f"/api/v6/documents/d/{document_id}/versions")
        return sorted(versions or [], key=lambda v: v.get("createdAt") or "")

    async def _last_version(
        self, document_id: str, workspace_id: str, versions: List[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """The workspace's parent version, else the newest version in the document."""
        if not versions:
            return None
        try:
            ws = await self.client.get(
                f"/api/v6/documents/d/{document_id}/workspaces/{workspace_id}"
            )
            parent = ws.get("parent")
            for v in versions:
                if v.get("id") == parent:
                    return v
        except httpx.HTTPStatusError:
            pass
        return versions[-1]

    async def _history_since(
        self, document_id: str, workspace_id: str, version: Dict[str, Any]
    ) -> Tuple[List[Dict[str, Any]], bool, Optional[str]]:
        """History entries after `version`, newest first; (entries, truncated, head)."""
        history = await self.client.get(
            f"/api/v6/documents/d/{document_id}/w/{workspace_id}/documenthistory"
        )
        history = history or []
        head = history[0].get("microversionId") if history else None
        stop_mv = version.get("microversion")
        created = version.get("createdAt") or ""
        since: List[Dict[str, Any]] = []
        reached = False
        for entry in history:
            if entry.get("microversionId") == stop_mv or (entry.get("date") or "") <= created:
                reached = True
                break
            since.append(entry)
        truncated = not reached and len(history) >= HISTORY_CAP
        return since, truncated, head

    async def _element_features(
        self, document_id: str, wv: str, wv_id: str, element: Dict[str, Any]
    ) -> Optional[Dict[str, Dict[str, Any]]]:
        kind = {"Part Studio": "partstudios", "Assembly": "assemblies"}.get(element.get("type"))
        if not kind:
            return None
        payload = await self.client.get(
            f"/api/v9/{kind}/d/{document_id}/{wv}/{wv_id}/e/{element['id']}/features"
        )
        return _feature_index(payload)

    async def _assembly_instances(
        self, document_id: str, wv: str, wv_id: str, element_id: str
    ) -> Dict[str, str]:
        payload = await self.client.get(
            f"/api/v6/assemblies/d/{document_id}/{wv}/{wv_id}/e/{element_id}"
        )
        root = payload.get("rootAssembly", {}) or {}
        return {i.get("id"): i.get("name") or i.get("id") for i in root.get("instances", []) or []}

    async def summarize_changes(self, document_id: str, workspace_id: str) -> Dict[str, Any]:
        """Everything that changed in the workspace since its last version."""
        versions = await self.list_versions(document_id)
        last = await self._last_version(document_id, workspace_id, versions)
        summary: Dict[str, Any] = {
            "last_version": None,
            "suggested_name": next_version_name(versions),
            "version_count": len(versions),
            "has_changes": True,
            "elements": {},
            "element_changes": {},
            "history": [],
            "history_truncated": False,
            "warnings": [],
        }
        if last is None:
            summary["warnings"].append("Document has no versions; everything is new.")
            return summary
        summary["last_version"] = {
            "id": last.get("id"),
            "name": last.get("name"),
            "createdAt": last.get("createdAt"),
            "description": last.get("description") or "",
        }
        vid = last["id"]

        history, truncated, head = await self._history_since(document_id, workspace_id, last)
        summary["history_truncated"] = truncated
        summary["history"] = [
            {"date": h.get("date"), "description": h.get("description", "")} for h in history
        ]
        if not history and head == last.get("microversion"):
            summary["has_changes"] = False

        old_elems = {
            e["id"]: e
            for e in await self.client.get(f"/api/v6/documents/d/{document_id}/v/{vid}/elements")
        }
        new_elems = {
            e["id"]: e
            for e in await self.client.get(
                f"/api/v6/documents/d/{document_id}/w/{workspace_id}/elements"
            )
        }
        summary["elements"] = {
            k: v
            for k, v in {
                "added": [f"{e['name']} ({e.get('type')})" for i, e in new_elems.items() if i not in old_elems],
                "removed": [f"{e['name']} ({e.get('type')})" for i, e in old_elems.items() if i not in new_elems],
                "renamed": [
                    f"{old_elems[i]['name']} -> {e['name']}"
                    for i, e in new_elems.items()
                    if i in old_elems and old_elems[i]["name"] != e["name"]
                ],
            }.items()
            if v
        }

        for eid, elem in new_elems.items():
            if elem.get("type") not in ("Part Studio", "Assembly"):
                continue
            label = f"{elem['name']} ({elem['type']})"
            try:
                new_f = await self._element_features(document_id, "w", workspace_id, elem)
                old_f = (
                    await self._element_features(document_id, "v", vid, old_elems[eid])
                    if eid in old_elems
                    else {}
                )
                changes = diff_features(old_f or {}, new_f or {})
                if elem["type"] == "Assembly":
                    new_i = await self._assembly_instances(document_id, "w", workspace_id, eid)
                    old_i = (
                        await self._assembly_instances(document_id, "v", vid, eid)
                        if eid in old_elems
                        else {}
                    )
                    added_i = [n for i, n in new_i.items() if i not in old_i]
                    removed_i = [n for i, n in old_i.items() if i not in new_i]
                    if added_i:
                        changes["instances_added"] = added_i
                    if removed_i:
                        changes["instances_removed"] = removed_i
                if changes:
                    summary["element_changes"][label] = changes
            except httpx.HTTPStatusError as e:
                summary["warnings"].append(
                    f"Could not diff {label}: HTTP {e.response.status_code}"
                )
        if truncated:
            summary["warnings"].append(
                f"Document history is capped at {HISTORY_CAP} entries and did not reach the "
                "last version; the history list is incomplete. The element and feature diff "
                "is still complete."
            )
        return summary

    @staticmethod
    def draft_description(summary: Dict[str, Any]) -> str:
        """Plain-text description built from a change summary."""
        lines: List[str] = []
        elems = summary.get("elements", {})
        for key, verb in (("added", "Added"), ("removed", "Removed"), ("renamed", "Renamed")):
            if elems.get(key):
                lines.append(f"{verb} tab(s): {', '.join(elems[key])}.")
        order = (
            ("added", "added"),
            ("removed", "removed"),
            ("renamed", "renamed"),
            ("edited", "edited"),
            ("suppressed", "suppressed"),
            ("unsuppressed", "unsuppressed"),
            ("instances_added", "inserted"),
            ("instances_removed", "removed instances"),
        )
        for label, changes in summary.get("element_changes", {}).items():
            parts = [f"{verb} {', '.join(changes[k])}" for k, verb in order if changes.get(k)]
            name = label.rsplit(" (", 1)[0]
            lines.append(f"{name}: {'; '.join(parts)}.")
        other: List[str] = []
        for h in summary.get("history", []):
            element, action = _history_action(h.get("description", ""))
            if not _is_feature_action(action):
                text = f"{element}: {action}" if element else action
                if text not in other:
                    other.append(text)
        if other:
            lines.append("Other: " + "; ".join(reversed(other[:10])) + ".")
        if not lines:
            return "No model changes since the last version."
        return "\n".join(lines)[:MAX_DESCRIPTION_CHARS]

    async def document_web_base(self, document_id: str) -> str:
        """Web origin of the document: <prefix>.onshape.com for enterprise-owned docs.

        The REST hrefs always say cad.onshape.com; the enterprise domain is only on
        the owning company's `domainPrefix`.
        """
        try:
            doc = await self.client.get(f"/api/v6/documents/{document_id}")
            owner = doc.get("owner") or {}
            if doc.get("isEnterpriseOwned") and owner.get("id"):
                company = await self.client.get(f"/api/v6/companies/{owner['id']}")
                prefix = company.get("domainPrefix")
                if prefix and re.fullmatch(r"[A-Za-z0-9-]+", prefix):
                    return f"https://{prefix}.onshape.com"
        except httpx.HTTPStatusError:
            pass
        return self.client.base_url

    async def create_version(
        self, document_id: str, workspace_id: str, name: str, description: str = ""
    ) -> Dict[str, Any]:
        return await self.client.post(
            f"/api/v6/documents/d/{document_id}/versions",
            data={
                "documentId": document_id,
                "workspaceId": workspace_id,
                "name": name,
                "description": description[:MAX_DESCRIPTION_CHARS],
            },
        )
