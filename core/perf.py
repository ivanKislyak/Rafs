from functools import wraps

from django.db import connection
from django.test.utils import CaptureQueriesContext


def chunked(iterable, size):
    """Generator: yields lists of `size` items, the last one may be shorter.
    Lazy – never reads the whole iterable up front (it may be endless).
    size < 1 → ValueError."""
    if size < 1:
        raise ValueError(f"size must be at least 1, got {size}")
    chunk = []
    for item in iterable:
        chunk.append(item)
        if len(chunk) == size:
            yield chunk
            chunk = []  # a new list: the yielded one now belongs to the caller
    if chunk:
        yield chunk


def retry_on(*exceptions, attempts=3):
    """Decorator with parameters: @retry_on(TimeoutError, ConnectionError, attempts=3).
    Retries the call when one of `exceptions` is raised, at most `attempts` calls in total;
    after the last one the error propagates. Other errors propagate at once.
    The wrapped function keeps its name and docstring. attempts < 1 → ValueError immediately."""
    if attempts < 1:
        raise ValueError(f"attempts must be at least 1, got {attempts}")

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(1, attempts + 1):
                try:
                    return func(*args, **kwargs)
                except exceptions:
                    if attempt == attempts:
                        raise
        return wrapper

    return decorator


class QueryBudgetExceeded(AssertionError):
    pass


class QueryBudget:
    """with QueryBudget(3) as budget: ...
    Counts SQL queries inside the block. After the block: budget.count and budget.queries.
    More queries than the limit → QueryBudgetExceeded with the count, the limit and the SQL.
    If the block raised on its own, its error is not replaced."""

    def __init__(self, limit):
        self.limit = limit
        self.count = 0
        self.queries = []

    def __enter__(self):
        self._capture = CaptureQueriesContext(connection)
        self._capture.__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._capture.__exit__(exc_type, exc_value, traceback)
        self.queries = [query["sql"] for query in self._capture.captured_queries]
        self.count = len(self.queries)
        if exc_type is None and self.count > self.limit:
            listing = "\n".join(f"  {number}. {sql}" for number, sql in enumerate(self.queries, start=1))
            raise QueryBudgetExceeded(f"{self.count} queries, budget {self.limit}:\n{listing}")
        return False