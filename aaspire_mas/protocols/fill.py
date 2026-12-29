"""Whether a container holds what its product asks for, by its weight, and how much is missing (29 Dec 2026).

The filling module says what it weighed (``FillWeight``, g: the content, the scale tared with the container on it). What
that means is the product's: its required Filling states the volume, the liquid's density and the weights it accepts. The
unit's agent judges, in the vocabulary's words (``lab:FillResult``): **InTolerance**; **Underfilled**, below it, which can
be put right by a dose of what is missing (the vocabulary's Topping up); **OutOfTolerance**, above it, which cannot, or
still short after the doses the product allows. So plan D77 (7), decided for a rework and left for later there: an
underfilled vial is topped up at most twice, then rejected.

A dose of what is missing is the same capability asked for with that volume: the module tares with the container on the
scale, so it needs no skill of its own, and each of its weights adds to those before.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass

LAB = "https://smartproductionlab.aau.dk/semantics/"
RESULT, WEIGHT, VOLUME = "FillResult", "FillWeight", "FillVolume"
ADDED, TOP_UP = "AddedWeight", "TopUp"                    # beside a top-up's result: what this dose weighed, and which it was
IN_TOLERANCE, UNDERFILLED, OUT_OF_TOLERANCE = LAB + "InTolerance", LAB + "Underfilled", LAB + "OutOfTolerance"


@dataclass(frozen=True)
class Fill:
    """What a product asks of its fill."""
    volume: float                                         # mL
    least: float                                          # g
    most: float
    density: float = 1.0                                  # g/mL

    def result(self, weight: float) -> str:
        return UNDERFILLED if weight < self.least - 1e-9 else OUT_OF_TOLERANCE if weight > self.most + 1e-9 else IN_TOLERANCE

    def missing(self, weight: float) -> float:
        """The mL to dose so that it holds what was asked for (its volume's weight, where that is accepted)."""
        wanted = min(max(self.volume * self.density, self.least), self.most)
        return round(max(0.0, wanted - weight) / self.density, 3)


def _element(elements, name: str) -> dict | None:
    """The first element called ``name``, wherever in ``elements`` it is; of a property's collection, its Value."""
    for e in elements if isinstance(elements, list) else ():
        if not isinstance(e, dict):
            continue
        if e.get("idShort") == name:
            inside = e.get("value")
            return next((v for v in inside if v.get("idShort") == "Value"), None) if isinstance(inside, list) else e
        if (found := _element(e.get("value"), name)) is not None:
            return found
    return None


def _number(element: dict | None, key: str = "value") -> float | None:
    try:
        return float((element or {}).get(key))
    except (TypeError, ValueError):
        return None


def volume_of(elements: list[dict]) -> float | None:
    return _number(_element(elements, VOLUME))


def fill_of(elements: list[dict]) -> Fill | None:
    """What a step's elements ask of the fill: its volume, and the weights it accepts (``FillWeight``, a range; without one the
    volume give or take ``AbsoluteFillError``). None where they do not say both."""
    volume, density = volume_of(elements), _number(_element(elements, "Density")) or 1.0
    accepted, error = _element(elements, WEIGHT), _element(elements, "AbsoluteFillError")
    least, most = _number(accepted, "min"), _number(accepted, "max")
    if volume is not None and (least is None or most is None):
        off = _number(error, "max") if _number(error, "max") is not None else _number(error)
        if off is not None:
            least, most = (volume - off) * density, (volume + off) * density
    return None if volume is None or least is None or most is None else Fill(volume, least, most, density)


def asking(elements: list[dict], volume: float) -> list[dict]:
    """The same step asked for with another volume."""
    found = copy.deepcopy(elements)
    _element(found, VOLUME)["value"] = str(volume)
    return found


def of_product(fill: Fill) -> list[dict]:
    """``fill`` as elements beside a step asked for by its skill's name (the line without AASs)."""
    def prop(name, value):
        return {"modelType": "Property", "idShort": name, "valueType": "xs:double", "value": str(value)}
    return [prop(VOLUME, fill.volume), prop("Density", fill.density),
            {"modelType": "Range", "idShort": WEIGHT, "valueType": "xs:double", "min": str(fill.least), "max": str(fill.most)}]
