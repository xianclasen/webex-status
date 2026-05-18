"""Webex presence wall display.

A small Flask app that mirrors one person's Webex presence onto a wall
tablet. It decouples *polling Webex* from *serving the display*:

* Webex is polled at most once per ``poll_ttl_seconds`` via a thread-safe
  cache, no matter how many tablets/browsers are open.
* The browser holds a single long-lived page that polls ``/api/status``
  and runs the photo slideshow client-side (no full-page reloads).
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import List, Literal, Optional

import httpx
from flask import Flask, jsonify, render_template
from pydantic import BaseModel, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("webex-status")


class Settings(BaseSettings):
    """Configuration, read from environment / a local .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Webex bot access token (does not expire).
    webex_token: str = ""
    # Email of the person whose presence we mirror.
    person: str = ""
    webex_base_url: str = "https://webexapis.com/v1/"

    # How long a fetched status is considered fresh before we re-poll Webex.
    poll_ttl_seconds: float = 10.0
    # Network timeout for the Webex API call.
    http_timeout_seconds: float = 5.0
    # If Webex calls keep failing, keep serving the last good status for up to
    # this long before switching the display to the "error" state.
    stale_grace_seconds: float = 120.0


settings = Settings()

# Webex presence values treated as "busy" -> red full-screen overlay.
BUSY_LABELS = {
    "call": "ON A CALL",
    "meeting": "IN A MEETING",
    "presenting": "PRESENTING",
}

State = Literal["busy", "idle", "error"]


class WebexPerson(BaseModel):
    status: str = "unknown"


class WebexPeopleResponse(BaseModel):
    items: List[WebexPerson]


@dataclass
class StatusResult:
    state: State
    label: str
    raw_status: str
    fetched_at: float


class StatusCache:
    """Thread-safe, lazily-refreshed cache of the person's Webex status.

    The first request after the TTL expires performs the network call while
    holding the lock; concurrent requests wait and then reuse the result, so
    Webex is hit at most once per ``poll_ttl_seconds`` per process.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_good: Optional[StatusResult] = None
        self._last_attempt: float = 0.0
        self._client = httpx.Client(timeout=settings.http_timeout_seconds)

    def _fetch(self) -> StatusResult:
        url = f"{settings.webex_base_url.rstrip('/')}/people"
        resp = self._client.get(
            url,
            params={"email": settings.person},
            headers={"Authorization": f"Bearer {settings.webex_token}"},
        )
        if resp.status_code == 401:
            raise RuntimeError(
                "Webex returned 401 Unauthorized - the bot token is invalid "
                "or expired. Replace WEBEX_TOKEN."
            )
        resp.raise_for_status()

        data = WebexPeopleResponse.model_validate(resp.json())
        if not data.items:
            raise RuntimeError(
                f"Webex returned no person for email '{settings.person}'. "
                "Check the address and that the bot shares a space with them."
            )

        raw = data.items[0].status
        if raw in BUSY_LABELS:
            return StatusResult("busy", BUSY_LABELS[raw], raw, time.monotonic())
        return StatusResult("idle", "", raw, time.monotonic())

    def get(self) -> StatusResult:
        now = time.monotonic()
        with self._lock:
            fresh = (
                self._last_good is not None
                and now - self._last_good.fetched_at < settings.poll_ttl_seconds
            )
            if fresh:
                return self._last_good  # type: ignore[return-value]

            try:
                result = self._fetch()
                self._last_good = result
                self._last_attempt = now
                log.info("Webex status: %s (%s)", result.raw_status, result.state)
                return result
            except (httpx.HTTPError, ValidationError, RuntimeError, ValueError) as e:
                self._last_attempt = now
                log.warning("Failed to fetch Webex status: %s", e)
                if (
                    self._last_good is not None
                    and now - self._last_good.fetched_at
                    < settings.stale_grace_seconds
                ):
                    # Ride out transient blips on the last known-good value.
                    return self._last_good
                return StatusResult("error", "", "error", now)


app = Flask(__name__)
cache = StatusCache()


@app.route("/")
def index():
    return render_template("display.html")


@app.route("/api/status")
def api_status():
    result = cache.get()
    age = max(0.0, time.monotonic() - result.fetched_at)
    return jsonify(
        state=result.state,
        label=result.label,
        raw=result.raw_status,
        age_seconds=round(age, 1),
    )


@app.route("/api/images")
def api_images():
    import os

    images_dir = os.path.join(app.static_folder or "static", "images")
    try:
        names = sorted(
            f
            for f in os.listdir(images_dir)
            if f.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))
        )
    except FileNotFoundError:
        names = []
    return jsonify(images=[f"/static/images/{n}" for n in names])


@app.route("/healthz")
def healthz():
    """Process liveness. Intentionally 200 even if Webex is unreachable so
    the container is not restarted just because Webex is down."""
    return jsonify(status="ok"), 200


if __name__ == "__main__":
    # Local development only. In production this runs under gunicorn.
    app.run(host="0.0.0.0", port=8080, debug=True)
