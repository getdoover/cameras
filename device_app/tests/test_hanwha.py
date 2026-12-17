"""Hanwha PTZ: event parsing, the event -> alarm mapping, presets and clock sync.

The fixture is a real PullMessages response from a QNP-6250R (firmware 2.21.11): the
state dump a new pull-point subscription opens with.
"""

import asyncio
import types
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from camera_app.clients.hanwha import HanwhaClient, OnvifEvent, parse_notifications
from camera_app.engines import hanwha_ptz
from camera_app.engines.hanwha_ptz import HanwhaPTZCamera
from camera_app.events import MotionDetectEventType

FIXTURE = Path(__file__).parent / "fixtures" / "hanwha_pull_initial.xml"


def _value(v):
    return types.SimpleNamespace(value=v)


def _config(configure=True, alarm=True):
    return types.SimpleNamespace(
        connection=types.SimpleNamespace(
            configure_camera=_value(configure),
            username=_value("admin"),
            password=_value("pw"),
            address=_value("10.0.0.5"),
            control_port=_value(80),
        ),
        alarm=types.SimpleNamespace(intruder_alarm_enabled=_value(alarm)),
    )


def _engine(**kwargs):
    received = []

    async def on_motion(event):
        received.append(event)

    async def noop(*_):
        pass

    engine = HanwhaPTZCamera(_config(**kwargs), on_motion, noop, noop)
    return engine, received


def _event(name, data, operation="Changed", source=None):
    prefix = "tns1:VideoSource/" if name == "MotionAlarm" else "tns1:VideoAnalytics/tnssamsung:"
    return OnvifEvent(
        topic=f"{prefix}{name}",
        operation=operation,
        time=datetime(2026, 12, 17, tzinfo=timezone.utc),
        source=source or {"Source": "VideoSourceToken-0"},
        data=data,
    )


# --- Parsing ---


def test_parses_the_initial_state_dump():
    events = parse_notifications(ET.fromstring(FIXTURE.read_bytes()))
    assert len(events) == 17

    motion = next(e for e in events if e.name == "MotionAlarm")
    assert motion.topic == "tns1:VideoSource/MotionAlarm"
    assert motion.is_initial_state
    assert motion.source == {"Source": "VideoSourceToken-0"}
    assert motion.data == {"State": "false"}
    assert motion.time.tzinfo is not None

    windows = [e for e in events if e.name == "MotionDetection"]
    assert [e.source["Window"] for e in windows] == [str(i) for i in range(8)]


def test_initial_state_dump_raises_nothing():
    engine, received = _engine()

    async def run():
        for event in parse_notifications(ET.fromstring(FIXTURE.read_bytes())):
            await engine.on_camera_event(event)

    asyncio.run(run())
    assert received == []
    assert engine._active == set()


# --- Event mapping ---


def test_motion_rising_edge_is_one_unclassified_detection():
    engine, received = _engine()

    async def run():
        await engine.on_camera_event(_event("MotionAlarm", {"State": "true"}))
        # The camera doesn't repeat a true state, but if it did it isn't a new target.
        await engine.on_camera_event(_event("MotionAlarm", {"State": "true"}))
        await engine.on_camera_event(_event("MotionAlarm", {"State": "false"}))
        await engine.on_camera_event(_event("MotionAlarm", {"State": "true"}))
        engine._continuation_task.cancel()

    asyncio.run(run())
    assert len(received) == 2
    assert all(e.type is MotionDetectEventType.motion for e in received)
    assert not any(e.continuation for e in received)
    assert received[0].rule == "MotionAlarm"
    assert received[0].data["topic"] == "tns1:VideoSource/MotionAlarm"


def test_motion_already_active_at_subscribe_is_not_new():
    engine, received = _engine()

    async def run():
        await engine.on_camera_event(
            _event("MotionAlarm", {"State": "true"}, operation="Initialized")
        )
        await engine.on_camera_event(_event("MotionAlarm", {"State": "true"}))

    asyncio.run(run())
    assert received == []
    assert engine._active == {("MotionAlarm", "VideoSourceToken-0")}


def test_line_crossing_is_keyed_by_action():
    engine, received = _engine()

    async def run():
        await engine.on_camera_event(
            _event("VideoAnalytics", {"State": "1", "Action": "Passing"},
                   source={"VideoSourceToken": "VideoSourceToken-0"})
        )
        await engine.on_camera_event(
            _event("VideoAnalytics", {"State": "1", "Action": "Entering"},
                   source={"VideoSourceToken": "VideoSourceToken-0"})
        )
        engine._continuation_task.cancel()

    asyncio.run(run())
    assert [e.data["Action"] for e in received] == ["Passing", "Entering"]
    assert all(e.rule == "VideoAnalytics" for e in received)


