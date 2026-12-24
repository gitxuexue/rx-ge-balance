"""Bounded, explicitly configured key pools. No fallback to an unusable key."""
import asyncio
import random

from fastapi import HTTPException

from app.config.config import settings
from app.core.provider_credentials import normalize_provider_keys, require_provider_key, usable_provider_key
from app.log.logger import get_key_manager_logger

logger = get_key_manager_logger()


class _Pool:
    """All access is synchronized by KeyManager's lock."""

    def __init__(self, keys):
        self.keys = normalize_provider_keys(keys)
        self.failures = dict.fromkeys(self.keys, 0)
        self.cursor = 0

    def reconfigure(self, values):
        keys = normalize_provider_keys(values)
        # Preserve applicable failure counts and the next position in the ordered pool.
        hint = next((self.keys[(self.cursor + i) % len(self.keys)]
                     for i in range(len(self.keys)) if self.keys[(self.cursor + i) % len(self.keys)] in keys), None)
        self.failures = {key: self.failures.get(key, 0) for key in keys}
        self.keys = keys
        self.cursor = keys.index(hint) if hint is not None else 0

    def usable(self, key, threshold):
        return key in self.failures and self.failures[key] < threshold

    def select(self, threshold, strategy="cycle"):
        if strategy != "cycle":
            available = [key for key in self.keys if self.usable(key, threshold)]
            if available:
                return random.choice(available) if strategy == "random" else available[0]
        else:
            for _ in range(len(self.keys)):
                key = self.keys[self.cursor]
                self.cursor = (self.cursor + 1) % len(self.keys)
                if self.usable(key, threshold):
                    return key
        raise HTTPException(status_code=503, detail="No usable provider credential in selected pool")

    def status(self, threshold):
        return {
            "valid_keys": {key: count for key, count in self.failures.items() if count < threshold},
            "invalid_keys": {key: count for key, count in self.failures.items() if count >= threshold},
        }


