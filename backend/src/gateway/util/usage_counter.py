"""Monthly usage counter for API key tier management.

File-based counter that tracks requests per month per key.
Automatically resets when the month changes.
"""

import json
import os
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Optional, Tuple


class MonthlyUsageCounter:
    """Track monthly usage per provider/tier with automatic month reset."""

    def __init__(self, storage_path: Optional[Path] = None):
        if storage_path is None:
            # Default: store in data/usage_counters.json relative to project root
            base = Path(os.environ.get("USAGE_COUNTER_PATH", "data/usage_counters.json"))
            self.storage_path = base if base.is_absolute() else Path.cwd() / base
        else:
            self.storage_path = storage_path
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()

    def _load(self) -> dict:
        if not self.storage_path.exists():
            return {}
        try:
            with open(self.storage_path, "r") as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            return {}

    def _save(self, data: dict) -> None:
        with open(self.storage_path, "w") as f:
            json.dump(data, f, indent=2)

    def _current_month(self) -> str:
        return datetime.utcnow().strftime("%Y-%m")

    def increment(self, key: str, limit: Optional[int] = None) -> Tuple[int, bool]:
        """Increment counter for key, return (new_count, limit_exceeded).
        
        Args:
            key: Counter key (e.g., "brave:free")
            limit: Optional monthly limit. If set, returns True for limit_exceeded
                   when count >= limit BEFORE incrementing.
        
        Returns:
            Tuple of (new_count, limit_exceeded_before_increment)
        """
        with self._lock:
            data = self._load()
            current_month = self._current_month()
            
            entry = data.get(key, {"month": current_month, "count": 0})
            
            # Reset if month changed
            if entry.get("month") != current_month:
                entry = {"month": current_month, "count": 0}
            
            # Check limit BEFORE incrementing
            limit_exceeded = limit is not None and entry["count"] >= limit
            
            # Increment
            entry["count"] += 1
            data[key] = entry
            self._save(data)
            
            return entry["count"], limit_exceeded

    def get_count(self, key: str) -> int:
        """Get current month's count for key."""
        with self._lock:
            data = self._load()
            current_month = self._current_month()
            entry = data.get(key, {"month": current_month, "count": 0})
            
            # Return 0 if month changed (stale data)
            if entry.get("month") != current_month:
                return 0
            return entry["count"]

    def get_remaining(self, key: str, limit: int) -> int:
        """Get remaining requests before hitting limit."""
        return max(0, limit - self.get_count(key))

    def get_all_stats(self) -> dict:
        """Return all current-month counters and their values."""
        with self._lock:
            data = self._load()
            current_month = self._current_month()
            result = {}
            for key, entry in data.items():
                if entry.get("month") == current_month:
                    result[key] = entry["count"]
            return result
