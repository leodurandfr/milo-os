# backend/api/routing.py
"""
API routes for audio routing management — the whole /api/routing namespace.

Multiroom on/off and the snapserver server-config surface live together
because they are one namespace. They used to be two routers in two layers,
one serving a sub-prefix of the other's, and a quarter of the commits
touching either touched both.
"""
import asyncio
import logging
from typing import TYPE_CHECKING, Optional

import aiohttp
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.api.models import SnapcastCalibrationRequest, SnapcastServerConfigRequest
from backend.api.responses import MultiroomSetResponse
from backend.api.route_helpers import CONTRACTED, api_error_handler
from backend.config.constants import CLIENT_API_PORT
from backend.core.multiroom.routing import (
    SERVER_CONFIG_KEYS,
    SNAPCLIENT_LIMITS,
    MultiroomDisabledError,
    SnapclientEnv,
    resolve_snapclient_config,
)
from backend.core.multiroom.snapcast import NETWORK_PRESETS, SUPPORTED_CODECS
from backend.shared.fanout import failed_members

if TYPE_CHECKING:
    from backend.core.multiroom.calibration_service import CalibrationService
    from backend.core.multiroom.client_registry import ClientRegistryService
    from backend.core.multiroom.routing import AudioRoutingService
    from backend.core.multiroom.snapcast import SnapcastService
    from backend.core.settings import SettingsService
    from backend.core.state import AudioStateMachine


logger = logging.getLogger(__name__)


class MultiroomRequest(BaseModel):
    """Request to enable/disable multiroom mode."""
    enabled: bool


def _validate_snapclient_value(key: str, value) -> None:
    """Reject a snapclient value outside SNAPCLIENT_LIMITS, or pass silently.

    This is the only gate the pair passes through. Both keys leave `config`
    before it reaches SnapcastService, so the validators there never saw them:
    an out-of-range buffer_time used to be persisted, written to snapclient.env
    and pushed to every satellite, each end clamping it its own way.
    """
    if value is None:
        return
    low, high = SNAPCLIENT_LIMITS[key]
    if not isinstance(value, int) or not low <= value <= high:
        logger.error(f"Invalid snapclient_{key}: {value}")
        raise HTTPException(
            status_code=400,
            detail=f"snapclient_{key} must be an integer between {low} and {high}"
        )


