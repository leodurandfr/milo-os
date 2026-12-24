"""
Hardware configuration routes for Milo Client.

Provides endpoints for reading/writing hardware.json and triggering
the apply-hardware script (config.txt update + reboot). The card is a setting,
open to the LAN like the others; the reboot answers only this unit's server.
"""
import asyncio
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator, model_validator

from atomic_file import write_atomic
from server_secret import require_server_secret
from services import registration

logger = logging.getLogger(__name__)

APPLY_HARDWARE_SCRIPT = "/usr/local/bin/milo-client-apply-hardware"
# How long the reboot's answer waits for the script to fail: past it, the
# script is taken to be rebooting the unit.
APPLY_ANSWER_S = 2.0

# Exactly the overlay set of backend/hardware/registry.py::AUDIO_CARDS, restated
# here because the satellite has no access to it — and pinned by
# backend/tests/architecture/test_audio_overlay_allowlist.py, along with the same
# list in /usr/local/lib/milo/hardware-helpers.sh that the apply script reads.
VALID_OVERLAYS = {
    "hifiberry-dacplus-std",
    "hifiberry-dacplus-pro",
    "hifiberry-dacplusadcpro",
    "hifiberry-amp4pro",
    "hifiberry-amp100",
    "hifiberry-dacplushd",
}


class AudioUpdate(BaseModel):
    """Request body for PUT /api/hardware/audio."""
    audio_id: str
    overlay: str = ""
    volume_control: bool = True  # False for DAC cards (external amp manages volume)

    @field_validator("overlay")
    @classmethod
    def validate_overlay(cls, v):
        if v and v not in VALID_OVERLAYS:
            raise ValueError(f"Unknown overlay '{v}'. Valid: {sorted(VALID_OVERLAYS)}")
        return v

    @model_validator(mode="after")
    def validate_overlay_required(self):
        if self.audio_id != "none" and not self.overlay:
            raise ValueError("overlay is required when audio_id is not 'none'")
        return self


def _read_hardware_json() -> dict:
    """Read hardware.json, returning defaults if missing or invalid."""
    try:
        with open(registration.HARDWARE_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"audio": {"id": "none"}}


def _write_hardware_json(data: dict) -> None:
    """Atomic write to hardware.json, which the launcher and the apply helper read."""
    write_atomic(registration.HARDWARE_FILE, json.dumps(data, indent=2))


def _with_audio(config: dict, audio: dict) -> dict:
    """`config` holding `audio`, and what it replaces until the reboot.

    A block for the card already written (volume management switched) changes no
    card, so it keeps whatever change was waiting. A return to the running card
    ends that change.
    """
    written = config.get("audio", {"id": "none"})
    new = {key: value for key, value in config.items() if key != "replaces"}
    new["audio"] = audio
    pending = config.get("replaces")
    if pending and pending["boot_id"] != registration.boot_id():
        pending = None
    replaced = pending["audio"] if pending else written
    if (replaced.get("id"), replaced.get("overlay")) != (audio["id"], audio.get("overlay")):
        new["replaces"] = {"boot_id": registration.boot_id(), "audio": replaced}
    return new


def _restore_replaced_audio() -> None:
    """Put back the card the unit still runs on, its change not applied.

    Left on disk, the card that never came up would be reported at the next
    start of this app, and applied by whichever reboot comes next.
    """
    config = _read_hardware_json()
    replaced = config.pop("replaces", None)
    if not replaced or replaced["boot_id"] != registration.boot_id():
        return
    config["audio"] = replaced["audio"]
    try:
        _write_hardware_json(config)
    except OSError as e:
        logger.error(f"The card that still runs was not put back in hardware.json: {e}")
        return
    logger.info(f"Card change not applied: hardware.json is back to {config['audio'].get('id', 'none')}")


def create_hardware_router() -> APIRouter:
    """Creates hardware router for client-side hardware management."""
    router = APIRouter(prefix="/api/hardware", tags=["hardware"])
    # A card write and the script applying one never overlap: the script reads
    # the file, and its failure writes it back.
    lock = asyncio.Lock()
    applying: set[asyncio.Task] = set()

    async def apply_and_reboot() -> Optional[str]:
        """Run the apply script to its end. What made it fail, None when it did not."""
        async with lock:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "sudo", "-n", APPLY_HARDWARE_SCRIPT,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
            except OSError as e:
                error = f"Reboot script not started: {e}"
            else:
                _, stderr = await proc.communicate()
                # Negative means killed by a signal: the reboot it asked for.
                if proc.returncode <= 0:
                    return None
                error = f"Reboot script failed: {stderr.decode().strip() or f'Exit code {proc.returncode}'}"
            logger.error(error)
            _restore_replaced_audio()
            return error

    @router.get("")
    async def get_hardware():
        """hardware.json's audio block, and `running_audio`, the card in use,
        while a change waits for its reboot."""
        config = _read_hardware_json()
        running = registration.running_audio(config)
        config.pop("replaces", None)
        if running != config.get("audio", {}):
            config["running_audio"] = running
        return config

    @router.put("/audio")
    async def set_audio(request: AudioUpdate):
        """
        Update the audio card configuration.

        Writes hardware.json with the provided audio_id and overlay.
        Does NOT reboot — call POST /api/hardware/reboot separately.
        """
        if request.audio_id == "none":
            audio = {"id": "none"}
        else:
            audio = {
                "id": request.audio_id,
                "overlay": request.overlay,
                "volume_control": request.volume_control,
            }

        async with lock:
            try:
                _write_hardware_json(_with_audio(_read_hardware_json(), audio))
            except OSError as e:
                logger.error(f"Hardware config not written: {e}")
                raise HTTPException(status_code=500, detail=f"hardware.json not written: {e}") from e
        logger.info(f"Hardware config updated: audio_id={request.audio_id}")
        return {"status": "success", "audio": audio}

    @router.post("/reboot", dependencies=[Depends(require_server_secret)])
    async def reboot():
        """
        Apply hardware configuration and reboot.

        Runs milo-client-apply-hardware which modifies config.txt
        and reboots the system. Only for this unit's server
        (`server_secret.py`): for a speaker still waiting to be configured,
        which no admission has reached, this is the request that pins it.

        The script is followed to its end, past the answer: one that fails late
        gives the running card back to hardware.json like one that fails at once.
        """
        task = asyncio.create_task(apply_and_reboot())
        applying.add(task)
        task.add_done_callback(applying.discard)
        done, _ = await asyncio.wait({task}, timeout=APPLY_ANSWER_S)
        if done and (error := task.result()):
            raise HTTPException(status_code=500, detail=error)

        logger.info("Reboot triggered via milo-client-apply-hardware")
        return {"status": "success", "message": "Rebooting..."}

    return router
