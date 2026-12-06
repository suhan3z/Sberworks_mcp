from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Lock, local
from typing import ParamSpec, TypeVar

from requests import Session

from sberworks_mcp.auth import SessionFactory
from sberworks_mcp.config import Settings


Parameters = ParamSpec("Parameters")
Result = TypeVar("Result")

_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="atlassian-read")
_local = local()
_session_lock = Lock()


async def run_read(
    function: Callable[Parameters, Result], /, *args: Parameters.args, **kwargs: Parameters.kwargs,
) -> Result:
    return await asyncio.get_running_loop().run_in_executor(_workers, partial(function, *args, **kwargs))


def atlassian_session(settings: Settings, service: str) -> Session:
    # Each worker owns its Sessions, including their cookies and connection pools.
    sessions = getattr(_local, "sessions", None)
    if sessions is None:
        sessions = _local.sessions = {}
    files = []
    p12_path = settings.client_p12_path if settings.client_p12_password else None
    for path in (p12_path, settings.requests_ca_bundle):
        if path:
            stamp = Path(path).stat()
            files.append((stamp.st_ino, stamp.st_mtime_ns, stamp.st_size))
    generation = (settings, files)
    cached = sessions.get(service)
    if cached and cached[0] == generation:
        return cached[1]

    # Workers can initialize concurrently and share the converted certificate files.
    with _session_lock:
        session = SessionFactory(settings, cache_dir=settings.cert_cache_dir).create(service=service)
    if cached:
        cached[1].close()
    sessions[service] = (generation, session)
    return session
