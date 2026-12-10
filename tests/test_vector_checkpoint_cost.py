"""Hosted cost qualification for the vector checkpoint design (manual CI dispatch only)."""
from __future__ import annotations

import os

import pytest

pytest.importorskip("usearch")

# Load work runs on hosted runners, never on a developer machine or in ordinary PR checks.
pytestmark = pytest.mark.skipif(
    os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch", reason="manual CI dispatch only",
)


def test_vector_checkpoint_cost_at_26k_and_260k(capsys):
    from evals.vector_checkpoint_cost import main

    assert main(["--entries", "26000", "260000"]) == 0
    with capsys.disabled():
        print(capsys.readouterr().out)
