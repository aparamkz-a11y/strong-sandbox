import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from sandbox.metal import pipe_weight, sheet_weight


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
