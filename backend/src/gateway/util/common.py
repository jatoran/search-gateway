import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from typing import Dict, Optional
from typing import Optional as _Optional


def parse_kv_env(env_value: Optional[str]) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    if not env_value:
        return mapping
    for part in env_value.split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        k, v = part.split(":", 1)
        mapping[k.strip()] = v.strip()
    return mapping


def json_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class JsonFormatter(logging.Formatter):
    """One JSON object per log line: ts, level, msg, logger, the record's ``extra_fields``, and for a logged
    exception its type and traceback (``exc_type``, ``exc``), so ``logger.exception`` keeps why it failed."""

    def format(self, record: logging.LogRecord) -> str:
        base = {"ts": json_now(), "level": record.levelname, "msg": record.getMessage(), "logger": record.name}
        if record.__dict__.get("extra_fields"):
            base.update(record.__dict__["extra_fields"])
        if record.exc_info and record.exc_info[0] is not None:
            base["exc_type"] = record.exc_info[0].__name__
            base["exc"] = self.formatException(record.exc_info)
        elif record.exc_text:
            base["exc"] = record.exc_text
        if record.stack_info:
            base["stack"] = self.formatStack(record.stack_info)
        return json.dumps(base, default=str)


def cache_key_for(prefix: str, obj: Dict) -> str:
    s = prefix + json.dumps(obj, sort_keys=True)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


DEFAULT_PROVIDER_CATALOG_PATH = os.environ.get("PROVIDER_CATALOG_PATH", "provider-catalog.yaml")
DEFAULT_CLIENT_OVERRIDES_PATH = os.environ.get("CLIENT_OVERRES_PATH", "client-overrides.yaml")


def detect_language(text: str) -> _Optional[str]:
    """Best-effort language detection; returns ISO-639-1 or None.

    Tries `langdetect` if available, otherwise returns None. This is an optional
    enrichment to align with the spec's guidance for backfilling missing language.
    """
    if not text:
        return None
    try:  # pragma: no cover
        from langdetect import detect
        code = detect(text)
        if isinstance(code, str) and len(code) >= 2:
            return code[:2].lower()
    except Exception:
        return None
    return None
