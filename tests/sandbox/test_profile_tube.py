import math
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "sandbox"))

from profile_tube import profile_tube_mass  # noqa: E402

VALID = dict(width_mm=60, height_mm=40, wall_mm=3, length_mm=1000, density_kg_m3=7850.0)


def call(**over):
    args = dict(VALID)
    args.update(over)
    return profile_tube_mass(**args)


def test_reference_rectangle():
    assert call() == pytest.approx(4.4274, rel=1e-9)


def test_reference_square():
    assert call(width_mm=40) == pytest.approx(3.4854, rel=1e-9)


def test_default_density():
    assert profile_tube_mass(60, 40, 3, 1000) == call()


def test_explicit_density():
    assert call(density_kg_m3=2700) == pytest.approx(564 * 1000 * 2700 * 1e-9)


@pytest.mark.parametrize("wall", [20, 20.0, 25, 100])
def test_geometry_violation(wall):
    with pytest.raises(ValueError, match=r"wall_mm: удвоенная толщина .* строго меньше меньшей стороны"):
        call(wall_mm=wall)


@pytest.mark.parametrize(
    "name,bad",
    [("width_mm", 0), ("height_mm", -1), ("wall_mm", math.nan), ("length_mm", math.inf), ("density_kg_m3", -5)],
)
def test_range_message_has_range(name, bad):
    with pytest.raises(ValueError, match=rf"{name}: .*допустимого диапазона .*–"):
        call(**{name: bad})


@pytest.mark.parametrize("name", list(VALID))
@pytest.mark.parametrize(
    "bad",
    [0, -1, -0.5, math.nan, math.inf, -math.inf, "5", True, False, 10**400, 1e-308, None],
)
def test_invalid_values(name, bad):
    with pytest.raises(ValueError, match=name):
        call(**{name: bad})


@pytest.mark.parametrize(
    "name,low,high",
    [
        ("width_mm", 1, 1000),
        ("height_mm", 1, 1000),
        ("wall_mm", 0.1, 200),
        ("length_mm", 1, 24000),
        ("density_kg_m3", 100, 23000),
    ],
)
def test_range_bounds(name, low, high):
    base = dict(width_mm=1000, height_mm=1000, wall_mm=3, length_mm=1000, density_kg_m3=7850.0)
    base[name] = low
    if name in ("width_mm", "height_mm"):
        base["wall_mm"] = 0.1
    assert profile_tube_mass(**base) > 0
    base[name] = high
    if name == "wall_mm":
        base["width_mm"] = base["height_mm"] = 1000
    assert profile_tube_mass(**base) > 0
    for outside in (low * 0.99, high * 1.01):
        base[name] = outside
        with pytest.raises(ValueError, match=name):
            profile_tube_mass(**base)
