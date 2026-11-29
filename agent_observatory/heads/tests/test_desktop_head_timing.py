"""Timing-instrument regressions (supervisor review round #5).

These pin the two measurement bugs SU found with independent code:

* item 3 - the local head stamped SENT *after* generation finished, so every
  local model wait read ~0.0001 s while the request had really taken a minute.
* item 2 - the metric called "first audio" was the first push-buffer accepted
  by appsrc, which runs ahead of real signal (and of the device) by however
  much leading silence the clip has.

Both are pure-Python properties of heads/timing.py, so they run without
GStreamer, a display, or an audio device.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from heads import timing                                    # noqa: E402
from heads.timing import RoundTrip                          # noqa: E402


def _rt():
    return RoundTrip("cli", "rt-1")


def test_repeated_event_does_not_move_the_endpoint():
    """A re-add of an event enriches fields; it must NEVER rebase the clock."""
    rt = _rt()
    rt.add(timing.SENT, stage="request_issued")
    first = rt.at(timing.SENT, "mono")
    time.sleep(0.05)
    rt.add(timing.SENT, stage="response_complete", chars=120)
    later = rt.at(timing.SENT, "mono")
    assert first == later, "endpoint moved by a second SENT (the round-#5 bug)"
    ev = rt.events[timing.SENT]
    assert ev["n"] == 2
    assert ev["stage"] == "response_complete"      # fields did update
    assert ev.get("last_mono") and ev["last_mono"] > ev["first_mono"]


def test_local_lane_model_wait_is_nonzero_when_generation_is_slow():
    """The local head's wait is REQUEST_SENT -> RESPONSE_COMPLETE; a slow
    streamed reply has to show up as a real interval, not as noise."""
    rt = _rt()
    rt.add(timing.REQUEST_SENT, backend="auto")
    time.sleep(0.12)
    rt.add(timing.REQUEST_ACK, via="response_head")
    time.sleep(0.08)
    rt.add(timing.RESPONSE_COMPLETE, chars=42)
    rt.add(timing.FINAL_READY, text="ok")
    m = rt.metrics()
    slow = m["request_to_response_complete_s"]
    wait = m["request_to_final_ready_s"]
    assert slow is not None and slow > 0.15, m
    assert wait is not None and wait >= slow, m
    # the first-delta stamp sits between issue and completion
    assert m["request_to_first_delta_s"] is not None
    assert m["request_to_first_delta_s"] <= slow + 1e-6


def test_enqueue_and_audible_endpoints_are_distinct_metrics():
    """'pushed' is enqueue, 'nonzero_pcm' is the first non-silent chunk, and
    'audible_device' is a separate, externally measured endpoint."""
    rt = _rt()
    rt.add(timing.FINAL_READY, text="x")
    time.sleep(0.02)
    rt.add(timing.FIRST_AUDIO_PUSHED, pushed_bytes=4096)     # leading silence
    time.sleep(0.02)
    rt.add(timing.FIRST_NONZERO_PCM_PUSHED, pushed_bytes=60000)
    m = rt.metrics()
    assert m["final_ready_to_first_audio_pushed_s"] is not None
    assert m["final_ready_to_nonzero_pcm_s"] is not None
    assert (m["final_ready_to_nonzero_pcm_s"]
            > m["final_ready_to_first_audio_pushed_s"])
    assert m["first_pushed_to_nonzero_pcm_s"] is not None
    # metrics() drops anything whose endpoints were not both observed, so an
    # audible figure cannot appear unless a device capture supplied the stamp
    assert "final_ready_to_first_audible_device_s" not in m
    # the legacy key is only ever an alias of the ENQUEUE interval, never of an
    # audible measurement (SU item 2)
    al = rt.metrics_with_aliases()
    assert (al["final_ready_to_first_audio_s"]
            == al["final_ready_to_first_audio_pushed_s"])
    # and the alias never *creates* an audible number: without a device stamp
    # the key is absent from both views
    assert "final_ready_to_first_audible_device_s" not in al
    dev = RoundTrip("cli", "rt-dev")
    dev.add(timing.FINAL_READY)
    dev.add(timing.FIRST_AUDIBLE_DEVICE)
    assert dev.metrics()["final_ready_to_first_audible_device_s"] >= 0.0


def test_speech_end_is_separated_from_control_events():
    """VAD deadline and PTT release are control events; the voiced tail is its
    own event so the silence wait can be isolated."""
    rt = _rt()
    rt.add(timing.SPEECH_ACTUAL_END, wall=time.time())
    time.sleep(0.02)
    rt.add(timing.VAD_DEADLINE, silence_ms=1500, silence_wait_s=1.5)
    rt.add(timing.PTT_RELEASE, hold_s=2.0)
    names = set(rt.events)
    assert {timing.SPEECH_ACTUAL_END, timing.VAD_DEADLINE,
            timing.PTT_RELEASE} <= names
    assert rt.events[timing.VAD_DEADLINE]["silence_wait_s"] == 1.5


def test_event_order_lists_every_new_endpoint():
    for name in (timing.REQUEST_SENT, timing.REQUEST_ACK,
                 timing.RESPONSE_COMPLETE, timing.FIRST_NONZERO_PCM_PUSHED,
                 timing.FIRST_AUDIBLE_DEVICE, timing.SPEECH_ACTUAL_END,
                 timing.PTT_RELEASE, timing.VAD_DEADLINE):
        assert name in timing.EVENT_ORDER, name
