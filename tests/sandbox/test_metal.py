import pytest

from sandbox.metal import round_tube_weight, sheet_weight


def test_sheet_default():
    assert sheet_weight(2, 1250, 2500) == pytest.approx(49.0625, abs=1e-6)


def test_tube_default():
    assert round_tube_weight(57, 3.5, 1000) == pytest.approx(4.618, abs=1e-3)


def test_other_density():
    assert sheet_weight(2, 1250, 2500, 3925) == pytest.approx(sheet_weight(2, 1250, 2500) / 2)
    assert round_tube_weight(57, 3.5, 1000, 3925) == pytest.approx(round_tube_weight(57, 3.5, 1000) / 2)


@pytest.mark.parametrize("bad", [0, -1])
@pytest.mark.parametrize("pos", [0, 1, 2])
def test_sheet_invalid(pos, bad):
    args = [2, 1250, 2500]
    args[pos] = bad
    with pytest.raises(ValueError):
        sheet_weight(*args)


@pytest.mark.parametrize("bad", [0, -1])
@pytest.mark.parametrize("pos", [0, 1, 2])
def test_tube_invalid(pos, bad):
    args = [57, 3.5, 1000]
    args[pos] = bad
    with pytest.raises(ValueError):
        round_tube_weight(*args)


@pytest.mark.parametrize("wall", [28.5, 30])
def test_tube_wall_too_thick(wall):
    with pytest.raises(ValueError):
        round_tube_weight(57, wall, 1000)


@pytest.mark.parametrize("density", [0, -7850])
def test_invalid_density(density):
    with pytest.raises(ValueError):
        sheet_weight(2, 1250, 2500, density)
    with pytest.raises(ValueError):
        round_tube_weight(57, 3.5, 1000, density)
