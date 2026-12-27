"""Async Home Assistant REST API client."""

from __future__ import annotations

import datetime
import json
import logging
import re
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)

_SAFE_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")

# Services allowed even when Emergency Kill Switch is ON (notifications/alerts/camera snapshot/manual maint mark)
_KILL_SWITCH_EXEMPT_DOMAINS: frozenset[str] = frozenset({"zalo_bot", "notify", "tts", "input_button"})
_KILL_SWITCH_EXEMPT_SERVICES: frozenset[str] = frozenset({"camera.snapshot"})


class HARestClient:
    """Client for Home Assistant REST API."""

    def __init__(
        self,
        base_url: str,
        token: str,
        timeout_sec: float = 10.0,
        verify_ssl: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout_sec
        self._verify_ssl = verify_ssl
        self._client: httpx.AsyncClient | None = None
        self._kill_switch_checker: Callable[[], bool] | None = None

    def set_kill_switch_checker(self, checker: Callable[[], bool] | None) -> None:
        """Attach defense-in-depth Kill Switch gate blocking all direct device control calls."""
        self._kill_switch_checker = checker

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers=self._headers(),
                timeout=self._timeout,
                verify=self._verify_ssl,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    async def check_api(self) -> dict[str, Any]:
        """Verify HA API connectivity and token validity."""
        client = await self._get_client()
        resp = await client.get("/api/")
        resp.raise_for_status()
        return resp.json()

    async def get_config(self) -> dict[str, Any]:
        client = await self._get_client()
        resp = await client.get("/api/config")
        resp.raise_for_status()
        return resp.json()

    async def get_states(self) -> list[dict[str, Any]]:
        """Fetch all entity states from Home Assistant with stale-socket retry."""
        for attempt in range(2):
            client = await self._get_client()
            try:
                resp = await client.get("/api/states")
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, list) else []
            except (httpx.RemoteProtocolError, httpx.ConnectError) as exc:
                if attempt == 0:
                    logger.debug("Retrying HA get_states after transient %s", type(exc).__name__)
                    await self.close()
                    continue
                raise
        return []

    async def get_state(self, entity_id: str) -> dict[str, Any]:
        """Fetch a single entity state with stale-socket retry."""
        for attempt in range(2):
            client = await self._get_client()
            try:
                resp = await client.get(f"/api/states/{entity_id}")
                resp.raise_for_status()
                return resp.json()
            except (httpx.RemoteProtocolError, httpx.ConnectError) as exc:
                if attempt == 0:
                    logger.debug("Retrying HA get_state(%s) after transient %s", entity_id, type(exc).__name__)
                    await self.close()
                    continue
                raise
        return {}

    async def get_services(self) -> list[dict[str, Any]]:
        """Fetch all available domains and services from Home Assistant."""
        client = await self._get_client()
        resp = await client.get("/api/services")
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    async def call_service(
        self,
        domain: str,
        service: str,
        service_data: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Invoke a Home Assistant service with defense-in-depth Kill Switch guard and stale-socket retry."""
        dom_l = domain.strip().lower()
        srv_l = service.strip().lower()
        if (
            self._kill_switch_checker is not None
            and self._kill_switch_checker()
            and dom_l not in _KILL_SWITCH_EXEMPT_DOMAINS
            and f"{dom_l}.{srv_l}" not in _KILL_SWITCH_EXEMPT_SERVICES
        ):
            raise RuntimeError(
                f"Kill Switch khẩn cấp đang BẬT — từ chối gọi trực tiếp {domain}.{service}"
            )
        call_timeout = max(float(self._timeout), 25.0)
        for attempt in range(2):
            client = await self._get_client()
            try:
                resp = await client.post(
                    f"/api/services/{domain}/{service}",
                    json=service_data or {},
                    timeout=call_timeout,
                )
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, list) else []
            except httpx.ConnectError as exc:
                # Safe retry ONLY when TCP/TLS connection failed BEFORE request bytes were sent.
                # NEVER blindly retry on RemoteProtocolError or ReadTimeout because HA may have
                # already accepted and executed a non-idempotent command (pump/heater/toggle/script).
                if attempt == 0:
                    logger.debug(
                        "Retrying HA call_service %s.%s after pre-send ConnectError",
                        domain,
                        service,
                    )
                    await self.close()
                    continue
                raise
            except httpx.RemoteProtocolError:
                await self.close()
                raise
        return []

    async def get_camera_snapshot(self, camera_entity_id: str) -> bytes:
        """Fetch raw JPEG bytes from Home Assistant camera_proxy with stale-socket retry."""
        for attempt in range(2):
            client = await self._get_client()
            try:
                resp = await client.get(f"/api/camera_proxy/{camera_entity_id}")
                resp.raise_for_status()
                return resp.content
            except (httpx.RemoteProtocolError, httpx.ConnectError) as exc:
                if attempt == 0:
                    logger.debug("Retrying HA get_camera_snapshot(%s) after transient %s", camera_entity_id, type(exc).__name__)
                    await self.close()
                    continue
                raise
        return b""

    async def capture_and_fetch_snapshot(
        self,
        camera_entity_id: str,
        camera_key: str,
    ) -> tuple[bytes, str]:
        """Save camera.snapshot to /config/www and fetch the exact same JPEG via /local/."""
        import asyncio
        import time

        photo_path = f"/config/www/ai_security_{camera_key}.jpg"
        await self.call_service(
            "camera",
            "snapshot",
            {"entity_id": camera_entity_id, "filename": photo_path},
        )
        await asyncio.sleep(1.2)
        # Home Assistant Supervisor proxy only proxies /core/api/* (not /core/local/*),
        # so skip the guaranteed-404 /local/ fetch when running through Supervisor proxy.
        is_supervisor_proxy = self.base_url.endswith("/core") and "supervisor" in self.base_url
        if not is_supervisor_proxy:
            client = await self._get_client()
            try:
                resp = await client.get(f"/local/ai_security_{camera_key}.jpg?t={int(time.time() * 1000)}")
                resp.raise_for_status()
                return resp.content, photo_path
            except Exception:
                pass
        return await self.get_camera_snapshot(camera_entity_id), photo_path

    async def render_template(self, template: str) -> str:
        """Render a Home Assistant Jinja2 template via POST /api/template with stale-socket retry."""
        for attempt in range(2):
            client = await self._get_client()
            try:
                resp = await client.post("/api/template", json={"template": template})
                resp.raise_for_status()
                return resp.text
            except (httpx.RemoteProtocolError, httpx.ConnectError) as exc:
                if attempt == 0:
                    logger.debug("Retrying HA render_template after transient %s", type(exc).__name__)
                    await self.close()
                    continue
                raise
        return ""

    async def fetch_last_reported(self, entity_ids: list[str]) -> dict[str, str | None]:
        """Fetch live in-memory `last_reported` ISO timestamps via POST /api/template.

        Workaround for home-assistant/core#181392 where REST /api/states may return a stale
        `last_reported` value when an entity's state and attributes have not changed.
        """
        clean_eids: list[str] = []
        seen: set[str] = set()
        for raw in entity_ids:
            eid = str(raw or "").strip().lower()
            if eid and eid not in seen and _SAFE_ENTITY_ID_RE.match(eid):
                seen.add(eid)
                clean_eids.append(eid)
        if not clean_eids:
            return {}

        eids_json = json.dumps(clean_eids, ensure_ascii=True)
        template = (
            f"{{%- set eids = {eids_json} -%}}"
            "{%- set ns = namespace(items=[]) -%}"
            "{%- for eid in eids -%}"
            "{%- set st = states[eid] -%}"
            "{%- if st is not none and st.last_reported is defined and st.last_reported is not none -%}"
            "{%- set ns.items = ns.items + [(eid, st.last_reported.isoformat())] -%}"
            "{%- else -%}"
            "{%- set ns.items = ns.items + [(eid, none)] -%}"
            "{%- endif -%}"
            "{%- endfor -%}"
            "{{ dict(ns.items) | tojson }}"
        )
        raw_text = (await self.render_template(template)).strip()
        if not raw_text:
            raise RuntimeError("HA /api/template trả về chuỗi rỗng khi đọc last_reported")
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            raise RuntimeError("HA /api/template không trả về JSON object hợp lệ")
        return {
            eid: (str(parsed[eid]).strip() if parsed.get(eid) else None)
            for eid in clean_eids
        }

    async def fetch_entity_monitoring_metadata(self, entity_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Optionally fetch HA integration/config_entry, device_id, and area_name via POST /api/template.

        Used to group simultaneous entity outages by integration/area and distinguish healthy integrations
        with an `unknown` sensor from genuinely disconnected integrations. Gracefully returns `{}` if
        template helpers are unavailable on an older HA version.
        """
        clean_eids: list[str] = []
        seen: set[str] = set()
        for raw in entity_ids:
            eid = str(raw or "").strip().lower()
            if eid and eid not in seen and _SAFE_ENTITY_ID_RE.match(eid):
                seen.add(eid)
                clean_eids.append(eid)
            if len(clean_eids) >= 80:
                break
        if not clean_eids:
            return {}

        eids_json = json.dumps(clean_eids, ensure_ascii=True)
        template = (
            f"{{%- set eids = {eids_json} -%}}"
            "{%- set ns = namespace(items=[]) -%}"
            "{%- for eid in eids -%}"
            "{%- set cid = config_entry_id(eid) if config_entry_id is defined else none -%}"
            "{%- set dom = config_entry_attr(cid, 'domain') if (cid and config_entry_attr is defined) else none -%}"
            "{%- set did = device_id(eid) if device_id is defined else none -%}"
            "{%- set area = area_name(eid) if area_name is defined else none -%}"
            "{%- set ns.items = ns.items + [(eid, {'config_entry_id': cid, 'integration': dom, 'device_id': did, 'area': area})] -%}"
            "{%- endfor -%}"
            "{{ dict(ns.items) | tojson }}"
        )
        try:
            raw_text = (await self.render_template(template)).strip()
            if not raw_text:
                return {}
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                return {}
            out: dict[str, dict[str, Any]] = {}
            for eid in clean_eids:
                meta = parsed.get(eid)
                if isinstance(meta, dict):
                    out[eid] = {
                        "config_entry_id": str(meta["config_entry_id"]).strip() if meta.get("config_entry_id") else None,
                        "integration": str(meta["integration"]).strip().lower() if meta.get("integration") else None,
                        "device_id": str(meta["device_id"]).strip() if meta.get("device_id") else None,
                        "area": str(meta["area"]).strip() if meta.get("area") else None,
                    }
            return out
        except Exception as exc:
            logger.debug("Optional HA entity monitoring metadata template skipped: %s", exc)
            return {}

    async def get_history(
        self,
        entity_ids: list[str],
        *,
        hours_back: float = 2.0,
        end_time: datetime.datetime | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch minimal historical state series from HA /api/history/period for root-cause analysis."""
        clean_eids: list[str] = []
        seen: set[str] = set()
        for raw in entity_ids:
            eid = str(raw or "").strip().lower()
            if eid and eid not in seen and _SAFE_ENTITY_ID_RE.match(eid):
                seen.add(eid)
                clean_eids.append(eid)
            if len(clean_eids) >= 8:
                break
        if not clean_eids:
            return {}

        hrs = max(0.05, min(float(hours_back), 48.0))
        end_utc = (
            end_time.astimezone(datetime.timezone.utc)
            if end_time is not None and end_time.tzinfo is not None
            else datetime.datetime.now(datetime.timezone.utc)
        )
        start_utc = end_utc - datetime.timedelta(hours=hrs)
        start_iso = start_utc.isoformat()
        params = {
            "filter_entity_id": ",".join(clean_eids),
            "minimal_response": "1",
            "no_attributes": "1",
            "end_time": end_utc.isoformat(),
        }

        for attempt in range(2):
            client = await self._get_client()
            try:
                resp = await client.get(f"/api/history/period/{start_iso}", params=params)
                resp.raise_for_status()
                raw_data = resp.json()
                out: dict[str, list[dict[str, Any]]] = {eid: [] for eid in clean_eids}
                if isinstance(raw_data, list):
                    for series in raw_data:
                        if not isinstance(series, list) or not series:
                            continue
                        first = series[0] if isinstance(series[0], dict) else {}
                        eid = str(first.get("entity_id") or "").strip().lower()
                        if not eid or eid not in out:
                            continue
                        points: list[dict[str, Any]] = []
                        for pt in series:
                            if not isinstance(pt, dict):
                                continue
                            points.append(
                                {
                                    "state": pt.get("state"),
                                    "last_changed": pt.get("last_changed") or pt.get("last_updated"),
                                }
                            )
                        out[eid] = points
                return out
            except (httpx.RemoteProtocolError, httpx.ConnectError) as exc:
                if attempt == 0:
                    logger.debug("Retrying HA get_history after transient %s", type(exc).__name__)
                    await self.close()
                    continue
                raise
        return {eid: [] for eid in clean_eids}

    async def get_image_entity_bytes(self, image_entity_id: str) -> bytes | None:
        """Fetch raw image bytes from a Frigate/HA image.* entity via entity_picture."""
        st = await self.get_state(image_entity_id)
        entity_picture = (st.get("attributes") or {}).get("entity_picture")
        if not entity_picture:
            return None
        client = await self._get_client()
        resp = await client.get(str(entity_picture))
        resp.raise_for_status()
        return resp.content
