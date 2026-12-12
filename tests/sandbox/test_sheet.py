import pytest

from sandbox.sheet import sheet_mass

NAMES = ["length_mm", "width_mm", "thickness_mm", "density_kg_m3"]
VALID = {"length_mm": 2000, "width_mm": 1000, "thickness_mm": 3, "density_kg_m3": 7850.0}
BAD = [0, -1, float("nan"), float("inf"), float("-inf"), "5", True]


def test_default_density():
    assert sheet_mass(2000, 1000, 3) == pytest.approx(47.1)


def test_custom_density():
    assert sheet_mass(2000, 1000, 3, 2700) == pytest.approx(16.2)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("bad", BAD, ids=repr)
def test_invalid_argument(name, bad):
    kwargs = dict(VALID)
    kwargs[name] = bad
    with pytest.raises(ValueError):
        sheet_mass(**kwargs)