def create_routing_router(
    routing_service: "AudioRoutingService",
    state_machine: "AudioStateMachine",
    snapcast_service: "SnapcastService",
    settings_service: Optional["SettingsService"] = None,
    client_registry_service: Optional["ClientRegistryService"] = None,
    calibration_service: Optional["CalibrationService"] = None,
):
    """Creates the /api/routing router (multiroom mode + snapcast server config)."""
    router = APIRouter(prefix="/api/routing", tags=["routing"])

    # === Multiroom mode ===

    @router.put("/multiroom", response_model=MultiroomSetResponse, openapi_extra=CONTRACTED)
    async def set_multiroom_enabled(request: MultiroomRequest):
        """Enables/disables multiroom mode"""
        async with api_error_handler("Error changing multiroom state", logger):
            multiroom_enabled = request.enabled

            success = await routing_service.set_multiroom_enabled(multiroom_enabled)
            if not success:
                logger.error("Failed to change multiroom state to %s", multiroom_enabled)
                raise HTTPException(status_code=500, detail="Failed to change multiroom state")

            # Read after the transition: the source it carried is the one active
            # when it took the lock, not the one active when this request arrived.
            return {
                "status": "success",
                "multiroom_enabled": multiroom_enabled,
                "source": state_machine.system_state.active_source.value,
            }

    # === WebSocket utility functions ===

    # === Remote client propagation ===

    async def _push_snapclient_config_to_remotes(buffer_time: int, fragments: int):
        """Push snapclient ALSA buffer config to all online remote clients.

        Must run BEFORE the snapserver restart: after the restart, all clients
        briefly disconnect and `registry.get_online_clients()` returns []. Pushing
        while remotes are still connected to the OLD snapserver lets them rewrite
        their env and restart themselves; they then reconnect to the NEW snapserver
        (once it's back) with the new buffer_time already in place.
        """
        if not client_registry_service:
            logger.debug("No client_registry_service available, skipping remote push")
            return

        online_clients = client_registry_service.get_online_clients()
        remote_clients = [c for c in online_clients if c.ip != "127.0.0.1"]
        if not remote_clients:
            logger.debug("No remote clients to push snapclient config to")
            return

        logger.info(
            f"Snapclient config push: buffer_time={buffer_time}ms, fragments={fragments}, "
            f"targeting {len(remote_clients)} remote(s)"
        )

        payload = {"buffer_time": buffer_time, "fragments": fragments}
        timeout = aiohttp.ClientTimeout(total=10)

        async def _push_to_client(client) -> bool:
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    url = f"http://{client.ip}:{CLIENT_API_PORT}/snapclient/config"
                    async with session.put(url, json=payload) as response:
                        if response.status == 200:
                            logger.info(f"Snapclient config pushed to {client.name} ({client.ip})")
                            return True
                        body = await response.text()
                        logger.warning(f"Failed to push config to {client.name}: {response.status} {body}")
                        return False
            except Exception as e:
                logger.warning(f"Could not reach {client.name} ({client.ip}): {e}")
                return False

        results = await asyncio.gather(*[_push_to_client(c) for c in remote_clients], return_exceptions=True)
        failed_members(logger, "Snapclient config", [c.name for c in remote_clients], results)

    # === Snapcast server config ===

    @router.get("/snapcast/server-config")
    async def get_snapcast_server_config():
        """Get server configuration + static capabilities (codec list, presets).

        Capabilities are the single source the frontend builds its codec
        options and quality presets from — they are returned even when the
        snapserver itself is unavailable.

        A config is either one the server reported, or absent when the read
        failed: `status: "error"` with `config: null`. `get_server_config` flattens a failed read to {}
        (a `Server.GetStatus` that times out on a busy Pi, the socket still
        open), and answering that as `config: {}` let the settings page fill
        every field with its defaults and show them as the running values —
        then PUT them back on the next Apply, over the real snapserver.conf
        and every satellite's buffer.
        """
        capabilities = {"codecs": SUPPORTED_CODECS, "presets": NETWORK_PRESETS}

        def unavailable(reason: str) -> dict:
            return {"status": "error", "config": None,
                    "capabilities": capabilities, "error": reason}

        try:
            if not snapcast_service.control_connected:
                return unavailable("Snapcast server not available")

            config = await snapcast_service.get_server_config()
            if not config:
                return unavailable("Snapcast server did not report its configuration")

            # snapclient_buffer_time from settings — reported as it will be
            # applied (defaulted and clamped), not as it happens to be stored.
            snapclient_buffer_time, _ = await resolve_snapclient_config(settings_service)
            config["snapclient_buffer_time"] = snapclient_buffer_time

            return {"status": "success", "config": config, "capabilities": capabilities}
        except Exception as e:
            logger.error(f"Error getting server config: {e}")
            return unavailable(str(e))

    @router.put("/snapcast/server-config")
    async def update_server_config(payload: SnapcastServerConfigRequest):
        """Replace the server configuration (idempotent full write).

        Refused in direct mode. Both snapcast units are stopped there, and every
        step below ends in a `systemctl restart` — a verb that STARTS a stopped
        unit. Applying a buffer_time in direct mode would therefore raise
        snapserver and snapclient behind AudioRoutingService's back, and
        snapclient would take hw:Loopback,0,0 while routing.env still points
        milo_roc at it: the next direct-mode source opens a busy device and
        plays silence until a reboot or a manual multiroom toggle. The whole
        write runs under the routing lock (`snapcast_config_held`), which reads
        the mode there: a disable waits for a write in flight, a write waits for
        a disable, and two writes run one after the other.

        The gate is the MODE, not a liveness probe of snapserver. A daemon that
        is enabled but down is exactly when rewriting snapserver.conf is the
        repair — the conf is written before the restart — and probing liveness
        would 409 that away, leaving a failed unit with no way back from the UI.
        `logger.warning`, not error: ERROR is what WebSocketLogHandler turns into
        a house-wide red banner, and a client-state conflict is not a backend
        failure.
        """
        async with api_error_handler("Error updating server config", logger):
            try:
                async with routing_service.snapcast_config_held():
                    return await _write_server_config(payload.config.copy())
            except MultiroomDisabledError as e:
                logger.warning("Refusing server-config write: multiroom is off")
                raise HTTPException(status_code=409, detail=str(e))

    async def _write_server_config(config: dict) -> dict:
        """Steps 1-5 of a server-config write. Runs under the routing lock."""
        # Extract snapclient config (not part of snapserver.conf)
        snapclient_buffer_time = config.pop("snapclient_buffer_time", None)
        snapclient_fragments = config.pop("snapclient_fragments", None)
        _validate_snapclient_value("buffer_time", snapclient_buffer_time)
        _validate_snapclient_value("fragments", snapclient_fragments)
        # The snapserver half too, before step 1: steps 1-3 reach settings.json
        # and every satellite, so a body step 4 refused left the fleet on a
        # buffer_time the caller was told had failed. The validator logs why.
        if not snapcast_service.validate_config(config):
            raise HTTPException(status_code=400, detail="Invalid snapserver config")

        # Snapclient buffer settings must be propagated to remotes BEFORE
        # the snapserver restart: the restart disconnects every client, and
        # the registry returns no online remotes for ~1 s. Pushing first
        # (while remotes are still connected to the OLD snapserver) lets
        # them rewrite their env and restart themselves; they then reconnect
        # to the NEW snapserver with the updated buffer_time already applied.
        #
        # 1. Persist to settings.json (source of truth), in one write so a crash
        # can't split a configuration: snapserver.conf is the system slot's, and
        # the boot reconcile writes these into the one an update brings.
        # Strict, because the steps below push these values to every satellite,
        # to the local snapclient and to snapserver: a swallowed write would
        # leave the whole fleet running a buffer_time settings.json never took,
        # and losing it on the next boot — the split-brain set_settings_strict
        # exists for.
        updates = {f'multiroom.{key}': config[key] for key in SERVER_CONFIG_KEYS if key in config}
        if snapclient_buffer_time is not None:
            updates['multiroom.snapclient_buffer_time'] = snapclient_buffer_time
            if snapclient_fragments is not None:
                updates['multiroom.snapclient_fragments'] = snapclient_fragments
        if settings_service and updates:
            await settings_service.set_settings_strict(updates)

        if snapclient_buffer_time is not None:
            # Resolve the effective fragments through the one clamped read
            # path. An explicit value was validated above; a *stored* one
            # used to be passed through raw, and the two consumers below
            # disagreed about it: SnapclientEnv clamps it to 8 for the local
            # speaker while the satellites received it unbounded and
            # answered 422 — one house on two ALSA buffer settings.
            effective_fragments = snapclient_fragments
            if effective_fragments is None:
                _, effective_fragments = await resolve_snapclient_config(settings_service)

            # 2. Regenerate local snapclient.env with the resolved values
            await SnapclientEnv.regenerate(snapclient_buffer_time, effective_fragments)

            # 3. Push to remotes and AWAIT — must complete before snapserver restart
            await _push_snapclient_config_to_remotes(snapclient_buffer_time, effective_fragments)

        # 4. Write snapserver.conf, then restart snapserver on it — through the
        # routing service, which owns every systemctl verb on the snapcast units
        # — and wait for the control socket every later request rides.
        if not await snapcast_service.write_server_config(config):
            logger.error("snapserver rejected the config update")
            raise HTTPException(status_code=502, detail="Snapserver config update failed")
        if not (await routing_service.restart_snapserver()
                and await snapcast_service.wait_for_control()):
            logger.error("snapserver did not come back on its new config")
            raise HTTPException(status_code=502, detail="Snapserver config update failed")

        # 5. Restart local snapclient to pick up the new env (after
        # snapserver restart so it reconnects cleanly to the new server).
        # A refused restart is not cosmetic: every satellite is now on the
        # new buffer_time and the local speaker is still on the old one, so
        # it must reach the caller rather than a log line under a "services
        # restarted" answer.
        if snapclient_buffer_time is not None:
            unit = routing_service.snapclient_service
            if not await routing_service.restart_snapclient():
                logger.error(f"Failed to restart {unit} with buffer_time={snapclient_buffer_time}ms")
                raise HTTPException(
                    status_code=502,
                    detail=f"Configuration saved but {unit} did not restart"
                )
            logger.info(f"Local snapclient restarted with buffer_time={snapclient_buffer_time}ms")

        return {
            "status": "success",
            "message": "Configuration updated and services restarted"
        }

    # === Automatic analysis ===

    @router.post("/snapcast/calibration")
    async def start_calibration(payload: SnapcastCalibrationRequest):
        """Measure the fleet and propose a configuration.

        Answers as soon as the run starts; the proposal arrives over WS, because
        measuring takes tens of seconds. The analysis never writes: what it
        computes is applied by the caller through PUT /snapcast/server-config,
        so this house keeps exactly one writer for that resource.
        """
        async with api_error_handler("Error starting calibration", logger):
            if calibration_service is None:
                logger.error("Calibration requested but the service is not wired")
                raise HTTPException(status_code=503, detail="Calibration unavailable")

            if not calibration_service.start(payload.quality):
                raise HTTPException(status_code=409, detail="An analysis is already running")

            return {"status": "success", "message": "Analysis started"}

    @router.get("/snapcast/calibration")
    async def get_calibration():
        """Whether an analysis is running, and the last proposal.

        The progress and result events are WS deltas, and deltas are never
        replayed: a tab backgrounded across a run has to be able to refetch what
        it missed, or it shows an idle screen over a finished analysis.
        """
        async with api_error_handler("Error reading calibration state", logger):
            if calibration_service is None:
                return {"status": "success", "running": False, "result": None}
            return {
                "status": "success",
                "running": calibration_service.running,
                "result": calibration_service.last_result,
                # Without these a tab that loads mid-run draws an empty bar and
                # "0 s left" for the rest of the analysis: the duration only
                # ever travelled on the progress event it had already missed.
                **calibration_service.progress,
            }

    @router.delete("/snapcast/calibration")
    async def forget_calibration():
        """Forget the last proposal — the caller left it unapplied.

        The result is evidence for a configuration that was never written, and
        it outlives the panel on this side: without this the measurements came
        back on the next open, describing a setting the unit does not run.

        Idempotent, and it never interrupts a run: with nothing stored there is
        nothing to forget.
        """
        async with api_error_handler("Error clearing calibration state", logger):
            if calibration_service is not None:
                calibration_service.forget()
            return {"status": "success"}

    return router
