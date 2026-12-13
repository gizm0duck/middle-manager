"""One time budget over a piece of work made of many git commands.

The forge check at the end of a turn (:mod:`middle_manager.worker_push`) runs
dozens of git commands, each with its own limit; without a limit over the whole,
a busy forge held a turn at "finishing" for over an hour. A :class:`Budget` is a
stopwatch on the monotonic clock that runs only while the work it limits runs
(:meth:`Budget.running`), so what a caller does between two uses of it (the
auto-commit, mm's own push with its own limit, a hook) neither spends it nor is
cut by it. Inside it, every git command gets the smaller of its own limit and
what is left (:func:`limit`); once nothing is left, a command is not started at
all (:class:`OutOfTime`). There is no smaller cap per command: a forge read that
needs longer than some flat cap would then never succeed at any budget, and
raising the repository's budget would not help a slow forge.
"""

from __future__ import annotations

import contextlib
import contextvars
import subprocess
import time
from collections.abc import Callable, Iterator


class OutOfTime(subprocess.TimeoutExpired):
    """The budget was spent before a command could start, so it was not run.

    A :class:`subprocess.TimeoutExpired`, so a caller that already takes a cut
    command as "not read" takes this one the same way.
    """

    def __init__(self, cmd: object = "git") -> None:
        super().__init__(cmd, 0)

    def __str__(self) -> str:
        return "the check's time ran out before git could run"


class Budget:
    """``seconds`` of work, counted only while :meth:`running`."""

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.seconds = max(0.0, float(seconds))
        self._clock = clock
        self._spent = 0.0
        self._since: float | None = None
        self._depth = 0

    def spent(self) -> float:
        """The seconds counted so far."""
        running = self._clock() - self._since if self._since is not None else 0.0
        return self._spent + running

    def left(self) -> float:
        return self.seconds - self.spent()

    def out(self) -> bool:
        """Whether nothing is left: no more work starts under this budget."""
        return self.left() <= 0

    def limit(self, cap: float) -> float:
        """The limit of one command: its own limit ``cap``, or what is left if that is less.

        Raises :class:`OutOfTime` when nothing is left.
        """
        left = self.left()
        if left <= 0:
            raise OutOfTime()
        return min(float(cap), left)

    @contextlib.contextmanager
    def running(self) -> Iterator[Budget]:
        """Count the time spent inside, and make this the budget :func:`limit` reads."""
        token = _CURRENT.set(self)
        if self._depth == 0:
            self._since = self._clock()
        self._depth += 1
        try:
            yield self
        finally:
            self._depth -= 1
            if self._depth == 0 and self._since is not None:
                self._spent += self._clock() - self._since
                self._since = None
            _CURRENT.reset(token)


_CURRENT: contextvars.ContextVar[Budget | None] = contextvars.ContextVar(
    "middle_manager_time_budget", default=None
)


def current() -> Budget | None:
    """The budget running in this thread, or None."""
    return _CURRENT.get()


def limit(cap: float) -> float:
    """``cap`` outside a running budget; inside one, :meth:`Budget.limit`."""
    budget = _CURRENT.get()
    return float(cap) if budget is None else budget.limit(cap)
