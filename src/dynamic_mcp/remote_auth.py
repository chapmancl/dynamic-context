"""Token checks for a host with no database: ask another host's /auth/verify."""

import hashlib
import logging
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

MAX_CACHED = 1024
TIMEOUT_SECONDS = 5


def _copy(record: Dict[str, Any]) -> Dict[str, Any]:
    return {**record, "scope": list(record["scope"])}


class RemoteIdentityStore:
    """Answers ``check_authorization(token)`` like ConfigStore, by posting the token to ``url``.

    A 200 reply is a valid token and carries the identity; a 401 is an invalid one. Anything
    else (timeout, 5xx, connection error) counts as invalid and logs one warning. Valid
    answers are cached for ``cache_seconds``, keyed by the SHA-256 of the token; invalid ones
    are not, and no token is ever logged.
    """

    def __init__(
        self,
        url: str,
        cache_seconds: int = 60,
        *,
        post: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.url = url
        self.cache_seconds = cache_seconds
        self._post = post
        self._clock = clock
        # Every entry lives the same time, so insertion order is expiry order.
        self._cache: "OrderedDict[str, Tuple[float, Dict[str, Any]]]" = OrderedDict()

    def check_authorization(self, token: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        key = hashlib.sha256(token.encode()).hexdigest()
        now = self._clock()
        cached = self._cache.get(key)
        if cached is not None and cached[0] > now:
            return True, _copy(cached[1])
        self._cache.pop(key, None)
        record = self._ask(token)
        if record is None:
            return False, None
        self._remember(key, now, record)
        return True, _copy(record)

    def _ask(self, token: str) -> Optional[Dict[str, Any]]:
        post = self._post or httpx.post
        try:
            reply = post(self.url, headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT_SECONDS)
            if reply.status_code == 401:
                return None
            if reply.status_code != 200:
                logger.warning("Token check at %s answered HTTP %s; treating the token as invalid", self.url, reply.status_code)
                return None
            body = reply.json()
            scope = body.get("scope")
            aliases = body.get("aliases") or []
            return {
                "agent_key": body["agent_key"],
                "agent_name": body["agent_name"],
                "scope": list(scope) if isinstance(scope, (list, tuple)) else ["read"],
                "aliases": [str(name) for name in aliases] if isinstance(aliases, (list, tuple)) else [],
            }
        except Exception as error:
            logger.warning("Token check at %s failed (%s); treating the token as invalid", self.url, type(error).__name__)
            return None

    def _remember(self, key: str, now: float, record: Dict[str, Any]) -> None:
        if self.cache_seconds <= 0:
            return
        while self._cache and (len(self._cache) >= MAX_CACHED or next(iter(self._cache.values()))[0] <= now):
            self._cache.popitem(last=False)
        self._cache[key] = (now + self.cache_seconds, _copy(record))
