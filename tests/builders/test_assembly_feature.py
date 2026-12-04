"""Tests for the generic assembly-feature builder. [bbl-patch]"""

import pytest

from onshape_mcp.builders.assembly_feature import (
    build_assembly_feature,
    build_assembly_group,
    build_occurrence_query,
)


def test_occurrence_query_variants():
    assert build_occurrence_query({"occurrence": ["a", "b"]}) == {
        "btType": "BTMIndividualOccurrenceQuery-626", "path": ["a", "b"],
    }
    q = build_occurrence_query({"occurrence": ["a"], "deterministicIds": ["JHK"]})
    assert q["btType"] == "BTMIndividualQueryWithOccurrence-811"
    assert q["deterministicIds"] == ["JHK"]
    q = build_occurrence_query({"occurrence": ["a"], "deterministicIds": ["JHK"], "inference": "CENTROID"})
    assert q["btType"] == "BTMInferenceQueryWithOccurrence-1083"
    q = build_occurrence_query({"mateConnector": "Fmc1"})
    assert q == {"btType": "BTMFeatureQueryWithOccurrence-157", "featureId": "Fmc1", "path": [], "queryData": ""}
    with pytest.raises(ValueError):
        build_occurrence_query({"deterministicIds": ["x"]})


def test_generic_feature_mixes_native_and_occurrence_params():
    payload = build_assembly_feature(
        "mateGroup", "Group 1",
        [
            {"id": "occurrencesQuery", "type": "occurrenceQuery", "queries": [{"occurrence": ["i1"]}, {"occurrence": ["i2"]}]},
            {"id": "flag", "type": "boolean", "value": True},
        ],
        bt_type="BTMMateGroup-65",
    )
    f = payload["feature"]
    assert f["btType"] == "BTMMateGroup-65"
    assert f["featureType"] == "mateGroup"
    occ, flag = f["parameters"]
    assert occ["btType"] == "BTMParameterQueryWithOccurrenceList-67"
    assert len(occ["queries"]) == 2
    assert flag == {"btType": "BTMParameterBoolean-144", "value": True, "parameterId": "flag"}


def test_group_payload_matches_ui_built_group():
    # Shape read back from a Group made in the Onshape UI (2026-12-03).
    f = build_assembly_group("Stack A", [["s1"], ["s2"], ["f1"]])["feature"]
    assert f["btType"] == "BTMMateGroup-65"
    assert f["featureType"] == "mateGroup"
    (param,) = f["parameters"]
    assert param["parameterId"] == "occurrencesQuery"
    assert param["btType"] == "BTMParameterQueryWithOccurrenceList-67"
    assert [q["path"] for q in param["queries"]] == [["s1"], ["s2"], ["f1"]]
    assert all(q["btType"] == "BTMIndividualOccurrenceQuery-626" for q in param["queries"])


def test_group_needs_two_occurrences():
    with pytest.raises(ValueError):
        build_assembly_group("x", [["only"]])


def test_slider_limits_use_nullable_quantity():
    # Mate limits are BTMParameterNullableQuantity-807; a plain quantity 400s. [bbl-patch]
    f = build_assembly_feature(
        "mate", "Lift",
        [
            {"id": "mateType", "type": "enum", "enumName": "Mate type", "value": "SLIDER"},
            {"id": "limitsEnabled", "type": "boolean", "value": True},
            {"id": "limitZMin", "type": "nullableQuantity", "expression": "-10 mm"},
            {"id": "limitZMax", "type": "nullableQuantity", "isNull": True},
        ],
        bt_type="BTMMate-64",
    )["feature"]
    _, _, zmin, zmax = f["parameters"]
    assert zmin["btType"] == "BTMParameterNullableQuantity-807"
    assert zmin["expression"] == "-10 mm" and zmin["isNull"] is False
    assert zmax["isNull"] is True and zmax["expression"] == ""
