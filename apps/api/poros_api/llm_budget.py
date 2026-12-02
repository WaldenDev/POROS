"""Optional task-wide cap on real provider attempts, including retries."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

_current = ContextVar("model_attempt_budget", default=None)


class ModelBudgetExceeded(RuntimeError):
    pass


@dataclass
class AttemptBudget:
    limit: int | None = None
    used: int = 0
    notify: object = None

    def reserve(self):
        if self.limit is not None and self.used >= self.limit:
            raise ModelBudgetExceeded("Model attempt limit reached")
        self.used += 1
        if self.limit is not None and self.notify:
            self.notify(self.used, self.limit)


def current_budget():
    return _current.get()


def reserve_attempt():
    if budget := current_budget():
        budget.reserve()


@contextmanager
def attempt_context(budget):
    token = _current.set(budget)
    try:
        yield budget
    finally:
        _current.reset(token)