def test_per_window_motion_is_ignored_in_favour_of_motion_alarm():
    engine, received = _engine()
    event = _event(
        "MotionDetection", {"Motion": "1"}, source={"Channel": "0", "Window": "0"}
    )
    asyncio.run(engine.on_camera_event(event))
    assert received == []


def test_continuations_run_while_motion_lasts(monkeypatch):
    monkeypatch.setattr(hanwha_ptz, "CONTINUATION_EVERY_SECS", 0.01)
    engine, received = _engine()

    async def run():
        await engine.on_camera_event(_event("MotionAlarm", {"State": "true"}))
        await asyncio.sleep(0.05)
        await engine.on_camera_event(_event("MotionAlarm", {"State": "false"}))
        await asyncio.sleep(0.03)
        assert engine._continuation_task.done()

    asyncio.run(run())
    assert not received[0].continuation
    continuations = [e for e in received[1:] if e.continuation]
    assert continuations and len(continuations) == len(received) - 1


# --- Detection setup ---


class _AnalyticsClient:
    def __init__(self, current):
        self.current = current
        self.set_to = None

    async def get_detection_type(self):
        return self.current

    async def set_detection_type(self, value):
        self.set_to = value


@pytest.mark.parametrize(
    "current, configure, alarm, expected",
    [
        ("Off", True, True, "MotionDetection"),
        # Somebody's own analytics setup is left alone.
        ("IntelligentVideo", True, True, None),
        ("Off", False, True, None),
        ("Off", True, False, None),
    ],
)
def test_detection_only_switched_on_when_off_and_needed(current, configure, alarm, expected):
    engine, _ = _engine(configure=configure, alarm=alarm)
    engine.client = _AnalyticsClient(current)
    asyncio.run(engine.ensure_detection_enabled())
    assert engine.client.set_to == expected


# --- Clock ---


class _ClockClient:
    profile_token = "DefaultProfile-02-0"

    def __init__(self, camera_time):
        self.camera_time = camera_time
        self.reads = 0
        self.set_to = None

    async def get_time(self):
        self.reads += 1
        return self.camera_time

    async def set_time(self, when):
        self.set_to = when


def test_clock_reset_to_2000_is_corrected():
    engine, _ = _engine()
    engine.client = _ClockClient(datetime(2000, 1, 1, 1, 18, tzinfo=timezone.utc))
    assert asyncio.run(engine.sync_camera_clock(force=True)) is True
    assert abs(engine.client.set_to - datetime.now(timezone.utc)) < timedelta(seconds=5)


def test_clock_within_tolerance_is_left_alone_and_rate_limited():
    engine, _ = _engine()
    engine.client = _ClockClient(datetime.now(timezone.utc) + timedelta(seconds=2))

    async def run():
        assert await engine.sync_camera_clock(force=True) is False
        assert await engine.sync_camera_clock() is False

    asyncio.run(run())
    assert engine.client.set_to is None
    assert engine.client.reads == 1


def test_clock_not_written_when_configure_camera_is_off():
    engine, _ = _engine(configure=False)
    engine.client = _ClockClient(datetime(2000, 1, 1, tzinfo=timezone.utc))
    assert asyncio.run(engine.sync_camera_clock(force=True)) is False
    assert engine.client.set_to is None


# --- Client ---


def test_port_80_means_https_default():
    assert HanwhaClient("u", "p", "10.0.0.5", 80).base_url == "https://10.0.0.5:443"
    assert HanwhaClient("u", "p", "10.0.0.5", 8443).base_url == "https://10.0.0.5:8443"


def test_camera_urls_are_pointed_at_the_configured_address():
    # The camera advertises its LAN address; behind a NAT that isn't reachable.
    client = HanwhaClient("u", "p", "203.0.113.9", 8443)
    assert (
        client._url("https://192.168.50.28/onvif/event_service?session=2")
        == "https://203.0.113.9:8443/onvif/event_service?session=2"
    )


@pytest.mark.parametrize("name", ["Gate 1", "Gate-1", "gate_1", "", "ThirteenChars"])
def test_invalid_preset_names_are_refused_before_the_camera(name):
    client = HanwhaClient("u", "p", "10.0.0.5")
    client.profile_token = "DefaultProfile-02-0"
    with pytest.raises(ValueError, match="1-12 letters or digits"):
        asyncio.run(client.create_preset(name))
