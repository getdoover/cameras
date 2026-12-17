"""Hanwha Vision (Wisenet) client: ONVIF first, SUNAPI where ONVIF falls short.

Written against a QNP-6250R PTZ (firmware 2.21.11, ONVIF 20.12). Two quirks of that
camera shape this client, and are why it doesn't use onvif-zeep-async like the Bosch
client does:

* **HTTPS only.** Out of the box the camera's web policy is ``HTTPSProprietary``: port
  80 only redirects to 443, and the redirect turns a SOAP POST into a GET, which breaks.
  onvif-zeep-async builds its device URL as ``http://``, so it can never reach the device
  service. We leave the policy alone rather than open plain HTTP on the camera.
* **HTTP digest, not WS-Security.** The camera rejects a WS-UsernameToken with
  ``ter:NotAuthorized``, even with the token's timestamp matched to the camera's clock,
  but accepts the same request with HTTP digest auth. onvif-zeep-async can only send a
  UsernameToken for SOAP calls.

So this speaks ONVIF directly: a handful of SOAP envelopes posted over aiohttp with its
digest middleware, parsed with ElementTree. That covers device info, the clock, Media2
streams and snapshots, PTZ, presets and pull-point events.

SUNAPI (``/stw-cgi``) only covers what ONVIF can't: the analytics settings (motion
detection on/off, and the motion regions that detection zones are written to). The
camera's ONVIF Analytics service supports rules but no modules, and has no metadata, so
those settings exist only in SUNAPI.

The camera has no object classification. Its events are motion, line/area intelligent
video (which doesn't know what crossed), tampering and auto-tracking. See
``engines/hanwha_ptz.py`` for how those map onto the app's events.
"""

import asyncio
import json
import logging
import re
import ssl
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

import aiohttp
from aiohttp import DigestAuthMiddleware

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 20

# ONVIF on these cameras is served only over HTTPS. The config's control port defaults
# to 80 (right for Dahua), and on a Hanwha port 80 only redirects, so 80 is read as
# "the default" and swapped for 443.
HTTPS_PORT = 443

# How long a pull-point subscription lives before it must be renewed, and how often we
# renew it. Renewing at half its life leaves room for one missed renew.
SUBSCRIPTION_SECS = 120
RENEW_EVERY_SECS = 60
# How long one PullMessages call waits for events before returning empty.
PULL_TIMEOUT_SECS = 10
# Back-off after the subscription fails, before making a new one.
RESUBSCRIBE_DELAY_SECS = 5

# Preset names the camera accepts: 1-12 letters or digits. It refuses anything else
# with a bare "Invalid preset name", or "Action Failed" when it's too long, so names
# are checked here to give a message that says what's wrong.
PRESET_NAME = re.compile(r"[A-Za-z0-9]{1,12}")

NS = {
    "s": "http://www.w3.org/2003/05/soap-envelope",
    "tds": "http://www.onvif.org/ver10/device/wsdl",
    "tr2": "http://www.onvif.org/ver20/media/wsdl",
    "tev": "http://www.onvif.org/ver10/events/wsdl",
    "tptz": "http://www.onvif.org/ver20/ptz/wsdl",
    "tt": "http://www.onvif.org/ver10/schema",
    "wsnt": "http://docs.oasis-open.org/wsn/b-2",
    "wsa5": "http://www.w3.org/2005/08/addressing",
}

DEVICE_NS = NS["tds"]
MEDIA2_NS = NS["tr2"]
EVENTS_NS = NS["tev"]
PTZ_NS = NS["tptz"]

# Where each service lives if GetServices doesn't say. These are the QNP-6250R's paths.
DEFAULT_PATHS = {
    DEVICE_NS: "/onvif/device_service",
    MEDIA2_NS: "/onvif/media_service",
    EVENTS_NS: "/onvif/event_service",
    PTZ_NS: "/onvif/ptz_service",
}

ENVELOPE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<s:Envelope xmlns:s="{s}" xmlns:tds="{tds}" xmlns:tr2="{tr2}" xmlns:tev="{tev}" '
    'xmlns:tptz="{tptz}" xmlns:tt="{tt}" xmlns:wsnt="{wsnt}">'
    "<s:Body>{{body}}</s:Body></s:Envelope>"
).format(**NS)


