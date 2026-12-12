import math

import pytest

from sandbox.profile_tube import profile_tube_mass

VALID = dict(width_mm=60, height_mm=40, wall_mm=3, length_mm=1000, density_kg_m3=7850.0)


@pytest.mark.parametrize(
    "w,h,t,expected",
    [(60, 40, 3, 4.4274), (40, 40, 3, 3.4854)],
)
def test_default_density(w, h, t, expected):
    assert profile_tube_mass(w, h, t, 1000) == pytest.approx(expected, rel=1e-9)


def test_explicit_density():
    # площадь 564 мм², длина 2000 мм, плотность 2700
    assert profile_tube_mass(60, 40, 3, 2000, 2700) == pytest.approx(564 * 2000 * 2700 * 1e-9)


def test_float_args():
    assert profile_tube_mass(60.0, 40.0, 3.0, 1000.0) == pytest.approx(4.4274)


@pytest.mark.parametrize("wall", [10, 10.0, 10.5, 25])
def test_wall_too_thick(wall):
    with pytest.raises(ValueError):
        profile_tube_mass(60, 20, wall, 1000)


def test_wall_equal_half_square():
    with pytest.raises(ValueError):
        profile_tube_mass(40, 40, 20, 1000)


def test_no_overflow_in_intermediate_sum():
    result = profile_tube_mass(1e308, 1e308, 1e-308, 1000)
    assert math.isfinite(result)
    assert result == pytest.approx(4 * 1000 * 7850.0 * 1e-9, rel=1e-6)


def test_no_overflow_in_final_product():
    result = profile_tube_mass(1e150, 1e150, 1e149, 1e9, 1)
    assert math.isfinite(result)
    assert result == pytest.approx(3.6e299, rel=1e-9)


BAD = [0, -1, math.nan, math.inf, -math.inf, "5", True, False]


@pytest.mark.parametrize("name", list(VALID))
@pytest.mark.parametrize("bad", BAD, ids=repr)
def test_invalid_argument(name, bad):
    kwargs = dict(VALID)
    kwargs[name] = bad
    with pytest.raises(ValueError):
        profile_tube_mass(**kwargs)
