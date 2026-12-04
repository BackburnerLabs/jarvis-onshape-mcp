"""Onshape-style default names for mates and connectors. [bbl-patch]"""

from onshape_mcp.analysis.default_names import (
    DefaultNamer,
    feature_names,
    mate_base_name,
)
from onshape_mcp.builders.mate import MateType


def _definition(*names, nested=False):
    feats = [{"featureType": "mate", "featureData": {"name": n}} for n in names]
    return {"rootAssembly": {"features": feats}} if nested else {"features": feats}


def test_numbers_continue_after_highest_existing():
    namer = DefaultNamer.from_definition(_definition("Fastened 1", "Fastened 4", "Slider 2"))
    assert namer.mate("FASTENED") == "Fastened 5"
    assert namer.mate("FASTENED") == "Fastened 6"
    assert namer.mate(MateType.SLIDER) == "Slider 3"
    assert namer.mate("REVOLUTE") == "Revolute 1"


def test_connectors_and_custom_names_ignored():
    namer = DefaultNamer.from_definition(
        _definition("MC abc123 Z", "Mate connector 2", "Bracket to rail", nested=True)
    )
    assert namer.connector() == "Mate connector 3"
    assert namer.next("Group") == "Group 1"


def test_base_names_and_empty_definition():
    assert mate_base_name("PIN_SLOT") == "Pin slot"
    assert mate_base_name(MateType.CYLINDRICAL) == "Cylindrical"
    assert feature_names(None) == []
    assert DefaultNamer().mate("FASTENED") == "Fastened 1"
