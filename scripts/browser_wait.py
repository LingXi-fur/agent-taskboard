"""Wait on live console state without asking the page to evaluate code strings."""

from __future__ import annotations

import time
from typing import Any, Callable


def wait_until(
    page: Any,
    predicate: Callable[[], bool],
    *,
    timeout_ms: int = 10000,
    description: str = "condition",
) -> None:
    """Pump Playwright's sync loop until ``predicate()`` becomes truthy."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {description}")
        page.wait_for_timeout(25)


def wait_for_state(page: Any, predicate: str, *, timeout_ms: int = 20000) -> None:
    """Poll through browser automation. Playwright's in-page waiter uses eval in WebKit."""
    wait_until(
        page,
        lambda: bool(page.evaluate(predicate)),
        timeout_ms=timeout_ms,
        description=predicate,
    )
