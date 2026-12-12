import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sandbox.profile_tube import profile_tube_mass  # noqa: E402

VALID = {
    "width_mm": 60,
    "height_mm": 40,
    "wall_mm": 3,
    "length_mm": 1000,
    "density_kg_m3": 7850.0,
}


def test_rectangular_default_density():
    assert profile_tube_mass(60, 40, 3, 1000) == pytest.approx(4.4274, abs=1e-4)


def test_square_default_density():
    assert profile_tube_mass(40, 40, 3, 1000) == pytest.approx(3.4854, abs=1e-4)


def test_explicit_density():
    assert profile_tube_mass(60, 40, 3, 1000, 2700) == pytest.approx(1.5228, abs=1e-4)


def test_float_arguments():
    assert profile_tube_mass(60.0, 40.0, 3.0, 1000.0) == pytest.approx(4.4274, abs=1e-4)


@pytest.mark.parametrize("wall", [20, 20.0, 21, 25.5])
def test_wall_too_thick(wall):
    with pytest.raises(ValueError):
        profile_tube_mass(60, 40, wall, 1000)


@pytest.mark.parametrize("name", list(VALID))
@pytest.mark.parametrize(
    "bad", [0, -1, -0.5, math.nan, math.inf, -math.inf, "5", True, False],
    ids=repr,
)
def test_invalid_argument(name, bad):
    args = dict(VALID)
    args[name] = bad
    with pytest.raises(ValueError):
        profile_tube_mass(**args)
