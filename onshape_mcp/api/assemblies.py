"""Assembly management for Onshape."""

from typing import Any, Dict, List, Optional
from urllib.parse import quote
from .client import OnshapeClient


# [bbl-patch] Pure helper so the patch logic is testable without the API.
def patch_assembly_feature(
    feature: Dict[str, Any],
    updates: Optional[List[Dict[str, Any]]] = None,
    name: Optional[str] = None,
    add_occurrences: Optional[List[List[str]]] = None,
    remove_occurrences: Optional[List[List[str]]] = None,
) -> Dict[str, Any]:
    """Apply parameter / name / occurrence-list edits to a feature dict in place.

    updates: [{parameterId, expression?, value?}]. expression sets a quantity
    (a nullable quantity such as a mate limit is switched on); value sets an
    enum or boolean. add/remove_occurrences edit the first occurrence-list
    parameter (e.g. a Group's members); each item is an instance path.
    """
    params = feature.setdefault("parameters", [])
    by_id = {p.get("parameterId"): p for p in params}
    for upd in updates or []:
        pid = upd.get("parameterId")
        if pid not in by_id:
            raise ValueError(
                f"Feature {feature.get('name')!r} has no parameter {pid!r}; "
                f"has: {sorted(k for k in by_id if k)}"
            )
        p = by_id[pid]
        if "expression" in upd:
            p["expression"] = upd["expression"]
            if "isNull" in p:
                p["isNull"] = False
        if "value" in upd:
            p["value"] = upd["value"]
    if name:
        feature["name"] = name
    if add_occurrences or remove_occurrences:
        occ = next(
            (p for p in params if "Occurrence" in p.get("btType", "") and p.get("queries") is not None
             and p.get("parameterId") in ("occurrencesQuery", "instances", "occurrences")),
            None,
        )
        if occ is None:
            raise ValueError(f"Feature {feature.get('name')!r} has no occurrence list to edit")
        drop = [list(r) for r in (remove_occurrences or [])]
        occ["queries"] = [q for q in occ["queries"] if list(q.get("path", [])) not in drop]
        have = [list(q.get("path", [])) for q in occ["queries"]]
        for path in add_occurrences or []:
            if list(path) in have:
                continue
            occ["queries"].append({"btType": "BTMIndividualOccurrenceQuery-626", "path": list(path)})
    return feature


