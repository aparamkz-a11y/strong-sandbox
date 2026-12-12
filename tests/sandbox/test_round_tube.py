import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sandbox.round_tube import round_tube_mass  # noqa: E402

BASE = [60, 3, 1000, 7850.0]
NAMES = ["outer_diameter_mm", "wall_mm", "length_mm", "density_kg_m3"]
BAD = [0, -1, float("nan"), float("inf"), float("-inf"), "5", True, False, None]


def test_default_density():
    # точное значение по формуле ~4,2171169; эталон округлён до 4,21712
    assert round_tube_mass(60, 3, 1000) == pytest.approx(4.21712, abs=1e-5)
    assert round_tube_mass(60, 3, 1000) == math.pi * 3 * 57 * 1000 * 7850.0 * 1e-9


def test_explicit_density():
    assert round_tube_mass(60, 3, 1000, 1000) == pytest.approx(0.537212, abs=1e-6)


def test_fractional_sizes():
    got = round_tube_mass(33.7, 2.5, 600.5, 7800.5)
    assert got == pytest.approx(math.pi * 2.5 * 31.2 * 600.5 * 7800.5 * 1e-9)


def test_wall_boundary():
    assert round_tube_mass(60, 29.9, 1000) > 0
    with pytest.raises(ValueError):
        round_tube_mass(60, 30, 1000)
    with pytest.raises(ValueError):
        round_tube_mass(60, 31, 1000)


@pytest.mark.parametrize("idx", range(4), ids=NAMES)
@pytest.mark.parametrize("bad", BAD, ids=repr)
def test_invalid_argument(idx, bad):
    args = list(BASE)
    args[idx] = bad
    with pytest.raises(ValueError):
        round_tube_mass(*args)


def test_huge_int_with_tiny_length_no_overflow():
    # промежуточное произведение вышло бы за диапазон float, итог представим
    result = round_tube_mass(10**400, 1, 1e-200)
    assert result == pytest.approx(2.46615e195, rel=1e-4)


def test_result_beyond_float_range_returns_inf():
    # допустимые входы, масса превышает диапазон float: исключения быть не должно
    result = round_tube_mass(10**400, 1, 1)
    assert isinstance(result, float)
    assert result == math.inf
