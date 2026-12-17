"""PTZ control shared by the engines that drive their camera over ONVIF.

Bosch and Hanwha both move the camera with the same ONVIF PTZ calls, so the RPC
handlers, the move-settling logic and the preset tour for snapshots live here. An
engine mixes this in ahead of its camera base class and provides a ``client`` with:

* ``get_ptz_position()``, ``absolute_move()``, ``relative_move()``,
  ``continuous_move()``, ``stop()``
* ``get_presets(fetch)``, ``goto_preset()``, ``create_preset()``, ``delete_preset()``
* the ``*_velocity_range`` / ``*_position_range`` attributes, each a ``(min, max)``
  pair from the camera's PTZ configuration options.
"""

import asyncio
import logging
import re

from pydoover import rpc
from pydoover.models import File

from ..app_config import Mode
from ..events import CAMERA_CONTROL_CHANNEL, PTZControlEvent

log = logging.getLogger(__name__)


class OnvifPTZMixin:
    # How long to wait after the camera reports it has stopped moving before taking a
    # preset's snapshot. Some cameras' snapshot endpoints keep serving the previous
    # view for a while after the motors stop; see the engines that set this.
    PRESET_SETTLE_SECS = 0.0

    last_position = None

    @staticmethod
    def normalise(value, actual_range, desired_range):
        prop = desired_range[0] + (value - actual_range[0]) * (
            desired_range[1] - desired_range[0]
        ) / (actual_range[1] - actual_range[0])
        return max(min(prop, desired_range[1]), desired_range[0])

    def validate_value(self, value, min_val, max_val, new_min, new_max):
        value = max(min(value, max_val), min_val)
        if new_min <= value <= new_max:
            return value
        return self.normalise(value, (min_val, max_val), (new_min, new_max))

    async def fetch_presets(self) -> list[str]:
        presets = await self.client.get_presets(fetch=True)
        return list(presets.keys())

    async def get_position(self, fetch: bool = False):
        if fetch is False and self.last_position is not None:
            return self.last_position

        pos = await self.client.get_ptz_position()
        self.last_position = pos
        return pos

    async def check_for_move_complete(self, timeout: float = 10.0):
        # ONVIF GotoPreset / AbsoluteMove return before the camera has actually
        # started moving — an immediate GetStatus reports the pre-move IDLE
        # state. Give the camera a beat, then detect completion via position
        # stability (camera-agnostic, doesn't rely on MoveStatus reporting).
        await asyncio.sleep(0.3)

        last_pos = None
        stable = 0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            try:
                pos = await self.client.get_ptz_position()
            except Exception:
                return
            if last_pos is not None and all(abs(p - l) < 1e-3 for p, l in zip(pos, last_pos)):
                stable += 1
                if stable >= 2:
                    return
            else:
                stable = 0
            last_pos = pos
            await asyncio.sleep(0.15)

    @rpc.handler("stop", channel=CAMERA_CONTROL_CHANNEL)
    async def on_stop(self, ctx, payload):
        await self.client.stop()
        await self.check_for_move_complete()

    @rpc.handler("zoom", parser=float, channel=CAMERA_CONTROL_CHANNEL)
    async def on_zoom(self, ctx, payload: float):
        pan, tilt, _ = await self.get_position(fetch=True)
        zoom = self.normalise(payload, (0, 100), self.client.zoom_position_range)
        await self.client.absolute_move(pan, tilt, zoom)
        await self.check_for_move_complete()
        await self.clear_active_preset_func()

    @rpc.handler("pantilt_continuous", parser=PTZControlEvent.from_dict, channel=CAMERA_CONTROL_CHANNEL)
    async def on_pantilt_continuous(self, ctx, payload: PTZControlEvent):
        pan = self.normalise(payload.pan, (-1, 1), self.client.pan_velocity_range)
        tilt = self.normalise(payload.tilt, (-1, 1), self.client.tilt_velocity_range)
        log.info(f"pan-tilting continuous: {pan}, {tilt}")
        await self.client.continuous_move(pan, tilt, 0)
        await self.clear_active_preset_func()

    @rpc.handler("pantilt_absolute", parser=PTZControlEvent.from_dict, channel=CAMERA_CONTROL_CHANNEL)
    async def on_pantilt_absolute(self, ctx, payload: PTZControlEvent):
        log.info(f"pan-tilting absolute: {payload.pan}, {payload.tilt}")
        curr_pos = await self.get_position()
        pan = self.normalise(payload.pan, (-1, 1), self.client.pan_position_range)
        tilt = self.normalise(payload.tilt, (-1, 1), self.client.tilt_position_range)
        await self.client.absolute_move(pan, tilt, curr_pos[2])
        await self.check_for_move_complete()
        await self.clear_active_preset_func()

    @rpc.handler("zoom_continuous", parser=float, channel=CAMERA_CONTROL_CHANNEL)
    async def on_zoom_continuous(self, ctx, payload: float):
        zoom_speed = self.normalise(payload, (-100, 100), self.client.zoom_velocity_range)
        await self.client.continuous_move(0, 0, zoom_speed)
        await self.clear_active_preset_func()

    @rpc.handler("goto_preset", parser=str, channel=CAMERA_CONTROL_CHANNEL)
    async def on_goto_preset(self, ctx, payload: str):
        log.info(f"moving to preset {payload}")
        await self.client.goto_preset(payload)
        await self.sync_presets_func(payload)
        await self.check_for_move_complete()

    @rpc.handler(re.compile(r"incremental_.*"), channel=CAMERA_CONTROL_CHANNEL, parser=float)
    async def on_incremental(self, ctx, payload: float):
        amount = self.validate_value(payload, -100, 100, -1, 1)
        log.info(f"incremental moving: {ctx.method}, {amount}")

        if ctx.method == "incremental_pan":
            await self.client.relative_move(amount, 0, 0)
        elif ctx.method == "incremental_tilt":
            await self.client.relative_move(0, amount, 0)
        elif ctx.method == "incremental_zoom":
            await self.client.relative_move(0, 0, amount)

        await self.clear_active_preset_func()

    @rpc.handler("create_preset", parser=str, channel=CAMERA_CONTROL_CHANNEL)
    async def on_create_preset(self, ctx, payload: str):
        log.info(f"creating preset {payload}")
        await self.client.create_preset(payload)
        await self.sync_presets_func(payload)

    @rpc.handler("delete_preset", parser=str, channel=CAMERA_CONTROL_CHANNEL)
    async def on_delete_preset(self, ctx, payload: str):
        log.info(f"deleting preset {payload}")
        await self.client.delete_preset(payload)
        await self.sync_presets_func()

    async def get_snapshot(self) -> list[File]:
        if Mode(self.config.snapshot.mode.value) is Mode.video:
            func = self.get_video_snapshot
        else:
            func = self.get_still_snapshot

        files = []

        presets = await self.fetch_presets()
        if presets:
            for preset in presets:
                log.info(f"Taking snapshot at {preset}...")
                try:
                    await self.client.goto_preset(preset)
                    await self.check_for_move_complete()
                    if self.PRESET_SETTLE_SECS:
                        await asyncio.sleep(self.PRESET_SETTLE_SECS)
                    file = await func(self.config.rtsp_uri)
                    # Thumbnail while we're still pointed here — the camera moves on
                    # to the next preset in a moment.
                    capture = await self.build_capture(preset, file)
                except Exception as e:
                    log.info(f"Failed to take snapshot: {e}")
                else:
                    files.append(capture)
        else:
            try:
                file = await func(self.config.rtsp_uri)
                capture = await self.build_capture("snapshot", file)
            except Exception as e:
                log.info(f"Failed to take snapshot: {e}")
            else:
                files.append(capture)

        log.info(f"Sending {len(files)} snapshots...")
        return files
