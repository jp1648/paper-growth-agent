"""Local enforcement of the actual Temporal activity's start-to-close deadline."""

from datetime import UTC, datetime


class StageDeadline:
    def __init__(self, info, stop, *, clock=None):
        if info.start_to_close_timeout is None or info.start_to_close_timeout.total_seconds() <= 0:
            raise ValueError("Research activity requires its configured start-to-close timeout")
        if not isinstance(info.started_time, datetime) or info.started_time.utcoffset() is None:
            raise ValueError("Research activity start time must be timezone-aware")
        self.deadline = info.started_time + info.start_to_close_timeout
        self.stop = stop
        self.clock = clock or (lambda: datetime.now(UTC))

    def __call__(self):
        from .research_checkpoint import ResearchCancelled

        if self.stop.is_set() or self.clock() >= self.deadline:
            self.stop.set()
            raise ResearchCancelled("Research activity canceled or start-to-close deadline expired")
