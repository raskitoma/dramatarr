"""Per-run context handed to source adapters."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from app.fetch.client import Fetcher


@dataclass
class RunContext:
    fetcher: Fetcher
    #: 0 means uncapped. Held at 50 while parsers are being proven.
    max_items: int = 0
    watermark: str | None = None
    #: Adapter scratch space. DramaBox keeps its rotating buildId and category
    #: list here; nothing outside the adapter reads it.
    state: dict = field(default_factory=dict)
    on_progress: Callable[[int, int | None, str | None], None] | None = None
    #: external_ids this source already holds and saw recently enough that an
    #: INCREMENTAL run should not re-fetch them. Filled by the catalogue job.
    #: None and empty are different answers: None means nobody looked, and
    #: adapters then fall back to the watermark; an empty set means the
    #: database was asked and holds nothing fresh, so everything listed is due
    #: -- falling back to the watermark there would skip every stale title
    #: after an outage, or with the freshness window switched off.
    known_ids: set[str] | None = None
    #: external_ids this source holds that are NOT fresh, mapped to their place
    #: in the refresh queue: 0 is the title seen longest ago. An id in neither
    #: this nor `known_ids` has never been seen at all. None means nobody
    #: looked.
    stale_order: dict[str, int] | None = None
    #: Wall-clock budget for the run. None (or 0) means unlimited.
    max_runtime_seconds: float | None = None
    started_monotonic: float = field(default_factory=time.monotonic)
    #: Latched the first time a check finds the budget spent, so the runner can
    #: tell "stopped because it ran out of time" from "was cancelled" -- and so
    #: a job that finished on its own just past the deadline is not failed
    #: retroactively by a check made after the work was done.
    timed_out: bool = False
    #: Set by the catalogue job when discovery handed over `max_items` refs:
    #: the run stopped at the cap, not at the end of what the source lists, so
    #: it may not move the watermark past titles it never reached.
    cap_reached: bool = False

    _cancelled: bool = False
    _new_watermark: str | None = None

    def set_watermark(self, value: str) -> None:
        self._new_watermark = value

    @property
    def new_watermark(self) -> str | None:
        return self._new_watermark

    def progress(self, done: int, total: int | None = None, phase: str | None = None) -> None:
        if self.on_progress is not None:
            self.on_progress(done, total, phase)

    def cancel(self) -> None:
        self._cancelled = True

    def deadline_exceeded(self) -> bool:
        if self.timed_out:
            return True
        if not self.max_runtime_seconds or self.max_runtime_seconds <= 0:
            return False
        if time.monotonic() - self.started_monotonic >= self.max_runtime_seconds:
            self.timed_out = True
        return self.timed_out

    def cancelled(self) -> bool:
        """Should the job stop? True for a cancel AND for a spent time budget;
        read `timed_out` to tell which."""
        return self._cancelled or self.deadline_exceeded()
