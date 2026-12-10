"""Hosted cost qualification for the vector checkpoint design (manual CI dispatch only)."""
from __future__ import annotations

import os

import pytest

pytest.importorskip("usearch")

# Load work runs on hosted runners, never on a developer machine or in ordinary PR checks.
pytestmark = pytest.mark.skipif(
    os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch", reason="manual CI dispatch only",
)


def test_vector_checkpoint_cost_at_26k_and_260k(capsys, record_property):
    from evals.vector_checkpoint_cost import main

    assert main(["--entries", "26000", "260000"]) == 0
    # xdist drops worker output; the junit artifact keeps the measurements.
    for line in capsys.readouterr().out.splitlines():
        if line.startswith("VECTOR_COST_RESULTS "):
            record_property("vector_cost_results", line.removeprefix("VECTOR_COST_RESULTS "))
