"""[bbl-patch] Tests for onshape_mcp.ops.extrude (shared extrude operation)."""

from unittest.mock import AsyncMock, Mock, patch

import pytest

from onshape_mcp.api.feature_apply import FeatureApplyResult
from onshape_mcp.ops import extrude as ops


def _param(payload, pid):
    return next(p for p in payload["feature"]["parameters"] if p["parameterId"] == pid)


def _ok_result():
    return FeatureApplyResult(
        ok=True, status="OK", feature_id="f1", feature_name="Extrude", feature_type="extrude",
    )


def _partstudio(plane_ids):
    """Fake PartStudioManager whose one sketch sits on the given plane IDs."""
    ps = Mock()
    ps.get_features = AsyncMock(return_value={"features": [{
        "featureId": "sk1",
        "parameters": [{
            "parameterId": "sketchPlane",
            "queries": [{"deterministicIds": plane_ids}],
        }],
    }]})
    return ps


class TestPlanExtrude:
    def test_builds_payload_without_requests(self):
        payload, notes = ops.plan_extrude(sketch_feature_id="sk1", depth=10.0)
        assert payload["feature"]["featureType"] == "extrude"
        assert notes == []

    def test_invalid_operation_type(self):
        with pytest.raises(ValueError, match="operationType"):
            ops.plan_extrude(sketch_feature_id="sk1", depth=1.0, operation_type="NOPE")

    def test_invalid_end_type(self):
        with pytest.raises(ValueError, match="endType"):
            ops.plan_extrude(sketch_feature_id="sk1", depth=1.0, end_type="NOPE")

    def test_remove_on_face_flips_direction(self):
        payload, notes = ops.plan_extrude(
            sketch_feature_id="sk1", depth=1.0, operation_type="REMOVE", sketch_on_face=True,
        )
        assert _param(payload, "oppositeDirection")["value"] is True
        assert any("auto-set oppositeDirection" in n for n in notes)

    def test_remove_on_plane_keeps_direction(self):
        payload, notes = ops.plan_extrude(
            sketch_feature_id="sk1", depth=1.0, operation_type="REMOVE", sketch_on_face=False,
        )
        assert _param(payload, "oppositeDirection")["value"] is False
        assert notes == []

    def test_forced_direction_wins(self):
        payload, notes = ops.plan_extrude(
            sketch_feature_id="sk1", depth=1.0, operation_type="REMOVE",
            sketch_on_face=True, force_opposite_direction=False,
        )
        assert _param(payload, "oppositeDirection")["value"] is False
        assert any("forceOppositeDirection" in n for n in notes)


class TestSketchIsOnFace:
    @pytest.mark.asyncio
    async def test_default_plane(self):
        assert await ops.sketch_is_on_face(_partstudio(["JDC"]), "d", "w", "e", "sk1") is False

    @pytest.mark.asyncio
    async def test_picked_face(self):
        assert await ops.sketch_is_on_face(_partstudio(["JHD"]), "d", "w", "e", "sk1") is True

    @pytest.mark.asyncio
    async def test_lookup_error_is_false(self):
        ps = Mock()
        ps.get_features = AsyncMock(side_effect=RuntimeError("boom"))
        assert await ops.sketch_is_on_face(ps, "d", "w", "e", "sk1") is False


class TestCreateExtrude:
    @pytest.mark.asyncio
    @patch("onshape_mcp.ops.extrude.apply_feature_and_check", new_callable=AsyncMock)
    async def test_remove_looks_up_face(self, mock_apply):
        mock_apply.return_value = _ok_result()
        ps = _partstudio(["JHD"])
        op = await ops.create_extrude(
            Mock(), ps, "d", "w", "e",
            sketch_feature_id="sk1", depth=2.0, operation_type="REMOVE",
        )
        ps.get_features.assert_awaited_once()
        payload = mock_apply.await_args[0][4]
        assert _param(payload, "oppositeDirection")["value"] is True
        assert op.result.ok and op.notes

    @pytest.mark.asyncio
    @patch("onshape_mcp.ops.extrude.apply_feature_and_check", new_callable=AsyncMock)
    async def test_known_face_skips_lookup(self, mock_apply):
        """Callers that already know the sketch plane save the get_features request."""
        mock_apply.return_value = _ok_result()
        ps = _partstudio(["JHD"])
        await ops.create_extrude(
            Mock(), ps, "d", "w", "e",
            sketch_feature_id="sk1", depth=2.0, operation_type="REMOVE", sketch_on_face=True,
        )
        ps.get_features.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("onshape_mcp.ops.extrude.apply_feature_and_check", new_callable=AsyncMock)
    async def test_new_never_looks_up(self, mock_apply):
        mock_apply.return_value = _ok_result()
        ps = _partstudio(["JHD"])
        await ops.create_extrude(Mock(), ps, "d", "w", "e", sketch_feature_id="sk1", depth=2.0)
        ps.get_features.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("onshape_mcp.ops.extrude.apply_feature_and_check", new_callable=AsyncMock)
    async def test_bad_end_type_spends_no_requests(self, mock_apply):
        ps = _partstudio(["JHD"])
        with pytest.raises(ValueError, match="endType"):
            await ops.create_extrude(
                Mock(), ps, "d", "w", "e",
                sketch_feature_id="sk1", depth=2.0, operation_type="REMOVE", end_type="NOPE",
            )
        ps.get_features.assert_not_awaited()
        mock_apply.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("onshape_mcp.ops.extrude.apply_feature_and_check", new_callable=AsyncMock)
    async def test_track_changes_passed_through(self, mock_apply):
        mock_apply.return_value = _ok_result()
        await ops.create_extrude(
            Mock(), Mock(), "d", "w", "e", sketch_feature_id="sk1", depth=2.0, track_changes=False,
        )
        assert mock_apply.await_args.kwargs["track_changes"] is False
