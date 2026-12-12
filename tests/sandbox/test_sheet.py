import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sandbox.sheet import sheet_mass  # noqa: E402

VALID = {
    "length_mm": 2000,
    "width_mm": 1000,
    "thickness_mm": 3,
    "density_kg_m3": 7850.0,
}


def test_default_density():
    assert sheet_mass(2000, 1000, 3) == pytest.approx(47.1)


def test_custom_density():
    assert sheet_mass(2000, 1000, 3, 2700) == pytest.approx(16.2)


def test_huge_int_without_overflow():
    assert sheet_mass(10**309, 1, 1, 1e-308) == pytest.approx(1e-8)


@pytest.mark.parametrize("name", list(VALID))
@pytest.mark.parametrize(
    "bad",
    [0, -1, float("nan"), float("inf"), float("-inf"), "5", True, False],
)
def test_invalid(name, bad):
    kwargs = dict(VALID)
    kwargs[name] = bad
    with pytest.raises(ValueError):
        sheet_mass(**kwargs)