class KeyManager:
    def __init__(self, api_keys, vertex_api_keys):
        self._lock = asyncio.Lock()
        self._gemini = _Pool(api_keys)
        self._vertex = _Pool(vertex_api_keys)
        self.MAX_FAILURES = self._threshold()
        self.paid_key = settings.PAID_KEY
        self._paid_invalid = False

    @staticmethod
    def _threshold():
        threshold = settings.MAX_FAILURES
        return threshold if type(threshold) is int and threshold > 0 else 1

    @property
    def api_keys(self):
        return self._gemini.keys.copy()

    @property
    def vertex_api_keys(self):
        return self._vertex.keys.copy()

    async def reconfigure(self, api_keys, vertex_api_keys):
        async with self._lock:
            old_threshold = self.MAX_FAILURES
            blocked_gemini = {key for key, count in self._gemini.failures.items() if count >= old_threshold}
            blocked_vertex = {key for key, count in self._vertex.failures.items() if count >= old_threshold}
            self._gemini.reconfigure(api_keys)
            self._vertex.reconfigure(vertex_api_keys)
            old = self.paid_key
            self.paid_key = settings.PAID_KEY
            if old != self.paid_key:
                self._paid_invalid = False
            self.MAX_FAILURES = self._threshold()
            for pool, blocked in ((self._gemini, blocked_gemini), (self._vertex, blocked_vertex)):
                for key in blocked.intersection(pool.failures):
                    pool.failures[key] = max(pool.failures[key], self.MAX_FAILURES)

    async def get_paid_key(self):
        async with self._lock:
            require_provider_key(self.paid_key)
            if self._paid_invalid or (self.paid_key in self._gemini.failures
                                     and not self._gemini.usable(self.paid_key, self.MAX_FAILURES)):
                raise HTTPException(status_code=503, detail="Paid image credential unavailable")
            return require_provider_key(self.paid_key)

    async def get_next_working_key(self):
        async with self._lock:
            return self._gemini.select(self.MAX_FAILURES)

    async def get_next_working_vertex_key(self):
        async with self._lock:
            return self._vertex.select(self.MAX_FAILURES)

    # Legacy method names now share the same fail-closed contract.
    async def get_next_key(self):
        return await self.get_next_working_key()

    async def get_next_vertex_key(self):
        return await self.get_next_working_vertex_key()

    async def get_first_valid_key(self):
        async with self._lock:
            return self._gemini.select(self.MAX_FAILURES, "first")

    async def get_random_valid_key(self):
        async with self._lock:
            return self._gemini.select(self.MAX_FAILURES, "random")

    async def get_random_valid_vertex_key(self):
        async with self._lock:
            return self._vertex.select(self.MAX_FAILURES, "random")

    async def is_key_valid(self, key):
        async with self._lock:
            return usable_provider_key(key) and self._gemini.usable(key, self.MAX_FAILURES)

    async def is_vertex_key_valid(self, key):
        async with self._lock:
            return usable_provider_key(key) and self._vertex.usable(key, self.MAX_FAILURES)

    async def ensure_gemini_key(self, key):
        if not await self.is_key_valid(key):
            raise HTTPException(status_code=503, detail="File provider credential is no longer available")
        return key

    async def note_provider_failure(self, key, status_code, *, pool="gemini"):
        """A confirmed authentication failure quarantines the key, never retries or rotates this request.

        429, 403 (possibly resource-level), transport errors and model failures are not proof of a bad key.
        """
        if status_code != 401:
            return
        async with self._lock:
            if pool == "paid":
                if key == self.paid_key:
                    self._paid_invalid = True
                    if key in self._gemini.failures:
                        self._gemini.failures[key] = max(self._gemini.failures[key], self.MAX_FAILURES)
                return
            current = self._vertex if pool == "vertex" else self._gemini
            if key in current.failures:
                current.failures[key] = max(current.failures[key], self.MAX_FAILURES)
                logger.warning("Provider credential quarantined after authentication failure")

    async def reset_failure_counts(self):
        async with self._lock:
            self._gemini.failures = dict.fromkeys(self._gemini.keys, 0)
            self._paid_invalid = False

    async def reset_vertex_failure_counts(self):
        async with self._lock:
            self._vertex.failures = dict.fromkeys(self._vertex.keys, 0)

    async def reset_key_failure_count(self, key):
        async with self._lock:
            if key not in self._gemini.failures:
                return False
            self._gemini.failures[key] = 0
            if key == self.paid_key:
                self._paid_invalid = False
            return True

    async def reset_vertex_key_failure_count(self, key):
        async with self._lock:
            if key not in self._vertex.failures:
                return False
            self._vertex.failures[key] = 0
            return True

    def get_fail_count(self, key):
        return self._gemini.failures.get(key, 0)

    def get_vertex_fail_count(self, key):
        return self._vertex.failures.get(key, 0)

    async def get_all_keys_with_fail_count(self):
        async with self._lock:
            return {**self._gemini.status(self.MAX_FAILURES), "all_keys": self._gemini.failures.copy()}

    async def get_keys_by_status(self):
        async with self._lock:
            return self._gemini.status(self.MAX_FAILURES)

    async def get_vertex_keys_by_status(self):
        async with self._lock:
            return self._vertex.status(self.MAX_FAILURES)


_singleton_instance = None
_singleton_lock = asyncio.Lock()


async def get_key_manager_instance(api_keys=None, vertex_api_keys=None):
    """One live manager: config edits do not leave Files or in-flight service references stale."""
    global _singleton_instance
    async with _singleton_lock:
        api_keys = settings.API_KEYS if api_keys is None else api_keys
        vertex_api_keys = settings.VERTEX_API_KEYS if vertex_api_keys is None else vertex_api_keys
        if _singleton_instance is None:
            _singleton_instance = KeyManager(api_keys, vertex_api_keys)
        elif (_singleton_instance.api_keys != normalize_provider_keys(api_keys)
              or _singleton_instance.vertex_api_keys != normalize_provider_keys(vertex_api_keys)
              or _singleton_instance.paid_key != settings.PAID_KEY
              or _singleton_instance.MAX_FAILURES != KeyManager._threshold()):
            await _singleton_instance.reconfigure(api_keys, vertex_api_keys)
        return _singleton_instance


async def reset_key_manager_instance():
    """Refresh configuration without resetting the failure state of unchanged credentials."""
    await get_key_manager_instance()
