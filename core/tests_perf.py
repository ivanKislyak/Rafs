import inspect
import itertools

from django.test import TestCase

from core.perf import QueryBudget, QueryBudgetExceeded, chunked, retry_on
from movies.models import Movie


class ChunkedTests(TestCase):
    longMessage = False

    def test_01_chunks(self):
        """chunked: chunks of `size` items, the last one is shorter"""
        self.assertEqual(list(chunked(range(7), 3)), [[0, 1, 2], [3, 4, 5], [6]])
        self.assertEqual(list(chunked([], 3)), [], "Empty input – no chunks at all, not [[]].")

    def test_02_chunked_is_generator(self):
        """chunked: a generator (yield), not a ready-made list"""
        result = chunked([1, 2, 3], 2)
        self.assertTrue(inspect.isgenerator(result),
                        f"Expected a generator, got {type(result).__name__}. The function needs a yield inside.")

    def test_03_chunked_lazy(self):
        """chunked: works with an endless stream – does not read everything up front"""
        def endless():
            # An endless stream with a safety guard: a real itertools.count() would eat all the memory.
            for n in itertools.count(1):
                if n > 1000:
                    raise RuntimeError("chunked read more than 1000 items to yield the first two chunks")
                yield n

        stream = chunked(endless(), 2)
        self.assertEqual(next(stream), [1, 2],
                         "chunked must take from the stream only as much as one chunk needs. list(iterable) reads everything.")
        self.assertEqual(next(stream), [3, 4])

    def test_04_chunked_bad_size(self):
        """chunked: size < 1 – ValueError"""
        with self.assertRaises(ValueError, msg="size=0 would give an endless loop of empty chunks."):
            list(chunked([1, 2], 0))


class RetryTests(TestCase):
    longMessage = False

    def test_05_retry_then_success(self):
        """retry_on: two errors, the third attempt succeeds – the result is returned"""
        calls = []

        @retry_on(TimeoutError, attempts=3)
        def flaky(x, y=1):
            calls.append(x)
            if len(calls) < 3:
                raise TimeoutError("TMDB did not respond")
            return x + y

        self.assertEqual(flaky(40, y=2), 42,
                         "Positional and keyword arguments must reach the function, and its result must come back.")
        self.assertEqual(len(calls), 3)

    def test_06_retry_gives_up(self):
        """retry_on: out of attempts – the same error propagates, exactly `attempts` calls"""
        calls = []

        @retry_on(ConnectionError, TimeoutError, attempts=2)
        def broken():
            calls.append(1)
            raise ConnectionError("no network")

        with self.assertRaises(ConnectionError, msg="After the last attempt the error must propagate, not return None."):
            broken()
        self.assertEqual(len(calls), 2, f"Expected 2 calls, got {len(calls)}.")

    def test_07_retry_other_errors(self):
        """retry_on: other errors are not retried"""
        calls = []

        @retry_on(TimeoutError, attempts=5)
        def wrong():
            calls.append(1)
            raise KeyError("a bug in the code")

        with self.assertRaises(KeyError):
            wrong()
        self.assertEqual(len(calls), 1,
                         f"KeyError is a bug, not a network failure: retrying it is pointless. Calls made: {len(calls)}.")

    def test_08_retry_wraps(self):
        """retry_on: the wrapped function keeps its name and docstring"""
        @retry_on(TimeoutError)
        def fetch_poster():
            """Download a poster."""
            return 1

        self.assertEqual(fetch_poster.__name__, "fetch_poster",
                         f"The name became {fetch_poster.__name__!r}. In Celery and logs every function "
                         "would be called wrapper – functools.wraps is needed.")
        self.assertEqual(fetch_poster.__doc__, "Download a poster.")

    def test_09_retry_bad_attempts(self):
        """retry_on: attempts=0 – ValueError immediately, at decoration time"""
        with self.assertRaises(ValueError,
                               msg="The error should show up when you write @retry_on(..., attempts=0), "
                                   "not when the function is called in production."):
            retry_on(TimeoutError, attempts=0)


class QueryBudgetTests(TestCase):
    longMessage = False

    def test_10_budget_counts(self):
        """QueryBudget: within the limit – no error, budget.count and budget.queries are filled"""
        Movie.objects.create(name="The Mask")
        with QueryBudget(2) as budget:
            list(Movie.objects.all())
            Movie.objects.count()
        self.assertIsInstance(budget, QueryBudget,
                              "__enter__ must return the budget itself (self) – count is read from it after the block.")
        self.assertEqual(budget.count, 2)
        self.assertEqual(len(budget.queries), 2)
        self.assertIn("SELECT", budget.queries[0].upper(), "queries is a list of SQL strings.")

    def test_11_budget_exceeded(self):
        """QueryBudget: over the limit – QueryBudgetExceeded with the count, the limit and the SQL"""
        movies = [Movie.objects.create(name=f"Movie {i}") for i in range(3)]
        with self.assertRaises(QueryBudgetExceeded) as ctx:
            with QueryBudget(1):
                for movie in movies:
                    Movie.objects.get(pk=movie.pk)
        text = str(ctx.exception)
        self.assertIn("3", text, f"The message must contain the actual number of queries (3): {text!r}")
        self.assertIn("1", text)
        self.assertIn("SELECT", text.upper(), "Show the queries themselves too: they point straight at the N+1.")
        self.assertTrue(issubclass(QueryBudgetExceeded, AssertionError),
                        "A subclass of AssertionError: then in tests it is a normal failure, not an error.")

    def test_12_budget_keeps_own_error(self):
        """QueryBudget: if the block fails on its own, its error propagates, not ours"""
        with self.assertRaises(ZeroDivisionError,
                               msg="The block raised ZeroDivisionError – that is what must be seen. "
                                   "__exit__ must not replace the error."):
            with QueryBudget(0):
                Movie.objects.count()
                1 / 0