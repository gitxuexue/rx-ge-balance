"""Compatibility decorator for routes that previously replayed requests.

Generation may incur costs and side effects. Each user request uses one attempt
and keeps its originally selected credential; the caller chooses whether to retry.
"""
from functools import wraps
from typing import Callable, TypeVar

T = TypeVar("T")


class RetryHandler:
    def __init__(self, key_arg: str = "api_key"):
        self.key_arg = key_arg

    def __call__(self, func: Callable[..., T]) -> Callable[..., T]:
        @wraps(func)
        async def wrapper(*args, **kwargs) -> T:
            return await func(*args, **kwargs)
        return wrapper
