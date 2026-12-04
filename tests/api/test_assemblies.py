"""Unit tests for Assembly manager."""

import pytest
from unittest.mock import AsyncMock

from onshape_mcp.api.assemblies import AssemblyManager


class TestAssemblyManager:
    """Test AssemblyManager operations."""

    @pytest.fixture
    def assembly_manager(self, onshape_client):
        """Provide an AssemblyManager instance."""
        return AssemblyManager(onshape_client)

    @pytest.mark.asyncio
    async def test_get_assembly_definition_success(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test getting the definition of an assembly."""
        expected_response = {
            "instances": [
                {"id": "inst1", "name": "Part 1"},
                {"id": "inst2", "name": "Part 2"},
            ],
            "rootAssembly": {"occurrences": []},
        }

        onshape_client.get = AsyncMock(return_value=expected_response)

        result = await assembly_manager.get_assembly_definition(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
        )

        assert result == expected_response
        assert "instances" in result
        onshape_client.get.assert_called_once()

        call_args = onshape_client.get.call_args
        path = call_args[0][0]
        assert sample_document_ids["document_id"] in path
        assert sample_document_ids["workspace_id"] in path
        assert sample_document_ids["element_id"] in path

    @pytest.mark.asyncio
    async def test_create_assembly_success(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test creating a new assembly."""
        assembly_name = "My New Assembly"
        expected_response = {"id": "new_asm_id", "name": assembly_name}

        onshape_client.post = AsyncMock(return_value=expected_response)

        result = await assembly_manager.create_assembly(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            assembly_name,
        )

        assert result == expected_response
        onshape_client.post.assert_called_once()

        call_args = onshape_client.post.call_args
        assert call_args[1]["data"] == {"name": assembly_name}

    @pytest.mark.asyncio
    async def test_add_instance_part(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test adding a specific part instance to an assembly."""
        part_studio_element_id = "ps_elem_abc"
        part_id = "JHD"
        expected_response = {"id": "new_instance_id"}

        onshape_client.post = AsyncMock(return_value=expected_response)

        result = await assembly_manager.add_instance(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
            part_studio_element_id,
            part_id=part_id,
        )

        assert result == expected_response
        onshape_client.post.assert_called_once()

        call_args = onshape_client.post.call_args
        body = call_args[1]["data"]
        assert body["documentId"] == sample_document_ids["document_id"]
        assert body["elementId"] == part_studio_element_id
        assert body["partId"] == part_id
        assert body["isWholePartStudio"] is False

    @pytest.mark.asyncio
    async def test_add_instance_whole_part_studio(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test adding a whole Part Studio instance (no partId) sets isWholePartStudio=True."""
        part_studio_element_id = "ps_elem_abc"
        expected_response = {"id": "new_instance_id"}

        onshape_client.post = AsyncMock(return_value=expected_response)

        result = await assembly_manager.add_instance(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
            part_studio_element_id,
        )

        assert result == expected_response
        onshape_client.post.assert_called_once()

        call_args = onshape_client.post.call_args
        body = call_args[1]["data"]
        assert body["documentId"] == sample_document_ids["document_id"]
        assert body["elementId"] == part_studio_element_id
        assert body["isWholePartStudio"] is True

    @pytest.mark.asyncio
    async def test_add_instance_from_other_document_version(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """[bbl-patch] Cross-document insert sends the source document and its version."""
        onshape_client.post = AsyncMock(return_value={})

        await assembly_manager.add_instance(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
            "src_ps_elem",
            part_id="JHD",
            source_document_id="other_doc",
            source_version_id="src_version",
        )

        call_args = onshape_client.post.call_args
        path = call_args[0][0]
        body = call_args[1]["data"]
        assert sample_document_ids["document_id"] in path
        assert body["documentId"] == "other_doc"
        assert body["versionId"] == "src_version"
        assert body["elementId"] == "src_ps_elem"

    @pytest.mark.asyncio
    async def test_add_instance_other_document_needs_version(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """[bbl-patch] Another document without a version is rejected before any request."""
        onshape_client.post = AsyncMock(return_value={})

        with pytest.raises(ValueError, match="sourceVersionId"):
            await assembly_manager.add_instance(
                sample_document_ids["document_id"],
                sample_document_ids["workspace_id"],
                sample_document_ids["element_id"],
                "src_ps_elem",
                source_document_id="other_doc",
            )
        onshape_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_add_instance_assembly(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test adding an assembly instance sets isAssembly=True in the body."""
        sub_assembly_element_id = "sub_asm_elem_xyz"
        expected_response = {"id": "new_asm_instance_id"}

        onshape_client.post = AsyncMock(return_value=expected_response)

        result = await assembly_manager.add_instance(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
            sub_assembly_element_id,
            is_assembly=True,
        )

        assert result == expected_response
        onshape_client.post.assert_called_once()

        call_args = onshape_client.post.call_args
        body = call_args[1]["data"]
        assert body["documentId"] == sample_document_ids["document_id"]
        assert body["elementId"] == sub_assembly_element_id
        assert body["isAssembly"] is True

    @pytest.mark.asyncio
    async def test_delete_instance_success(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test deleting an instance from an assembly by node ID."""
        node_id = "node_to_delete_999"
        expected_response = {"deleted": True}

        onshape_client.delete = AsyncMock(return_value=expected_response)

        result = await assembly_manager.delete_instance(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
            node_id,
        )

        assert result == expected_response
        onshape_client.delete.assert_called_once()

        call_args = onshape_client.delete.call_args
        path = call_args[0][0]
        assert node_id in path

    @pytest.mark.asyncio
    async def test_transform_occurrences_success(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test applying transforms to assembly occurrences."""
        transform = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0.1, 0, 0, 1]
        occurrences = [
            {
                "path": ["inst1"],
                "transform": transform,
            },
        ]
        expected_response = {"status": "ok"}

        onshape_client.post = AsyncMock(return_value=expected_response)

        result = await assembly_manager.transform_occurrences(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
            occurrences,
        )

        assert result == expected_response
        onshape_client.post.assert_called_once()

        call_args = onshape_client.post.call_args
        body = call_args[1]["data"]
        assert body["isRelative"] is True
        assert body["occurrences"] == [{"path": ["inst1"]}]
        assert body["transform"] == transform

    @pytest.mark.asyncio
    async def test_transform_occurrences_absolute(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test transform_occurrences with is_relative=False sends absolute transform."""
        transform = [1, 0, 0, 0.254, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
        occurrences = [{"path": ["inst1"], "transform": transform}]

        onshape_client.post = AsyncMock(return_value={"status": "ok"})

        await assembly_manager.transform_occurrences(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
            occurrences,
            is_relative=False,
        )

        call_args = onshape_client.post.call_args
        body = call_args[1]["data"]
        assert body["isRelative"] is False
        assert body["transform"] == transform

    @pytest.mark.asyncio
    async def test_transform_occurrences_default_is_relative(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test that default is_relative is True for backward compatibility."""
        transform = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
        occurrences = [{"path": ["inst1"], "transform": transform}]

        onshape_client.post = AsyncMock(return_value={"status": "ok"})

        await assembly_manager.transform_occurrences(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
            occurrences,
        )

        call_args = onshape_client.post.call_args
        body = call_args[1]["data"]
        assert body["isRelative"] is True

    @pytest.mark.asyncio
    async def test_add_feature_success(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test adding a feature (mate, mate connector, etc.) to an assembly."""
        feature_data = {
            "btType": "BTMAssemblyFeature-1174",
            "feature": {"name": "Fastened Mate", "featureType": "mate"},
        }
        expected_response = {"featureId": "mate_feat_id", "name": "Fastened Mate"}

        onshape_client.post = AsyncMock(return_value=expected_response)

        result = await assembly_manager.add_feature(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
            feature_data,
        )

        assert result == expected_response
        onshape_client.post.assert_called_once()

        call_args = onshape_client.post.call_args
        assert call_args[1]["data"] == feature_data

        path = call_args[0][0]
        assert sample_document_ids["document_id"] in path
        assert sample_document_ids["workspace_id"] in path
        assert sample_document_ids["element_id"] in path
        assert "/features" in path

    @pytest.mark.asyncio
    async def test_get_features_success(
        self, assembly_manager, onshape_client, sample_document_ids
    ):
        """Test getting features from an assembly."""
        expected_response = {
            "features": [
                {"featureId": "mc1", "typeName": "mateConnector"},
                {"featureId": "mate1", "typeName": "mate"},
            ],
            "featureStates": {
                "mc1": {"featureStatus": "OK"},
                "mate1": {"featureStatus": "OK"},
            },
        }

        onshape_client.get = AsyncMock(return_value=expected_response)

        result = await assembly_manager.get_features(
            sample_document_ids["document_id"],
            sample_document_ids["workspace_id"],
            sample_document_ids["element_id"],
        )

        assert result == expected_response
        onshape_client.get.assert_called_once()

        call_args = onshape_client.get.call_args
        path = call_args[0][0]
        assert "/features" in path
        assert sample_document_ids["document_id"] in path


# [bbl-patch] in-place assembly feature edits
from onshape_mcp.api.assemblies import patch_assembly_feature  # noqa: E402


def _mc():
    return {
        "featureId": "MC1", "name": "Mate connector 1", "featureType": "mateConnector",
        "parameters": [
            {"btType": "BTMParameterQuantity-147", "parameterId": "translationX", "expression": "0 mm"},
            {"btType": "BTMParameterNullableQuantity-807", "parameterId": "limitZMax", "expression": "0 mm", "isNull": True},
            {"btType": "BTMParameterBoolean-144", "parameterId": "transform", "value": False},
        ],
    }


def _group():
    return {
        "featureId": "G1", "name": "Group 1", "featureType": "mateGroup",
        "parameters": [{
            "btType": "BTMParameterQueryWithOccurrenceList-67", "parameterId": "occurrencesQuery",
            "queries": [{"btType": "BTMIndividualOccurrenceQuery-626", "path": ["A"]},
                        {"btType": "BTMIndividualOccurrenceQuery-626", "path": ["B"]}],
        }],
    }


def test_patch_sets_expression_value_and_nullable():
    f = patch_assembly_feature(_mc(), updates=[
        {"parameterId": "translationX", "expression": "29.5 mm"},
        {"parameterId": "limitZMax", "expression": "10 mm"},
        {"parameterId": "transform", "value": True},
    ], name="Renamed")
    p = {x["parameterId"]: x for x in f["parameters"]}
    assert p["translationX"]["expression"] == "29.5 mm"
    assert p["limitZMax"]["isNull"] is False
    assert p["transform"]["value"] is True
    assert f["name"] == "Renamed"


def test_patch_unknown_parameter_raises():
    with pytest.raises(ValueError, match="no parameter"):
        patch_assembly_feature(_mc(), updates=[{"parameterId": "nope", "expression": "1 mm"}])


def test_patch_group_members():
    f = patch_assembly_feature(_group(), add_occurrences=[["C"], ["A"]], remove_occurrences=[["B"]])
    assert [q["path"] for q in f["parameters"][0]["queries"]] == [["A"], ["C"]]


@pytest.mark.asyncio
async def test_update_feature_posts_patched_feature(onshape_client, sample_document_ids):
    am = AssemblyManager(onshape_client)
    onshape_client.get = AsyncMock(return_value={"features": [_mc()]})
    onshape_client.post = AsyncMock(return_value={"featureState": {"featureStatus": "OK"}, "feature": {"name": "Mate connector 1"}})
    res = await am.update_feature(
        sample_document_ids["document_id"], sample_document_ids["workspace_id"], sample_document_ids["element_id"],
        "MC1", updates=[{"parameterId": "translationX", "expression": "5 mm"}],
    )
    assert res["featureStatus"] == "OK"
    path, = onshape_client.post.call_args.args
    assert path.endswith("/features/featureid/MC1")
    sent = onshape_client.post.call_args.kwargs["data"]["feature"]
    assert sent["parameters"][0]["expression"] == "5 mm"


@pytest.mark.asyncio
async def test_update_feature_missing_id(onshape_client, sample_document_ids):
    am = AssemblyManager(onshape_client)
    onshape_client.get = AsyncMock(return_value={"features": []})
    with pytest.raises(ValueError, match="No assembly feature"):
        await am.update_feature("d", "w", "e", "X")
