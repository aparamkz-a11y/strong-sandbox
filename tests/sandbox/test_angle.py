import pytest

from sandbox.angle import angle_mass


def test_control():
    assert angle_mass(50, 5, 1000) == pytest.approx(3.72875)


def test_custom_density():
    assert angle_mass(50, 5, 1000, density=8000) == pytest.approx(3.8)


@pytest.mark.parametrize("args", [
    (0, 5, 1000), (-50, 5, 1000),
    (50, 0, 1000), (50, -5, 1000),
    (50, 5, 0), (50, 5, -1000),
    (50, 50, 1000), (50, 60, 1000),
])
def test_invalid(args):
    with pytest.raises(ValueError):
        angle_mass(*args)
