"""
Resilience helpers: bounded exponential backoff retries for external calls.
"""
import logging
import os
import time
from typing import Callable, Optional, Tuple, Type, TypeVar

from observability.metrics import get_metrics

logger = logging.getLogger(__name__)
T = TypeVar("T")


def default_max_retries() -> int:
    raw = os.environ.get("MAX_RETRY_ATTEMPTS", "3")
    try:
        return max(1, min(int(raw), 10))
    except ValueError:
        return 3


def retry_with_backoff(
    fn: Callable[[], T],
    *,
    max_attempts: Optional[int] = None,
    base_delay: float = 0.25,
    max_delay: float = 4.0,
    retry_exceptions: Tuple[Type[BaseException], ...] = (Exception,),
    operation_name: str = "external_call",
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Invoke `fn` with bounded exponential backoff on transient failures."""
    attempts = max_attempts if max_attempts is not None else default_max_retries()
    attempts = max(1, attempts)
    last_exc: Optional[BaseException] = None

    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except retry_exceptions as exc:
            last_exc = exc
            if attempt >= attempts:
                break
            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            get_metrics().record_retry()
            logger.warning(
                "Retrying %s after attempt %d/%d failed (%s); sleeping %.2fs",
                operation_name,
                attempt,
                attempts,
                exc,
                delay,
            )
            sleep_fn(delay)

    assert last_exc is not None
    raise last_exc
