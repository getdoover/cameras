"""Hanwha Vision (Wisenet) PTZ cameras, driven over ONVIF.

Built on a QNP-6250R. PTZ, presets, snapshots, the clock and events all go over ONVIF
(see ``clients/hanwha.py`` for why that's a hand-rolled client rather than
onvif-zeep-async); SUNAPI is only used for the analytics settings: switching motion
detection on, and the motion regions that detection zones are written to.

**What the camera can detect.** Nothing classified: it has no person or vehicle
detection, over ONVIF or SUNAPI. It reports:

* motion, per motion region on ``tnssamsung:MotionDetection`` (and for the whole
  camera on the standard ``tns1:VideoSource/MotionAlarm``);
* line crossing and area enter/exit from its intelligent video rules
  (``tnssamsung:VideoAnalytics``), which also don't know *what* crossed;
* tampering and auto-tracking.

Motion and intelligent video both become :attr:`MotionDetectEventType.motion`, the
same as Hikvision's unclassified VMD. The app acts on that only for the night
intruder alarm, so by day this camera doesn't trigger snapshots or notifications, the
same as an ANPR camera's motion. Tampering is logged.

**Detection zones** are the camera's motion regions: up to 8 polygons of 4-8 points.
A region's motion event says which region fired, so the app can tell which zone it was
and apply that zone's settings. With no zones drawn, the camera keeps one region
covering the whole frame (its factory state), so motion anywhere still counts; that
region isn't shown as a zone.

**The camera's clock.** It's set to manual and can't be pointed at NTP: the camera sits
on the Doovit's LAN, which normally has no internet route, and shouldn't have one. So
the app is its clock source, the same as on Hikvision AcuSense. The QNP-6250R on the
bench had reset to 1 January 2000.
"""

import asyncio
import io
import logging
from datetime import datetime, timedelta, timezone

from PIL import Image
from pydoover.models import File

from ..clients.hanwha import HanwhaClient, OnvifEvent
from ..clients.hanwha import MotionRegion
from ..events import (
    RULE_FIELD_DETECTION,
    DetectionZone,
    MotionDetectEvent,
    MotionDetectEventType,
    ZoneKind,
)
from .base import CameraBase, THUMBNAIL_FILENAME, THUMBNAIL_WIDTH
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


# Region limits, read off the QNP-6250R's SUNAPI attributes: 8 regions, 4 to 8 points
# each (3 is refused with error 604), sensitivity 1-100, duration 0-5s.
MAX_REGIONS = 8
MIN_REGION_POINTS = 4
MAX_REGION_POINTS = 8
MAX_REGION_DURATION_SECS = 5

# What a zone gets for anything it doesn't set. Deliberately calmer than the camera's
# own defaults (sensitivity 80, threshold 5%, no minimum duration): at those, a bench
# camera at dusk raised "motion" every 30s for over half an hour with nobody there, as
# the picture's gain and exposure hunted, and each burst became an intruder alarm.
# A person crossing the zone still clears all three easily.
DEFAULT_REGION_SENSITIVITY = 50
# Percent of the zone that must change before it counts; not exposed in the zone editor.
DEFAULT_REGION_THRESHOLD = 15
DEFAULT_REGION_DURATION_SECS = 3


def _shrink_jpeg(data: bytes, width: int) -> bytes:
    """Scale a JPEG down to ``width`` pixels wide, keeping its aspect ratio."""
    with Image.open(io.BytesIO(data)) as img:
        img.draft("RGB", (width, width))  # let the decoder skip detail we'd throw away
        img = img.convert("RGB")
        if img.width > width:
            img = img.resize((width, round(img.height * width / img.width)), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, "JPEG", quality=75, optimize=True)
        return out.getvalue()


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("1", "true")


