"""Raw AI traffic, logged to a file for bug reports (Preferences > AI).

What a user attaches when the chat misbehaves (#1225): every request body,
every line streamed back and every error, for the HTTP providers and both
CLI bridges. Headers are never logged -- that is where API keys travel --
and base64 images are shortened; everything else is left as sent or
received, so the log shows what really went over the wire.

Each entry is opened, appended and closed, so a crash loses nothing
already written. Past _MAX the file becomes ai-traffic.1.log, replacing the
older one, so at most about twice _MAX is ever kept.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Iterable, Iterator

ENABLED_KEY = "ai/trafficLog"
_MAX = 5 * 1024 * 1024
_lock = threading.Lock()
_BASE64 = re.compile(r"(data:[^,;]*;base64,)?[A-Za-z0-9+/\r\n]+=*")


def path() -> str:
    from belfryscad.settings import logs_dir
    return os.path.join(logs_dir(), "ai-traffic.log")


def enabled() -> bool:
    from belfryscad.settings import app_settings
    return app_settings().value(ENABLED_KEY, False, type=bool)


def _elide(value):
    if isinstance(value, dict):
        return {k: _elide(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_elide(v) for v in value]
    if isinstance(value, str) and len(value) > 2000 and _BASE64.fullmatch(value):
        return f"[base64, {len(value) * 3 // 4 // 1024} KB]"
    return value


def _clean(text: str, indent: bool) -> str:
    """JSON with its images shortened; anything else as it is."""
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return text
    return json.dumps(_elide(obj), indent=2 if indent else None, ensure_ascii=False)


def log(direction: str, transport: str, text: str, indent: bool = False) -> None:
    """Append one entry. direction: ">>" sent, "<<" received, "!!" error.
    Never raises: a full disk must not take the chat down with it."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    entry = f"{stamp} {direction} {transport}: {_clean(text, indent)}\n"
    with _lock:
        try:
            p = path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if os.path.exists(p) and os.path.getsize(p) > _MAX:
                os.replace(p, p[:-len(".log")] + ".1.log")
            with open(p, "a", encoding="utf-8") as f:
                f.write(entry)
        except OSError:
            pass


def tee(transport: str, lines: Iterable[str]) -> Iterator[str]:
    """Pass `lines` through, logging each non-blank one as received."""
    for line in lines:
        if line.strip():
            log("<<", transport, line)
        yield line