class HanwhaError(Exception):
    """The camera refused a request, or answered with something we can't use."""


def _q(prefix: str, tag: str) -> str:
    return f"{{{NS[prefix]}}}{tag}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(el: ET.Element, local_name: str) -> ET.Element | None:
    """First descendant with this local name, whatever its namespace.

    The camera is consistent about namespaces, but they are noise here: element names
    like ``Position`` or ``Uri`` aren't ambiguous within one response.
    """
    for child in el.iter():
        if _local(child.tag) == local_name:
            return child
    return None


def _findall(el: ET.Element, local_name: str) -> list[ET.Element]:
    return [c for c in el.iter() if _local(c.tag) == local_name]


def _text(el: ET.Element, local_name: str, default: str = None) -> str | None:
    found = _find(el, local_name)
    if found is None or found.text is None:
        return default
    return found.text.strip()


def _soap_fault(root: ET.Element) -> str | None:
    fault = _find(root, "Fault")
    if fault is None:
        return None
    codes = [v.text for v in _findall(fault, "Value") if v.text]
    reason = _text(fault, "Text", "")
    return f"{' / '.join(codes)}: {reason}".strip(": ")


@dataclass
class OnvifEvent:
    """One NotificationMessage from a pull point, flattened.

    ``name`` is the last topic segment with its prefix stripped (``MotionAlarm``,
    ``VideoAnalytics``...), which is what the engine dispatches on. ``operation`` is
    the property operation: ``Initialized`` for the state dump a new subscription
    starts with, ``Changed`` for real transitions, and ``None`` for stateless events.
    """

    topic: str
    operation: str | None
    time: datetime | None
    source: dict = field(default_factory=dict)
    data: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.topic.rsplit("/", 1)[-1].split(":")[-1]

    @property
    def is_initial_state(self) -> bool:
        return self.operation == "Initialized"


def parse_notifications(root: ET.Element) -> list[OnvifEvent]:
    """Pull every NotificationMessage out of a PullMessages response."""
    events = []
    for msg in root.iter(_q("wsnt", "NotificationMessage")):
        topic_el = msg.find(_q("wsnt", "Topic"))
        topic = (topic_el.text or "").strip() if topic_el is not None else ""

        inner = msg.find(f"{_q('wsnt', 'Message')}/{_q('tt', 'Message')}")
        if inner is None:
            continue

        when = None
        utc = inner.get("UtcTime")
        if utc:
            try:
                when = datetime.fromisoformat(utc.replace("Z", "+00:00"))
            except ValueError:
                pass

        events.append(
            OnvifEvent(
                topic=topic,
                operation=inner.get("PropertyOperation"),
                time=when,
                source=_simple_items(inner, "Source"),
                data=_simple_items(inner, "Data"),
            )
        )
    return events


def _simple_items(message: ET.Element, section: str) -> dict:
    block = message.find(_q("tt", section))
    if block is None:
        return {}
    return {si.get("Name"): si.get("Value") for si in block.iter(_q("tt", "SimpleItem"))}


def _json_failed(body: bytes) -> bool:
    if not body.lstrip().startswith(b"{"):
        return False
    try:
        return json.loads(body).get("Response") == "Fail"
    except (ValueError, AttributeError):
        return False


@dataclass
class MotionRegion:
    """One of the camera's motion-detection regions (a SUNAPI ``ROI``).

    ``points`` are in the camera's pixel space, ``0..width-1`` by ``0..height-1``.
    ``mode`` is ``Inside`` (motion here counts) or ``Outside`` (motion here is
    ignored). ``duration`` is how many seconds (0-5) motion must last before it
    raises an event.
    """

    index: int
    points: list
    mode: str = "Inside"
    sensitivity: int = 80
    threshold: int = 5
    duration: int = 0


def _range(space: ET.Element, axis: str) -> tuple[float, float] | None:
    rng = _find(space, f"{axis}Range")
    if rng is None:
        return None
    try:
        return float(_text(rng, "Min")), float(_text(rng, "Max"))
    except (TypeError, ValueError):
        return None