class HanwhaPTZCamera(OnvifPTZMixin, CameraBase):
    # The position settles before the picture does. Measured on the QNP-6250R: for
    # about 2s after the motors stop, snapshots still show frames from before or during
    # the move, and at 0.6 zoom autofocus took until ~4.5s to converge (JPEG detail
    # 260 -> 97 -> 136 KB over that time). Without this, a preset tour uploads blurry
    # or wrong views.
    PRESET_SETTLE_SECS = 5.0

    ZONE_CAPABILITIES = {
        "supported": True,
        "max_zones": MAX_REGIONS,
        "min_points": MIN_REGION_POINTS,
        "max_points": MAX_REGION_POINTS,
        # The camera can't classify, so a zone is about where, never what.
        "targets": [],
        "supports_per_zone_targets": False,
        "supports_sensitivity": True,
        # The region's duration: how long motion must last before it counts.
        "supports_threshold": True,
        "threshold_min": 0,
        "threshold_max": MAX_REGION_DURATION_SECS,
        # A region has no on/off of its own; a zone is removed, not disabled.
        "supports_disable": False,
        "supports_notify": True,
        "kinds": {
            ZoneKind.intrusion.value: {
                "display_name": "Regular",
                "max_zones": MAX_REGIONS,
                "supports_threshold": True,
                "default_notify": DetectionZone.default_notify(ZoneKind.intrusion),
            },
        },
    }

    def __init__(self, config, motion_detect_callback, sync_presets_func, clear_active_preset_func):
        super().__init__(config)
        self.last_position = None

        self.client: HanwhaClient = None
        self.on_motion_event_callback = motion_detect_callback
        self.sync_presets_func = sync_presets_func
        self.clear_active_preset_func = clear_active_preset_func

        self.event_subscription_task: asyncio.Task = None
        self._continuation_task: asyncio.Task = None
        # Sources the camera currently says have motion, e.g. ("MotionDetection", 2).
        self._active: set = set()
        # Whether this camera reports motion per region. Every Hanwha seen so far does,
        # and then MotionAlarm (the same motion, without the region) is ignored.
        self._has_region_events = False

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
            case "MotionDetection":
                # Per region. The camera numbers windows from 0 and regions from 1:
                # window 1 fired exactly while SUNAPI's event status showed region 2.
                self._has_region_events = True
                try:
                    region = int(event.source.get("Window")) + 1
                except (TypeError, ValueError):
                    return
                await self._on_state(
                    ("MotionDetection", region),
                    _truthy(event.data.get("Motion")),
                    event,
                    rule=RULE_FIELD_DETECTION,
                    region_ids=[region],
                )
            case "MotionAlarm":
                # The same motion as the per-region events, for the whole camera. Only
                # used on a camera that doesn't report regions.
                if self._has_region_events:
                    return
                key = ("MotionAlarm", event.source.get("Source"))
                await self._on_state(key, _truthy(event.data.get("State")), event)
            case "VideoAnalytics":
                # Intelligent video: line crossing / area enter / exit. Keyed by action
                # so a crossing and an entry at once are two detections. The event
                # doesn't say which line or area, so these never match a zone.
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
                log.debug(f"Ignoring camera event {event.topic}: {event.data}")

    async def _on_state(
        self,
        key,
        active: bool,
        event: OnvifEvent,
        rule: str = None,
        region_ids: list = None,
    ):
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
            MotionDetectEvent(
                MotionDetectEventType.motion,
                data,
                rule=rule or key[0],
                region_ids=region_ids,
            )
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

    # --- Detection zones ---

    @staticmethod
    def _full_frame(size: tuple) -> list:
        width, height = size
        return [(0, 0), (width - 1, 0), (width - 1, height - 1), (0, height - 1)]

    @classmethod
    def _is_factory_region(cls, region: MotionRegion, size: tuple) -> bool:
        """The whole-frame region 1 the camera ships with, and that no zones restores."""
        return (
            region.index == 1
            and region.mode == "Inside"
            and sorted(region.points) == sorted(cls._full_frame(size))
        )

    async def get_detection_zones(self) -> list:
        regions, size = await self.client.get_motion_regions()
        width, height = size
        zones = []
        for region in regions:
            # "Outside" regions exclude motion rather than detect it; they're left to
            # whoever drew them in the camera's web page.
            if region.mode != "Inside" or self._is_factory_region(region, size):
                continue
            zones.append(
                DetectionZone(
                    id=region.index,
                    points=[(x / (width - 1), y / (height - 1)) for x, y in region.points],
                    sensitivity=region.sensitivity,
                    threshold_secs=region.duration,
                    kind=ZoneKind.intrusion,
                )
            )
        return zones

    async def set_detection_zones(self, zones: list) -> None:
        """Write zones to motion regions 1..n, in order, and remove the rest.

        Numbered by position, the same as the app numbers its zone records, so the two
        line up. With no zones, region 1 goes back to covering the whole frame, so
        clearing the zones means "motion anywhere" rather than "no motion at all".
        """
        zones = [z for z in zones if z.kind is ZoneKind.intrusion]
        if len(zones) > MAX_REGIONS:
            raise ValueError(f"This camera has {MAX_REGIONS} motion regions, got {len(zones)} zones")
        for n, zone in enumerate(zones, start=1):
            if not MIN_REGION_POINTS <= len(zone.points) <= MAX_REGION_POINTS:
                raise ValueError(
                    f"Zone {n} needs between {MIN_REGION_POINTS} and "
                    f"{MAX_REGION_POINTS} points, got {len(zone.points)}"
                )

        existing, size = await self.client.get_motion_regions()
        width, height = size

        wanted = []
        for n, zone in enumerate(zones, start=1):
            sensitivity = zone.sensitivity if zone.sensitivity is not None else DEFAULT_REGION_SENSITIVITY
            duration = (
                zone.threshold_secs
                if zone.threshold_secs is not None
                else DEFAULT_REGION_DURATION_SECS
            )
            wanted.append(
                MotionRegion(
                    index=n,
                    points=[
                        (round(x * (width - 1)), round(y * (height - 1)))
                        for x, y in zone.points
                    ],
                    sensitivity=max(1, min(100, sensitivity)),
                    threshold=DEFAULT_REGION_THRESHOLD,
                    duration=max(0, min(MAX_REGION_DURATION_SECS, duration)),
                )
            )
        if not wanted:
            wanted.append(
                MotionRegion(
                    index=1,
                    points=self._full_frame(size),
                    sensitivity=DEFAULT_REGION_SENSITIVITY,
                    threshold=DEFAULT_REGION_THRESHOLD,
                    duration=DEFAULT_REGION_DURATION_SECS,
                )
            )

        keep = {r.index for r in wanted}
        for region in existing:
            if region.index not in keep and region.mode == "Inside":
                await self.client.remove_motion_region(region.index)
        for region in wanted:
            await self.client.set_motion_region(region)

        # Zones only detect anything while motion detection is on.
        current = await self.client.get_detection_type()
        enabled = {"Off": "MotionDetection", "IntelligentVideo": "MDAndIV"}.get(current)
        if enabled:
            await self.client.set_detection_type(enabled)
            log.info(f"Camera analytics was {current}; set it to {enabled} for the zones.")

        log.info(f"Wrote {len(zones)} detection zone(s) to the camera.")

    # --- Media / housekeeping ---

    async def get_still_snapshot(self, rtsp_uri: str) -> File:
        snap = await self.client.get_snapshot()
        return File(
            filename="snapshot.jpg",
            data=snap,
            size=len(snap),
            content_type="image/jpeg",
        )

    async def get_thumbnail(self) -> File:
        """A 640px-wide JPEG of the current view, for the gallery and timeline.

        The base class grabs a frame with ffmpeg, which the slim image doesn't carry,
        so Hanwha snapshots went up with no thumbnail and the gallery loaded each
        full 1080p still instead. The camera can't hand over a small still itself (its
        snapshot is full resolution whichever profile is asked for), so shrink one
        here. It's taken before the PTZ moves on, like any thumbnail, so it shows the
        same view as the snapshot beside it.
        """
        try:
            snap = await self.client.get_snapshot()
            data = await asyncio.to_thread(_shrink_jpeg, snap, THUMBNAIL_WIDTH)
        except Exception as e:
            log.info(f"Couldn't build a thumbnail: {e}")
            return None
        return File(
            filename=THUMBNAIL_FILENAME,
            data=data,
            size=len(data),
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
