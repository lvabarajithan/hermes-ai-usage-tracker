"""On-demand providers are read only on an explicit refresh.

Run: ``python3 -m unittest discover tests``. Hermes, FastAPI and httpx are stubbed.
"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional
from unittest import mock

PLUGIN = Path(__file__).resolve().parents[1] / "dashboard" / "plugin_api.py"
ULTRA = "google-ai-ultra"


class _Router:
    def get(self, _path: str) -> Callable[[Callable], Callable]:
        return lambda fn: fn


def _module(name: str, **attrs: object) -> types.ModuleType:
    module = types.ModuleType(name)
    vars(module).update(attrs)
    return module


class OnDemandTest(unittest.TestCase):
    def setUp(self) -> None:
        self.reads: list[str] = []
        self.reset_at: Optional[datetime] = datetime.now(timezone.utc) + timedelta(days=3)
        self.result: Callable[[], Optional[SimpleNamespace]] = self._snapshot
        self.usage = _module(
            "agent.account_usage",
            fetch_account_usage=self._fetch,
            declared_account_usage_policy=lambda pid: {"fetch_mode": "on_demand"} if pid == ULTRA else None,
        )
        stubs = {
            "fastapi": _module("fastapi", APIRouter=_Router, HTTPException=Exception,
                               Query=lambda default=None, **_: default),
            "httpx": _module("httpx"),
            "agent": _module("agent", __path__=[]),
            "agent.account_usage": self.usage,
        }
        patcher = mock.patch.dict(sys.modules, stubs)
        patcher.start()
        self.addCleanup(patcher.stop)
        spec = importlib.util.spec_from_file_location("plugin_api_under_test", PLUGIN)
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        self.clock = 1000.0
        self.api.time = SimpleNamespace(time=lambda: self.clock)
        self.api._active_providers = lambda: ({ULTRA, "anthropic"}, {})
        self.api._configured_providers = lambda: set()
        self.api._profile_rows = lambda: []
        self.api._resolve_profile = lambda name: (None, name or "default", None)

    def _snapshot(self) -> SimpleNamespace:
        window = SimpleNamespace(label="Monthly allowance", used_percent=12.3, reset_at=self.reset_at, detail=None)
        return SimpleNamespace(available=True, source="google", windows=(window,),
                               model_shares=(("gemini-4-hydrogen", 91.0),), fetched_at=datetime.now(timezone.utc))

    def _fetch(self, provider: str) -> Optional[SimpleNamespace]:
        self.reads.append(provider)
        return self.result() if provider == ULTRA else self._snapshot()

    def _poll(self, profile: str = "default", refresh: bool = False) -> dict[str, object]:
        """One request after the 60s payload cache has expired; returns the Ultra quota."""
        self.clock += 300
        payload = self.api.get_usage(profile, refresh)
        return next(p["quota"] for p in payload["providers"] if p["id"] == ULTRA)

    def test_polls_never_read_on_demand_provider_but_still_read_others(self) -> None:
        for _ in range(12):
            quota = self._poll()
        self.assertEqual(self.reads.count(ULTRA), 0)
        self.assertEqual(self.reads.count("anthropic"), 12)
        self.assertIn("Press Refresh", quota["unavailable_reason"])

    def test_refresh_reads_once_and_polls_reuse_it(self) -> None:
        fresh = self._poll(refresh=True)
        self.assertEqual(self._poll(), fresh)
        self.assertEqual(self.reads.count(ULTRA), 1)
        self.assertTrue(fresh["on_demand"])
        self.assertEqual(fresh["details"], ["gemini-4-hydrogen: 91.0% of usage"])

    def test_profiles_do_not_share_readings(self) -> None:
        self._poll("one", refresh=True)
        self.assertFalse(self._poll("two")["available"])
        self.assertTrue(self._poll("one")["available"])

    def test_reading_is_dropped_once_its_reset_passes(self) -> None:
        self.reset_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        self._poll(refresh=True)
        self.assertFalse(self._poll()["available"])

    def test_failed_refresh_does_not_bring_back_the_old_reading(self) -> None:
        self._poll(refresh=True)
        self.result = mock.Mock(side_effect=RuntimeError("boom"))
        self.assertIn("Probe failed", self._poll(refresh=True)["unavailable_reason"])
        self.assertFalse(self._poll()["available"])

    def test_no_snapshot_does_not_claim_missing_credentials(self) -> None:
        self.result = lambda: None
        self.assertEqual(self._poll(refresh=True)["unavailable_reason"],
                         "No usage returned. Sign in again, or update Hermes.")

    def test_hermes_without_usage_policies_still_works(self) -> None:
        del self.usage.declared_account_usage_policy
        self.assertTrue(self._poll()["available"])


if __name__ == "__main__":
    unittest.main()
