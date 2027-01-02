"""Minimal, stdlib-only LangSmith REST tracer for per-agent simulation runs.

No external SDK required. Failures are recorded and never abort simulations.
Secrets (OpenRouter keys, agent API keys, admin keys) must never be passed here.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any

DEFAULT_LANGSMITH_ENDPOINT = "https://api.smith.langchain.com"
DEFAULT_LANGSMITH_PROJECT = "libreguild-sandbox"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _order_part(dt: datetime, run_id: str) -> str:
    return f"{dt.strftime('%Y%m%dT%H%M%S%fZ')}{run_id}"


class LangSmithTracer:
    """Best-effort REST client for LangSmith /runs (create + batch-safe individual posts)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        project: str = DEFAULT_LANGSMITH_PROJECT,
        endpoint: str = DEFAULT_LANGSMITH_ENDPOINT,
        timeout: float = 5.0,
    ):
        self.api_key = (api_key or "").strip()
        self.project = (project or DEFAULT_LANGSMITH_PROJECT).strip() or DEFAULT_LANGSMITH_PROJECT
        parsed = urllib.parse.urlparse((endpoint or DEFAULT_LANGSMITH_ENDPOINT).strip())
        if parsed.scheme != "https" or not parsed.hostname:
            self.endpoint = DEFAULT_LANGSMITH_ENDPOINT
        else:
            self.endpoint = f"https://{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")
        self.timeout = timeout
        self.enabled = bool(self.api_key)
        self.runs_sent = 0
        self.errors: list[str] = []

    def _send(self, method: str, path: str, payload: dict[str, Any]) -> bool:
        if not self.enabled:
            return False
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.endpoint}{path}",
            data=data,
            headers={
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read()
            self.runs_sent += 1
            return True
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace").strip()[:200]
            except OSError:
                pass
            if len(self.errors) < 5:
                self.errors.append(f"HTTP {exc.code}: {body or exc.reason}")
            return False
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if len(self.errors) < 5:
                self.errors.append(f"{type(exc).__name__}: {str(exc)[:140]}")
            return False

    def create_run(
        self,
        *,
        name: str,
        run_type: str,
        inputs: dict[str, Any],
        parent: dict[str, str] | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        run_id = str(uuid.uuid4())
        now = _utc_now()
        start_time = _iso(now)
        part = _order_part(now, run_id)
        trace_id = parent["trace_id"] if parent else run_id
        dotted_order = f"{parent['dotted_order']}.{part}" if parent else part
        handle: dict[str, str] = {
            "id": run_id,
            "trace_id": trace_id,
            "dotted_order": dotted_order,
            "start_time": start_time,
        }
        if parent:
            handle["parent_run_id"] = parent["id"]
        if not self.enabled:
            return handle
        payload: dict[str, Any] = {
            "id": run_id,
            "name": name,
            "run_type": run_type,
            "inputs": inputs,
            "start_time": start_time,
            "session_name": self.project,
            "trace_id": trace_id,
            "dotted_order": dotted_order,
            "tags": tags or [],
            "extra": {"metadata": metadata or {}},
        }
        if parent:
            payload["parent_run_id"] = parent["id"]
        self._send("POST", "/runs", payload)
        return handle

    def end_run(
        self,
        handle: dict[str, str],
        *,
        outputs: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        if not self.enabled:
            return
        payload: dict[str, Any] = {
            "start_time": handle["start_time"],
            "end_time": _iso(_utc_now()),
            "trace_id": handle["trace_id"],
            "dotted_order": handle["dotted_order"],
        }
        if "parent_run_id" in handle:
            payload["parent_run_id"] = handle["parent_run_id"]
        if outputs is not None:
            payload["outputs"] = outputs
        if error:
            payload["error"] = error
        self._send("PATCH", f"/runs/{handle['id']}", payload)

    def summary(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "project": self.project if self.enabled else None,
            "endpoint": self.endpoint if self.enabled else None,
            "runs_sent": self.runs_sent,
            "error_count": len(self.errors),
            "errors": list(self.errors),
        }