class AssemblyManager:
    """Manager for Onshape Assemblies."""

    def __init__(self, client: OnshapeClient):
        """Initialize the Assembly manager.

        Args:
            client: Onshape API client
        """
        self.client = client

    async def get_assembly_definition(
        self,
        document_id: str,
        workspace_id: str,
        element_id: str,
        params: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        """Get the definition of an assembly.

        Args:
            document_id: Document ID
            workspace_id: Workspace ID
            element_id: Assembly element ID
            params: Optional query parameters (e.g. includeMateFeatures)

        Returns:
            Assembly definition data
        """
        path = f"/api/v9/assemblies/d/{document_id}/w/{workspace_id}/e/{element_id}"
        return await self.client.get(path, params=params)

    async def create_assembly(
        self, document_id: str, workspace_id: str, name: str
    ) -> Dict[str, Any]:
        """Create a new Assembly in a document.

        Args:
            document_id: Document ID
            workspace_id: Workspace ID
            name: Name for the new Assembly

        Returns:
            API response with new Assembly info
        """
        path = f"/api/v9/assemblies/d/{document_id}/w/{workspace_id}"
        data = {"name": name}
        return await self.client.post(path, data=data)

    async def add_instance(
        self,
        document_id: str,
        workspace_id: str,
        element_id: str,
        part_studio_element_id: str,
        part_id: str | None = None,
        is_assembly: bool = False,
        source_document_id: str | None = None,  # [bbl-patch] insert from another document
        source_version_id: str | None = None,  # [bbl-patch] that document's version
    ) -> Dict[str, Any]:
        """Add an instance to an assembly.

        Args:
            document_id: Document ID
            workspace_id: Workspace ID
            element_id: Assembly element ID
            part_studio_element_id: Element ID of the Part Studio or Assembly to insert
            part_id: Part ID to insert (None for whole Part Studio)
            is_assembly: Whether the instance is an assembly
            source_document_id: Document holding the source element (default: this document)
            source_version_id: Version of the source document; required when
                source_document_id differs from document_id

        Returns:
            API response
        """
        path = (
            f"/api/v9/assemblies/d/{document_id}/w/{workspace_id}/e/{element_id}"
            f"/instances"
        )
        # [bbl-patch] cross-document insert: Onshape only links other documents by version.
        src_doc = source_document_id or document_id
        if src_doc != document_id and not source_version_id:
            raise ValueError(
                "sourceVersionId is required to insert from another document "
                "(Onshape links other documents only through a version)"
            )
        if is_assembly:
            data: Dict[str, Any] = {
                "documentId": src_doc,
                "elementId": part_studio_element_id,
                "isAssembly": True,
            }
        else:
            data = {
                "documentId": src_doc,
                "elementId": part_studio_element_id,
                "partId": part_id,
                "isAssembly": False,
                "isWholePartStudio": part_id is None,
            }
        if source_version_id:  # [bbl-patch]
            data["versionId"] = source_version_id
        return await self.client.post(path, data=data)

    async def delete_instance(
        self, document_id: str, workspace_id: str, element_id: str, node_id: str
    ) -> Dict[str, Any]:
        """Delete an instance from an assembly.

        Args:
            document_id: Document ID
            workspace_id: Workspace ID
            element_id: Assembly element ID
            node_id: Node ID of the instance to delete

        Returns:
            API response
        """
        path = (
            f"/api/v9/assemblies/d/{document_id}/w/{workspace_id}/e/{element_id}"
            f"/instance/nodeid/{node_id}"
        )
        return await self.client.delete(path)

    async def transform_occurrences(
        self,
        document_id: str,
        workspace_id: str,
        element_id: str,
        occurrences: List[Dict[str, Any]],
        is_relative: bool = True,
    ) -> Dict[str, Any]:
        """Apply transforms to assembly occurrences.

        Args:
            document_id: Document ID
            workspace_id: Workspace ID
            element_id: Assembly element ID
            occurrences: List of occurrence transforms, each with "path"
                (list of instance IDs) and "transform" (16-element 4x4 matrix)
            is_relative: If True (default), transform is applied relative to
                current position. If False, transform sets absolute position.

        Returns:
            API response
        """
        path = (
            f"/api/v9/assemblies/d/{document_id}/w/{workspace_id}/e/{element_id}"
            f"/occurrencetransforms"
        )
        data = {
            "isRelative": is_relative,
            "occurrences": [{"path": occ["path"]} for occ in occurrences],
            "transform": occurrences[0]["transform"],
        }
        return await self.client.post(path, data=data)

    async def add_feature(
        self, document_id: str, workspace_id: str, element_id: str, feature_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Add a feature to an assembly (mates, mate connectors, etc.).

        Args:
            document_id: Document ID
            workspace_id: Workspace ID
            element_id: Assembly element ID
            feature_data: Feature definition JSON

        Returns:
            API response
        """
        path = f"/api/v9/assemblies/d/{document_id}/w/{workspace_id}/e/{element_id}/features"
        return await self.client.post(path, data=feature_data)

    async def delete_feature(
        self, document_id: str, workspace_id: str, element_id: str, feature_id: str
    ) -> Dict[str, Any]:
        """Delete a feature from an assembly (mates, mate connectors, etc.).

        Args:
            document_id: Document ID
            workspace_id: Workspace ID
            element_id: Assembly element ID
            feature_id: Feature ID to delete

        Returns:
            API response
        """
        encoded_fid = quote(feature_id, safe="")
        path = (
            f"/api/v9/assemblies/d/{document_id}/w/{workspace_id}/e/{element_id}"
            f"/features/featureid/{encoded_fid}"
        )
        return await self.client.delete(path)

    # [bbl-patch] Edit an existing assembly feature in place (mate connector
    # offsets, mate limits, group members). Keeping the feature id keeps every
    # mate that references it.
    async def update_feature(
        self,
        document_id: str,
        workspace_id: str,
        element_id: str,
        feature_id: str,
        updates: Optional[List[Dict[str, Any]]] = None,
        name: Optional[str] = None,
        add_occurrences: Optional[List[List[str]]] = None,
        remove_occurrences: Optional[List[List[str]]] = None,
    ) -> Dict[str, Any]:
        """Patch one assembly feature and POST it back.

        Returns {"feature": <patched feature>, "featureStatus": str}.
        """
        listing = await self.get_features(document_id, workspace_id, element_id)
        feature = next(
            (f for f in listing.get("features", []) if f.get("featureId") == feature_id),
            None,
        )
        if feature is None:
            raise ValueError(f"No assembly feature with id {feature_id!r}")
        patch_assembly_feature(
            feature,
            updates=updates,
            name=name,
            add_occurrences=add_occurrences,
            remove_occurrences=remove_occurrences,
        )
        path = (
            f"/api/v9/assemblies/d/{document_id}/w/{workspace_id}/e/{element_id}"
            f"/features/featureid/{quote(feature_id, safe='')}"
        )
        response = await self.client.post(path, data={"feature": feature})
        state = (response or {}).get("featureState") or {}
        return {
            "feature": (response or {}).get("feature", feature),
            "featureStatus": state.get("featureStatus", "UNKNOWN"),
        }

    async def get_features(
        self, document_id: str, workspace_id: str, element_id: str
    ) -> Dict[str, Any]:
        """Get all features from an assembly (mates, mate connectors, etc.).

        Args:
            document_id: Document ID
            workspace_id: Workspace ID
            element_id: Assembly element ID

        Returns:
            Features data including feature list with states
        """
        path = f"/api/v9/assemblies/d/{document_id}/w/{workspace_id}/e/{element_id}/features"
        return await self.client.get(path)
