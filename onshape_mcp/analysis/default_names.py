"""Onshape-style default names for assembly features. [bbl-patch]

The Onshape UI names a new mate after its type and the next free number in
the assembly ("Fastened 1", "Slider 2", "Mate connector 3"). Tools use these
names whenever the caller gives none, instead of inventing their own.
"""

import re
from typing import Any, Dict, Iterable, Optional

# Mate type enum value -> the base name the Onshape UI uses.
MATE_BASE_NAMES: Dict[str, str] = {
    "FASTENED": "Fastened",
    "REVOLUTE": "Revolute",
    "SLIDER": "Slider",
    "CYLINDRICAL": "Cylindrical",
    "PLANAR": "Planar",
    "BALL": "Ball",
    "PIN_SLOT": "Pin slot",
    "PARALLEL": "Parallel",
}
MATE_CONNECTOR = "Mate connector"
GROUP = "Group"

# includeMateFeatures makes the definition list mates, groups and connectors.
DEFINITION_PARAMS = {"includeMateFeatures": "true", "includeMateConnectors": "true"}


def mate_base_name(mate_type: Any) -> str:
    """Base name for a mate type given as an enum member or its string value."""
    key = str(getattr(mate_type, "value", mate_type)).upper()
    return MATE_BASE_NAMES.get(key, key.replace("_", " ").capitalize())


def feature_names(definition: Optional[Dict[str, Any]]) -> list:
    """Names of every feature in an assembly definition, at any level it lists."""
    if not definition:
        return []
    features = list(definition.get("features") or [])
    features += (definition.get("rootAssembly") or {}).get("features") or []
    names = []
    for f in features:
        if not isinstance(f, dict):
            continue
        name = (f.get("featureData") or {}).get("name") or f.get("name")
        if name:
            names.append(name)
    return names


class DefaultNamer:
    """Hands out "<Base> N" names, numbering after the highest N already used."""

    def __init__(self, existing: Iterable[str] = ()):
        self._next: Dict[str, int] = {}
        self._existing = list(existing)

    @classmethod
    def from_definition(cls, definition: Optional[Dict[str, Any]]) -> "DefaultNamer":
        return cls(feature_names(definition))

    def next(self, base: str) -> str:
        if base not in self._next:
            pattern = re.compile(rf"^{re.escape(base)} (\d+)$", re.IGNORECASE)
            used = [int(m.group(1)) for n in self._existing if (m := pattern.match(n.strip()))]
            self._next[base] = max(used, default=0) + 1
        n = self._next[base]
        self._next[base] = n + 1
        return f"{base} {n}"

    def mate(self, mate_type: Any) -> str:
        return self.next(mate_base_name(mate_type))

    def connector(self) -> str:
        return self.next(MATE_CONNECTOR)
