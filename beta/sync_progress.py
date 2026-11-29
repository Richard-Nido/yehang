"""In-memory progress for authenticated requests. Totals refer to one batch."""

from threading import Lock
from time import time_ns


class SyncProgress:
    def __init__(self):
        self.lock = Lock()
        self.active = {}
        self.completed = self.replayed = self.accepted = self.failed = 0
        self.change = None
        self.last_stage = "waiting"

    def start(self, total):
        ticket = object()
        with self.lock:
            self.active[ticket] = dict(stage="receiving", done=0, total=total)
        return ticket

    def update(self, ticket, stage, done=0, total=None):
        with self.lock:
            self.active[ticket] = dict(stage=stage, done=done, total=total)

    def finish(self, ticket, result):
        with self.lock:
            self.active.pop(ticket, None)
            if result is None:
                self.failed += 1
                self.last_stage = "failed"
            elif result.get("replayed"):
                self.replayed += 1
                self.last_stage = "replayed"
            else:
                self.completed += 1
                self.accepted += result["accepted"]
                self.change = str(time_ns())
                self.last_stage = "saved"

    def snapshot(self):
        with self.lock:
            current = next(
                iter(self.active.values()),
                {"stage": self.last_stage, "done": 0, "total": None},
            )
            return dict(
                **current,
                active=len(self.active),
                completed=self.completed,
                replayed=self.replayed,
                failed=self.failed,
                accepted=self.accepted,
                change=self.change,
            )
