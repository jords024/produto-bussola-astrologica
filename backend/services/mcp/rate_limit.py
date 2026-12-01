"""
Rate limiter em janela deslizante (Sliding Window) para o servidor MCP.
Aplica limite global por IP e limites específicos por categoria de tool (read, write, batch).
"""
import math
import os
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Tuple

from fastapi import Request


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def get_client_ip(request: Request) -> str:
    """Extrai o IP do cliente respeitando X-Forwarded-For quando presente."""
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        first_ip = forwarded.split(",")[0].strip()
        if first_ip:
            return first_ip
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def get_global_limit_per_min() -> int:
    return _env_int("MCP_RATE_LIMIT_GLOBAL_PER_MIN", 60)


def get_category_limit_per_min(category: str) -> int:
    mapping = {
        "read": ("MCP_RATE_LIMIT_READ_PER_MIN", 60),
        "write": ("MCP_RATE_LIMIT_WRITE_PER_MIN", 20),
        "batch": ("MCP_RATE_LIMIT_BATCH_PER_MIN", 10),
    }
    env_name, default = mapping.get(category, ("MCP_RATE_LIMIT_READ_PER_MIN", 60))
    return _env_int(env_name, default)


class SlidingWindowRateLimiter:
    """Controlador de taxa em memória thread-safe por janela deslizante."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)

    def check(
        self,
        bucket: str,
        key: str,
        limit: int,
        window_seconds: int = 60,
    ) -> Tuple[bool, int]:
        """Verifica se a requisição é permitida; retorna (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - window_seconds
        bucket_key = (bucket, key)

        with self._lock:
            timestamps = self._buckets[bucket_key]
            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()

            if len(timestamps) >= limit:
                oldest = timestamps[0]
                retry_after = max(1, int(math.ceil((oldest + window_seconds) - now)))
                return False, retry_after

            timestamps.append(now)
            return True, 0

    def reset(self) -> None:
        """Limpa todos os contadores (útil em testes unitários)."""
        with self._lock:
            self._buckets.clear()


mcp_rate_limiter = SlidingWindowRateLimiter()
