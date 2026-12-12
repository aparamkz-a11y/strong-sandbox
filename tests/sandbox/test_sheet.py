import math
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "sandbox"))

from sheet import sheet_mass  # noqa: E402

NAMES = ["length_mm", "width_mm", "thickness_mm", "density_kg_m3"]
BASE = {"length_mm": 2000, "width_mm": 1000, "thickness_mm": 3, "density_kg_m3": 7850.0}
LIMITS = {
    "length_mm": (1, 12000),
    "width_mm": (1, 4000),
    "thickness_mm": (0.1, 200),
    "density_kg_m3": (1000, 23000),
}


def call(**over):
    args = dict(BASE)
    args.update(over)
    return sheet_mass(**args)


def test_default_density():
    assert sheet_mass(2000, 1000, 3) == pytest.approx(47.1)


def test_aluminium_density():
    assert sheet_mass(2000, 1000, 3, 2700) == pytest.approx(16.2)


BAD = [
    0,
    -1,
    float("nan"),
    float("inf"),
    float("-inf"),
    "5",
    True,
    False,
    10**400,
    1e-308,
]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("bad", BAD, ids=repr)
def test_invalid_values(name, bad):
    with pytest.raises(ValueError, match=name):
        call(**{name: bad})


@pytest.mark.parametrize("name", NAMES)
def test_just_above_upper_bound(name):
    high = LIMITS[name][1]
    with pytest.raises(ValueError, match=name):
        call(**{name: math.nextafter(high, math.inf)})


@pytest.mark.parametrize("name", NAMES)
def test_just_below_lower_bound(name):
    low = LIMITS[name][0]
    with pytest.raises(ValueError, match=name):
        call(**{name: math.nextafter(low, 0)})


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("idx", [0, 1])
def test_bounds_inclusive(name, idx):
    value = LIMITS[name][idx]
    result = call(**{name: value})
    assert result > 0 and math.isfinite(result)
