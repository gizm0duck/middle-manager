"""A worker's process group is checked by its leader's pid, and a pid that vanishes is not one.

Both checks ask first whether the pid is alive and then which process group it
leads. The process can end between the two questions, or belong to another user,
and ``os.getpgid`` then raises: the answer is "not a live worker", never an error.
On a quiet machine a test almost never lands in that window, so whether those
lines run used to depend on timing (they ran in every one-process run and in no
parallel one); here the window is made to happen.
"""

from __future__ import annotations

import os

import pytest

from middle_manager.supervisor import core, procs


@pytest.fixture(params=[ProcessLookupError, PermissionError])
def getpgid_raises(request, monkeypatch):
    """``os.getpgid`` raising as it does for a process that ended or is not ours."""

    def getpgid(pid: int) -> int:
        raise request.param(f"no process group for {pid}")

    monkeypatch.setattr(os, "getpgid", getpgid)
    return request.param


def test_the_supervisors_group_check_calls_a_vanished_leader_dead(getpgid_raises) -> None:
    # This process is alive, so the check reaches the process-group question.
    assert core._pid_alive(os.getpid())
    assert core._worker_group_alive(os.getpid()) is False


def test_leads_group_says_no_for_a_leader_that_vanished(getpgid_raises) -> None:
    assert procs.leads_group(os.getpid()) is False
