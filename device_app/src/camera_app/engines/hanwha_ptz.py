"""Hanwha Vision (Wisenet) PTZ cameras, driven over ONVIF.

Built on a QNP-6250R. PTZ, presets, snapshots, the clock and events all go over ONVIF
(see ``clients/hanwha.py`` for why that's a hand-rolled client rather than
onvif-zeep-async); SUNAPI is only used to switch the camera's analytics on.

**What the camera can detect.** Nothing classified: it has no person or vehicle
detection, over ONVIF or SUNAPI. It reports:

* motion, on the standard ``tns1:VideoSource/MotionAlarm`` topic;
* line crossing and area enter/exit from its intelligent video rules
  (``tnssamsung:VideoAnalytics``), which also don't know *what* crossed;
* tampering and auto-tracking.

Motion and intelligent video both become :attr:`MotionDetectEventType.motion`, the
same as Hikvision's unclassified VMD. The app acts on that only for the night
intruder alarm, so by day this camera doesn't trigger snapshots or notifications, the
same as an ANPR camera's motion. Tampering is logged.

**The camera's clock.** It's set to manual and can't be pointed at NTP: the camera sits
on the Doovit's LAN, which normally has no internet route, and shouldn't have one. So
the app is its clock source, the same as on Hikvision AcuSense. The QNP-6250R on the
bench had reset to 1 January 2000.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from pydoover.models import File

from ..clients.hanwha import HanwhaClient, OnvifEvent
from ..events import MotionDetectEvent, MotionDetectEventType
from .base import CameraBase
from .onvif_ptz import OnvifPTZMixin

log = logging.getLogger(__name__)

# How far the camera's clock may be out before it's rewritten, and how often it's
# checked. Every check is a SOAP round trip, so this is rate-limited rather than run on
# every main-loop pass.
MAX_CLOCK_DRIFT_SECS = 5
CLOCK_CHECK_INTERVAL = timedelta(minutes=1)

# While the camera says motion is ongoing, how often to tell the app the target is
# still there. The camera only reports the start and end of motion, so without this
# a target standing in frame longer than the alarm cooldown would look like it had
# gone.
CONTINUATION_EVERY_SECS = 5

# What the camera's analytics is switched to when it's off and the intruder alarm
# needs events. Motion only: line and area rules have to be drawn in the camera's own
# web UI, so turning on intelligent video without rules would detect nothing.
DEFAULT_DETECTION_TYPE = "MotionDetection"


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("1", "true")


class HanwhaPTZCamera(OnvifPTZMixin, CameraBase):
    # The position settles before the picture does. Measured on the QNP-6250R: for
    # about 2s after the motors stop, snapshots still show frames from before or during
    # the move, and at 0.6 zoom autofocus took until ~4.5s to converge (JPEG detail
    # 260 -> 97 -> 136 KB over that time). Without this, a preset tour uploads blurry
    # or wrong views.
    PRESET_SETTLE_SECS = 5.0

    def __init__(self, config, motion_detect_callback, sync_presets_func, clear_active_preset_func):
        super().__init__(config)
        self.last_position = None

        self.client: HanwhaClient = None
        self.on_motion_event_callback = motion_detect_callback
        self.sync_presets_func = sync_presets_func
        self.clear_active_preset_func = clear_active_preset_func

        self.event_subscription_task: asyncio.Task = None
        self._continuation_task: asyncio.Task = None
        # Sources the camera currently says have motion, e.g. ("MotionAlarm", token).
        self._active: set = set()

        self._clock_checked_at: datetime = None

    @property
    def configure_camera(self) -> bool:
        return bool(self.config.connection.configure_camera.value)

    async def setup(self):
        conn = self.config.connection
        self.client = HanwhaClient(
            conn.username.value,
            conn.password.value,
            conn.address.value,
            conn.control_port.value,
        )
        # Started whether or not the camera is up yet: with power management it's
        # often off when the app starts, and the subscription retries until it answers.
        self.event_subscription_task = asyncio.create_task(
            self.client.subscribe_events(self.on_camera_event)
        )
        return await self.connect()

    async def connect(self) -> bool:
        """Connect and bring the camera's settings into line. Returns whether it's up.

        Runs at setup and again from :meth:`ping` until it succeeds, so a camera that
        was powered off at startup still gets its clock and detection set once it
        comes up.
        """
        if self.connected:
            return True
        try:
            await self.client.connect()
        except Exception as e:
            log.info(f"Couldn't connect to Hanwha camera over ONVIF: {e}")
            return False

        await self.sync_camera_clock(force=True)
        await self.ensure_detection_enabled()
        return True

    @property
    def connected(self) -> bool:
        return self.client is not None and self.client.profile_token is not None

    async def close(self):
        # The tasks are awaited before the client closes: the event task unsubscribes
        # on its way out, and would otherwise reopen the session just closed.
        tasks = [
            t for t in (self.event_subscription_task, self._continuation_task) if t
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.client:
            await self.client.close()

    # --- Clock ---

    async def sync_camera_clock(
        self, max_drift_secs: int = MAX_CLOCK_DRIFT_SECS, force: bool = False
    ) -> bool:
        """Keep the camera's clock in step with ours. Returns whether it was set.

        Ours comes from the Doovit, which is NTP-synced. Called from the main loop, but
        only checks once every ``CLOCK_CHECK_INTERVAL`` unless ``force`` is set.
        """
        if not self.connected:
            return False
        now = datetime.now(tz=timezone.utc)
        if (
            not force
            and self._clock_checked_at is not None
            and now - self._clock_checked_at < CLOCK_CHECK_INTERVAL
        ):
            return False
        self._clock_checked_at = now

        try:
            camera_time = await self.client.get_time()
        except Exception as e:
            log.info(f"Failed to read camera clock: {e}")
            return False

        drift = abs((camera_time - now).total_seconds())
        if drift <= max_drift_secs:
            return False
        if not self.configure_camera:
            log.info(
                f"Camera clock is {drift:.0f}s out, but 'Configure Camera' is off; "
                f"leaving it."
            )
            return False

        log.info(
            f"Camera clock is {drift:.0f}s out (camera={camera_time.isoformat()}, "
            f"app={now.isoformat()}); correcting."
        )
        try:
            await self.client.set_time(datetime.now(tz=timezone.utc))
        except Exception as e:
            log.warning(f"Failed to set camera clock: {e}")
            return False
        return True

    # --- Detection ---

    async def ensure_detection_enabled(self):
        """Turn the camera's motion detection on if the intruder alarm needs it.

        The camera raises no motion or intelligent-video events while its analytics is
        ``Off``, which is how it ships. Only an ``Off`` camera is changed: if somebody
        has set up motion or line/area rules on it, those are left alone.
        """
        if not (self.configure_camera and self.config.alarm.intruder_alarm_enabled.value):
            return
        try:
            current = await self.client.get_detection_type()
            if current != "Off":
                return
            await self.client.set_detection_type(DEFAULT_DETECTION_TYPE)
        except Exception as e:
            log.warning(f"Couldn't enable the camera's motion detection: {e}")
            return
        log.info(
            f"Camera analytics was off; set it to {DEFAULT_DETECTION_TYPE} for the "
            f"intruder alarm."
        )

    async def on_camera_event(self, event: OnvifEvent):
        # A new subscription starts by replaying every property's current state. That's
        # not something happening now, so it never raises an alarm, but it does seed
        # which sources are already active.
        match event.name:
            case "MotionAlarm":
                key = ("MotionAlarm", event.source.get("Source"))
                await self._on_state(key, _truthy(event.data.get("State")), event)
            case "VideoAnalytics":
                # Intelligent video: line crossing / area enter / exit. Keyed by action
                # so a crossing and an entry at once are two detections.
                action = event.data.get("Action") or "unknown"
                key = ("VideoAnalytics", action)
                await self._on_state(key, _truthy(event.data.get("State")), event)
            case "TamperingDetection":
                if _truthy(event.data.get("Tampering")) and not event.is_initial_state:
                    log.warning("Camera reports tampering (view blocked or moved).")
            case "TrackingDetection":
                if _truthy(event.data.get("Tracking")):
                    log.info("Camera auto-tracking started.")
            case _:
                # Includes Hanwha's per-window MotionDetection, which fires alongside
                # MotionAlarm for the same motion; MotionAlarm is the one acted on.
                log.debug(f"Ignoring camera event {event.topic}: {event.data}")

    async def _on_state(self, key, active: bool, event: OnvifEvent):
        was_active = key in self._active
        if active:
            self._active.add(key)
        else:
            self._active.discard(key)

        if event.is_initial_state or not active or was_active:
            return

        log.info(f"Camera detected {key[0]} ({key[1]}): {event.data}")
        data = {"topic": event.topic, **event.source, **event.data}
        if event.time:
            data["time"] = event.time.isoformat()
        await self.on_motion_event_callback(
            MotionDetectEvent(MotionDetectEventType.motion, data, rule=key[0])
        )
        self._ensure_continuations()

    def _ensure_continuations(self):
        if self._continuation_task and not self._continuation_task.done():
            return
        self._continuation_task = asyncio.create_task(self._send_continuations())

    async def _send_continuations(self):
        while self._active:
            await asyncio.sleep(CONTINUATION_EVERY_SECS)
            if not self._active:
                return
            try:
                await self.on_motion_event_callback(
                    MotionDetectEvent(MotionDetectEventType.motion, {}, continuation=True)
                )
            except Exception as e:
                log.warning(f"Continuation handler failed: {e}", exc_info=e)

    # --- Media / housekeeping ---

    async def get_still_snapshot(self, rtsp_uri: str) -> File:
        snap = await self.client.get_snapshot()
        return File(
            filename="snapshot.jpg",
            data=snap,
            size=len(snap),
            content_type="image/jpeg",
        )

    async def reboot(self) -> str:
        return await self.client.reboot()

    async def ping(self, timeout: int):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if await self.connect() and await self.client.get_status():
                return True
            log.info("Failed to reach camera. Waiting 0.5sec...")
            await asyncio.sleep(0.5)

        log.info("Failed to reach camera in time, quitting...")
        return False
