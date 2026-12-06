import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from sandbox.metal import (pipe_weight, rod_weight, sheet_weight,
                           square_tube_weight)


def test_rod_reference():
    assert rod_weight(20, 1000) == pytest.approx(2.47, abs=0.005)


def test_square_tube_reference():
    assert square_tube_weight(40, 2, 1000) == pytest.approx(2.39, abs=0.005)


def test_new_density_doubles():
    assert rod_weight(20, 1000, density=15700) == pytest.approx(
        2 * rod_weight(20, 1000))
    assert square_tube_weight(40, 2, 1000, density=15700) == pytest.approx(
        2 * square_tube_weight(40, 2, 1000))


@pytest.mark.parametrize("args", [(0, 10), (-1, 10), (10, 0), (10, -1)])
def test_rod_invalid(args):
    with pytest.raises(ValueError):
        rod_weight(*args)


@pytest.mark.parametrize("args", [
    (0, 2, 10), (-40, 2, 10), (40, 0, 10), (40, -2, 10), (40, 2, 0),
    (40, 2, -1), (40, 20, 1000), (40, 25, 1000),
])
def test_square_tube_invalid(args):
    with pytest.raises(ValueError):
        square_tube_weight(*args)


def test_sheet_reference():
    assert sheet_weight(2, 1250, 2500) == pytest.approx(49.0625)


def test_pipe_reference():
    assert pipe_weight(57, 3.5, 1000) == pytest.approx(4.618, abs=0.001)


def test_density_doubles():
    assert sheet_weight(2, 1250, 2500, density=15700) == pytest.approx(
        2 * sheet_weight(2, 1250, 2500))
    assert pipe_weight(57, 3.5, 1000, density=15700) == pytest.approx(
        2 * pipe_weight(57, 3.5, 1000))


@pytest.mark.parametrize("args", [
    (0, 10, 10), (-1, 10, 10), (1, 0, 10), (1, -1, 10), (1, 10, 0), (1, 10, -1),
])
def test_sheet_invalid(args):
    with pytest.raises(ValueError):
        sheet_weight(*args)


@pytest.mark.parametrize("args", [
    (0, 1, 10), (-5, 1, 10), (20, 0, 10), (20, -1, 10), (20, 1, 0), (20, 1, -1),
    (20, 10, 10), (20, 11, 10),
])
def test_pipe_invalid(args):
    with pytest.raises(ValueError):
        pipe_weight(*args)