class HanwhaClient:
    def __init__(self, username: str, password: str, address: str, port: int = None):
        self.username = username
        self.password = password
        self.address = address
        self.port = HTTPS_PORT if port in (None, 80) else int(port)

        self._session: aiohttp.ClientSession = None
        self.paths: dict[str, str] = dict(DEFAULT_PATHS)

        self.profile_token: str = None
        self.ptz_config_token: str = None

        # Populated from the PTZ configuration options on connect. These defaults are
        # the ONVIF generic spaces, which is what the QNP-6250R reports.
        self.pan_velocity_range = (-1.0, 1.0)
        self.tilt_velocity_range = (-1.0, 1.0)
        self.zoom_velocity_range = (-1.0, 1.0)
        self.pan_position_range = (-1.0, 1.0)
        self.tilt_position_range = (-1.0, 1.0)
        self.zoom_position_range = (0.0, 1.0)

        self._presets_cache: dict[str, str] = None  # {name: token}

    @property
    def base_url(self) -> str:
        return f"https://{self.address}:{self.port}"

    def _url(self, path_or_url: str) -> str:
        """Point a path, or a URL the camera handed back, at the configured address.

        The camera advertises its own LAN address in every XAddr, subscription and
        snapshot URI. Only the path is kept, so a camera reached through a NAT or a
        port forward still works.
        """
        parts = urlsplit(path_or_url)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        return f"{self.base_url}{path}"

    # --- Transport ---

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # The camera's certificate is issued by Hanwha's private root CA and names
            # the camera by MAC, not by the IP we reach it on, so it can't be verified.
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=ctx),
                middlewares=(DigestAuthMiddleware(self.username, self.password),),
            )
        return self._session

    async def close(self):
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def soap(
        self, service: str, body: str, timeout: float = TIMEOUT_SECONDS, url: str = None
    ) -> ET.Element:
        """POST one SOAP body to a service and return the parsed envelope.

        ``service`` is the service namespace, used to look up its path; ``url``
        overrides that, for the per-subscription pull-point address.
        """
        target = self._url(url) if url else self._url(self.paths[service])
        session = self._ensure_session()
        async with session.post(
            target,
            data=ENVELOPE.format(body=body).encode(),
            headers={"Content-Type": "application/soap+xml; charset=utf-8"},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            text = await resp.read()

        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            raise HanwhaError(
                f"{target} answered HTTP {resp.status} with no SOAP body"
            ) from None

        fault = _soap_fault(root)
        if fault or resp.status >= 400:
            raise HanwhaError(fault or f"{target} answered HTTP {resp.status}")
        return root

    async def sunapi(self, cgi: str, submenu: str, action: str, **params) -> bytes:
        """Call a SUNAPI CGI.

        SUNAPI fails with HTTP 200 and says so in the body: ``NG`` from the older
        key=value CGIs, ``"Response": "Fail"`` from the JSON ones (e.g. a region with
        too few points comes back as error 604, "Invalid Input Value(s)").
        """
        query = {"msubmenu": submenu, "action": action, **params}
        session = self._ensure_session()
        async with session.get(
            f"{self.base_url}/stw-cgi/{cgi}",
            params=query,
            timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS),
        ) as resp:
            body = await resp.read()
        if resp.status >= 400 or body.startswith(b"NG") or _json_failed(body):
            raise HanwhaError(
                f"SUNAPI {cgi} {submenu}/{action} failed (HTTP {resp.status}): "
                f"{body[:200].decode(errors='replace').strip()}"
            )
        return body

    # --- Connection ---

    async def connect(self):
        await self._load_services()
        await self._load_profile()
        await self._load_ptz_ranges()
        log.info(
            f"Connected to Hanwha camera at {self.address}:{self.port}, "
            f"profile: {self.profile_token}"
        )

    async def _load_services(self):
        root = await self.soap(
            DEVICE_NS,
            "<tds:GetServices><tds:IncludeCapability>false</tds:IncludeCapability>"
            "</tds:GetServices>",
        )
        for svc in _findall(root, "Service"):
            namespace = _text(svc, "Namespace")
            xaddr = _text(svc, "XAddr")
            if namespace and xaddr:
                self.paths[namespace] = urlsplit(xaddr).path

    async def _load_profile(self):
        """Pick the media profile used for PTZ and snapshots.

        The H.264 profile with a PTZ configuration attached, if there is one. Every
        fixed profile on the QNP-6250R carries the PTZ configuration, so this mostly
        settles which stream codec we name.
        """
        root = await self.soap(
            MEDIA2_NS, "<tr2:GetProfiles><tr2:Type>All</tr2:Type></tr2:GetProfiles>"
        )
        profiles = root.findall(f".//{_q('tr2', 'Profiles')}")
        if not profiles:
            raise HanwhaError("Camera reported no media profiles")

        def ptz_token(p):
            ptz = _find(p, "PTZ")
            return ptz.get("token") if ptz is not None else None

        def encoding(p):
            return (_text(p, "Encoding") or "").upper()

        chosen = (
            next((p for p in profiles if ptz_token(p) and encoding(p) == "H264"), None)
            or next((p for p in profiles if ptz_token(p)), None)
            or profiles[0]
        )
        self.profile_token = chosen.get("token")
        self.ptz_config_token = ptz_token(chosen)

    async def _load_ptz_ranges(self):
        if not self.ptz_config_token:
            return
        try:
            root = await self.soap(
                PTZ_NS,
                "<tptz:GetConfigurationOptions><tptz:ConfigurationToken>"
                f"{escape(self.ptz_config_token)}"
                "</tptz:ConfigurationToken></tptz:GetConfigurationOptions>",
            )
        except Exception as e:
            log.warning(f"Couldn't read PTZ ranges, using ONVIF generic spaces: {e}")
            return

        def space(name):
            return _find(root, name)

        if (s := space("ContinuousPanTiltVelocitySpace")) is not None:
            self.pan_velocity_range = _range(s, "X") or self.pan_velocity_range
            self.tilt_velocity_range = _range(s, "Y") or self.tilt_velocity_range
        if (s := space("ContinuousZoomVelocitySpace")) is not None:
            self.zoom_velocity_range = _range(s, "X") or self.zoom_velocity_range
        if (s := space("AbsolutePanTiltPositionSpace")) is not None:
            self.pan_position_range = _range(s, "X") or self.pan_position_range
            self.tilt_position_range = _range(s, "Y") or self.tilt_position_range
        if (s := space("AbsoluteZoomPositionSpace")) is not None:
            self.zoom_position_range = _range(s, "X") or self.zoom_position_range

    # --- Device ---

    async def get_device_info(self) -> dict:
        root = await self.soap(DEVICE_NS, "<tds:GetDeviceInformation/>")
        resp = _find(root, "GetDeviceInformationResponse")
        return {_local(c.tag): (c.text or "").strip() for c in resp} if resp is not None else {}

    async def get_status(self) -> bool:
        """Whether the camera is up and accepting our credentials."""
        try:
            return bool(await self.get_device_info())
        except Exception:
            return False

    async def reboot(self) -> str:
        root = await self.soap(DEVICE_NS, "<tds:SystemReboot/>")
        return _text(root, "Message", "")

    async def get_time(self) -> datetime:
        """The camera's clock, in UTC."""
        root = await self.soap(DEVICE_NS, "<tds:GetSystemDateAndTime/>")
        utc = _find(root, "UTCDateTime")
        if utc is None:
            raise HanwhaError("Camera didn't report a UTC time")
        year, month, day, hour, minute, second = (
            int(_text(utc, name))
            for name in ("Year", "Month", "Day", "Hour", "Minute", "Second")
        )
        return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)

    async def set_time(self, when: datetime):
        """Set the camera's clock to ``when`` (any aware datetime), manually.

        Manual because the camera usually can't reach an NTP server: it sits on the
        Doovit's LAN, which is often walled off from the internet on purpose. The app is
        the clock source instead (see the engine's ``sync_camera_clock``). The time zone
        is left as it is: it only affects the camera's own OSD and schedules, and we
        read and write UTC.
        """
        u = when.astimezone(timezone.utc)
        await self.soap(
            DEVICE_NS,
            "<tds:SetSystemDateAndTime>"
            "<tds:DateTimeType>Manual</tds:DateTimeType>"
            "<tds:DaylightSavings>false</tds:DaylightSavings>"
            "<tds:UTCDateTime>"
            f"<tt:Time><tt:Hour>{u.hour}</tt:Hour><tt:Minute>{u.minute}</tt:Minute>"
            f"<tt:Second>{u.second}</tt:Second></tt:Time>"
            f"<tt:Date><tt:Year>{u.year}</tt:Year><tt:Month>{u.month}</tt:Month>"
            f"<tt:Day>{u.day}</tt:Day></tt:Date>"
            "</tds:UTCDateTime></tds:SetSystemDateAndTime>",
        )

    # --- Media ---

    async def get_stream_uri(self) -> str:
        root = await self.soap(
            MEDIA2_NS,
            "<tr2:GetStreamUri><tr2:Protocol>RTSP</tr2:Protocol>"
            f"<tr2:ProfileToken>{escape(self.profile_token)}</tr2:ProfileToken>"
            "</tr2:GetStreamUri>",
        )
        return _text(root, "Uri")

    async def get_snapshot(self) -> bytes:
        """A full-resolution JPEG of the current view.

        The snapshot URI the camera hands out is its SUNAPI snapshot CGI. It returns
        the full sensor resolution whichever profile is named, so there's no cheap
        small version for thumbnails.
        """
        root = await self.soap(
            MEDIA2_NS,
            "<tr2:GetSnapshotUri>"
            f"<tr2:ProfileToken>{escape(self.profile_token)}</tr2:ProfileToken>"
            "</tr2:GetSnapshotUri>",
        )
        uri = _text(root, "Uri")
        if not uri:
            raise HanwhaError("Camera didn't return a snapshot URI")

        session = self._ensure_session()
        async with session.get(
            self._url(uri), timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)
        ) as resp:
            data = await resp.read()
            content_type = resp.headers.get("Content-Type", "")
        if resp.status >= 400 or not content_type.startswith("image/"):
            raise HanwhaError(
                f"Snapshot failed (HTTP {resp.status}, {content_type}): "
                f"{data[:200].decode(errors='replace').strip()}"
            )
        return data

    # --- PTZ ---

    def _ptz(self, op: str, inner: str = "") -> str:
        return (
            f"<tptz:{op}><tptz:ProfileToken>{escape(self.profile_token)}"
            f"</tptz:ProfileToken>{inner}</tptz:{op}>"
        )

    async def get_ptz_position(self) -> tuple[float, float, float]:
        root = await self.soap(PTZ_NS, self._ptz("GetStatus"))
        position = _find(root, "Position")
        if position is None:
            raise HanwhaError("Camera didn't report a PTZ position")
        pan_tilt = _find(position, "PanTilt")
        zoom = _find(position, "Zoom")
        return (
            float(pan_tilt.get("x", 0)) if pan_tilt is not None else 0.0,
            float(pan_tilt.get("y", 0)) if pan_tilt is not None else 0.0,
            float(zoom.get("x", 0)) if zoom is not None else 0.0,
        )

    async def absolute_move(self, pan: float, tilt: float, zoom: float, speed: float = 1.0):
        await self.soap(
            PTZ_NS,
            self._ptz(
                "AbsoluteMove",
                f'<tptz:Position><tt:PanTilt x="{pan}" y="{tilt}"/><tt:Zoom x="{zoom}"/>'
                f'</tptz:Position><tptz:Speed><tt:PanTilt x="{speed}" y="{speed}"/>'
                f'<tt:Zoom x="{speed}"/></tptz:Speed>',
            ),
        )

    async def relative_move(self, pan: float, tilt: float, zoom: float):
        await self.soap(
            PTZ_NS,
            self._ptz(
                "RelativeMove",
                f'<tptz:Translation><tt:PanTilt x="{pan}" y="{tilt}"/><tt:Zoom x="{zoom}"/>'
                "</tptz:Translation>",
            ),
        )

    async def continuous_move(self, pan: float, tilt: float, zoom: float, timeout: str = "PT1S"):
        # The timeout makes the camera stop on its own if no further move arrives, so a
        # lost stop can't leave it spinning.
        await self.soap(
            PTZ_NS,
            self._ptz(
                "ContinuousMove",
                f'<tptz:Velocity><tt:PanTilt x="{pan}" y="{tilt}"/><tt:Zoom x="{zoom}"/>'
                f"</tptz:Velocity><tptz:Timeout>{timeout}</tptz:Timeout>",
            ),
        )

    async def stop(self, pan_tilt: bool = True, zoom: bool = True):
        await self.soap(
            PTZ_NS,
            self._ptz(
                "Stop",
                f"<tptz:PanTilt>{str(pan_tilt).lower()}</tptz:PanTilt>"
                f"<tptz:Zoom>{str(zoom).lower()}</tptz:Zoom>",
            ),
        )

    async def goto_home(self):
        await self.soap(PTZ_NS, self._ptz("GotoHomePosition"))

    async def get_presets(self, fetch: bool = True) -> dict[str, str]:
        if not fetch and self._presets_cache is not None:
            return self._presets_cache

        root = await self.soap(PTZ_NS, self._ptz("GetPresets"))
        presets = {}
        for preset in root.iter(_q("tptz", "Preset")):
            name = _text(preset, "Name")
            if name:
                presets[name] = preset.get("token")
        self._presets_cache = presets
        return presets

    async def _preset_token(self, name: str) -> str:
        presets = await self.get_presets(fetch=False)
        if name not in presets:
            presets = await self.get_presets(fetch=True)
        token = presets.get(name)
        if token is None:
            raise ValueError(f"Preset '{name}' not found")
        return token

    async def goto_preset(self, name: str):
        token = await self._preset_token(name)
        await self.soap(
            PTZ_NS,
            self._ptz("GotoPreset", f"<tptz:PresetToken>{escape(token)}</tptz:PresetToken>"),
        )

    async def create_preset(self, name: str):
        if not PRESET_NAME.fullmatch(name or ""):
            raise ValueError(
                f"Preset name '{name}' isn't valid on Hanwha cameras: use 1-12 letters "
                "or digits, with no spaces or punctuation."
            )
        await self.soap(
            PTZ_NS,
            self._ptz("SetPreset", f"<tptz:PresetName>{escape(name)}</tptz:PresetName>"),
        )
        self._presets_cache = None

    async def delete_preset(self, name: str):
        token = await self._preset_token(name)
        await self.soap(
            PTZ_NS,
            self._ptz("RemovePreset", f"<tptz:PresetToken>{escape(token)}</tptz:PresetToken>"),
        )
        self._presets_cache = None

    # --- Analytics (SUNAPI) ---

    async def get_detection_type(self) -> str:
        """What the camera's video analytics is set to detect.

        ``Off``, ``MotionDetection``, ``IntelligentVideo`` (line/area rules) or
        ``MDAndIV``. No events are raised for any of them while it is ``Off``.
        """
        body = await self.sunapi("eventsources.cgi", "videoanalysis2", "view")
        config = json.loads(body)
        return config["VideoAnalysis"][0]["DetectionType"]

    async def set_detection_type(self, detection_type: str):
        await self.sunapi(
            "eventsources.cgi",
            "videoanalysis2",
            "set",
            Channel="0",
            DetectionType=detection_type,
        )

    async def get_motion_regions(self) -> tuple[list[MotionRegion], tuple[int, int]]:
        """The motion-detection regions, and the ``(width, height)`` they're drawn in.

        These are the camera's main analytics settings. A PTZ can also hold separate
        analytics per preset (SUNAPI ``presetvideoanalysis2``), which these don't cover.
        """
        body = await self.sunapi("eventsources.cgi", "videoanalysis2", "view")
        config = json.loads(body)["VideoAnalysis"][0]

        # The frame size the coordinates are in. The motion-detection object size
        # limit is the whole frame, so it doubles as the frame size; 1080p otherwise.
        width, height = 1920, 1080
        for size in config.get("ObjectSizeByDetectionTypes", []):
            if size.get("DetectionType") == "MotionDetection":
                try:
                    w, h = size["MaximumObjectSizeInPixels"].split(",")
                    width, height = int(w), int(h)
                except (KeyError, ValueError):
                    pass

        regions = [
            MotionRegion(
                index=int(roi["ROI"]),
                points=[(int(c["x"]), int(c["y"])) for c in roi.get("Coordinates", [])],
                mode=roi.get("Mode", "Inside"),
                sensitivity=int(roi.get("SensitivityLevel", 80)),
                threshold=int(roi.get("ThresholdLevel", 5)),
                duration=int(roi.get("Duration", 0)),
            )
            for roi in config.get("ROIs", [])
        ]
        return regions, (width, height)

    async def set_motion_region(self, region: MotionRegion):
        """Create or replace one region. The camera takes 4 to 8 points."""
        prefix = f"ROI.{region.index}"
        await self.sunapi(
            "eventsources.cgi",
            "videoanalysis2",
            "set",
            Channel="0",
            **{
                f"{prefix}.Coordinate": ",".join(f"{x},{y}" for x, y in region.points),
                f"{prefix}.Mode": region.mode,
                f"{prefix}.SensitivityLevel": str(region.sensitivity),
                f"{prefix}.ThresholdLevel": str(region.threshold),
                f"{prefix}.Duration": str(region.duration),
            },
        )

    async def remove_motion_region(self, index: int):
        await self.sunapi(
            "eventsources.cgi",
            "videoanalysis2",
            "remove",
            Channel="0",
            ROIIndex=str(index),
        )

    # --- Events ---

    async def subscribe_events(self, callback):
        """Feed every event the camera raises to ``callback``, until cancelled.

        Uses an ONVIF pull point, which works through the Doovit's firewall because
        we make every request; the camera never has to call us. A failed subscription
        is replaced with a new one, so a camera reboot or a dropped session only costs
        a few seconds of events.

        Each new subscription starts with the current state of every property
        (``PropertyOperation="Initialized"``). Those are passed on as well; the
        callback decides what to do with them.
        """
        while True:
            address = None
            try:
                address = await self._create_pull_point()
                log.info(f"Subscribed to camera events at {address}")
                loop = asyncio.get_running_loop()
                renew_at = loop.time() + RENEW_EVERY_SECS
                while True:
                    for event in await self._pull(address):
                        try:
                            await callback(event)
                        except Exception as e:
                            log.warning(f"Event handler failed on {event.topic}: {e}", exc_info=e)
                    if loop.time() >= renew_at:
                        await self._renew(address)
                        renew_at = loop.time() + RENEW_EVERY_SECS
            except asyncio.CancelledError:
                if address:
                    await self._unsubscribe(address)
                raise
            except Exception as e:
                log.warning(f"Camera event subscription failed, resubscribing: {e}")
                if address:
                    await self._unsubscribe(address)
                await asyncio.sleep(RESUBSCRIBE_DELAY_SECS)

    async def _create_pull_point(self) -> str:
        root = await self.soap(
            EVENTS_NS,
            "<tev:CreatePullPointSubscription><tev:InitialTerminationTime>"
            f"PT{SUBSCRIPTION_SECS}S</tev:InitialTerminationTime>"
            "</tev:CreatePullPointSubscription>",
        )
        address = _text(root, "Address")
        if not address:
            raise HanwhaError("Camera didn't return a pull-point address")
        return address

    async def _pull(self, address: str) -> list[OnvifEvent]:
        root = await self.soap(
            EVENTS_NS,
            f"<tev:PullMessages><tev:Timeout>PT{PULL_TIMEOUT_SECS}S</tev:Timeout>"
            "<tev:MessageLimit>50</tev:MessageLimit></tev:PullMessages>",
            timeout=PULL_TIMEOUT_SECS + TIMEOUT_SECONDS,
            url=address,
        )
        return parse_notifications(root)

    async def _renew(self, address: str):
        await self.soap(
            EVENTS_NS,
            f"<wsnt:Renew><wsnt:TerminationTime>PT{SUBSCRIPTION_SECS}S"
            "</wsnt:TerminationTime></wsnt:Renew>",
            url=address,
        )

    async def _unsubscribe(self, address: str):
        # Best effort: the camera expires it on its own if this doesn't land.
        try:
            await self.soap(EVENTS_NS, "<wsnt:Unsubscribe/>", url=address, timeout=5)
        except Exception as e:
            log.info(f"Couldn't unsubscribe from {address}: {e}")
