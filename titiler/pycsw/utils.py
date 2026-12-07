"""titiler.pycsw utilities.

The `retry` decorator is adapted from titiler.pgstac (MIT License).
"""

import asyncio
import functools
import time
from typing import Any, Callable, Dict, Hashable, MutableMapping, Sequence, Type, Union


def retry(
    tries: int,
    exceptions: Union[Type[Exception], Sequence[Type[Exception]]] = Exception,
    delay: float = 0.0,
):
    """Retry decorator for transient failures."""

    def _decorator(func: Any):
        def _newfn(*args: Any, **kwargs: Any):
            attempt = 0
            while attempt < tries:
                try:
                    return func(*args, **kwargs)
                except exceptions:  # type: ignore
                    attempt += 1
                    time.sleep(delay)

            return func(*args, **kwargs)

        return _newfn

    return _decorator


def async_retry(
    tries: int,
    exceptions: Union[Type[Exception], Sequence[Type[Exception]]] = Exception,
    delay: float = 0.0,
):
    """`retry` for coroutine functions; waits without blocking the event loop."""

    def _decorator(func: Any):
        @functools.wraps(func)
        async def _newfn(*args: Any, **kwargs: Any):
            attempt = 0
            while attempt < tries:
                try:
                    return await func(*args, **kwargs)
                except exceptions:  # type: ignore
                    attempt += 1
                    await asyncio.sleep(delay)

            return await func(*args, **kwargs)

        return _newfn

    return _decorator


def async_cached(cache: MutableMapping, key: Callable[..., Hashable]):
    """Memoise a coroutine function's results in `cache`.

    `cachetools.cached` would store the coroutine object, which can only be
    awaited once. This stores results instead, and lets concurrent callers with
    the same key share a single in-flight call rather than each issuing one.
    Failures are not cached.
    """

    def _decorator(func: Any):
        inflight: Dict[Hashable, asyncio.Future] = {}

        @functools.wraps(func)
        async def _newfn(*args: Any, **kwargs: Any):
            k = key(*args, **kwargs)
            try:
                return cache[k]
            except KeyError:
                pass

            task = inflight.get(k)
            if task is None:
                task = asyncio.ensure_future(func(*args, **kwargs))
                inflight[k] = task

                def _forget(done: asyncio.Future, k: Hashable = k) -> None:
                    if inflight.get(k) is done:
                        del inflight[k]

                task.add_done_callback(_forget)

            # one caller giving up must not cancel the call the others wait on
            result = await asyncio.shield(task)
            try:
                cache[k] = result
            except ValueError:  # a zero-size cache (caching disabled)
                pass

            return result

        _newfn.cache = cache  # type: ignore[attr-defined]
        return _newfn

    return _decorator
