from loop_engine import scheduler
from loop_engine.models import PaneRecord, Rule


def _rule(schedule=()):
    return Rule(name="r", category="x", action="delayed_limit_retry", retry_schedule=tuple(schedule))


def test_max_retries_with_and_without_schedule():
    assert scheduler.max_retries(_rule(["3h", "6h", "12h"])) == 3
    assert scheduler.max_retries(Rule(name="c", category="x", action="continue")) == 1


def test_schedule_wait_seconds_indexes():
    r = _rule(["30s", "2m", "5m"])
    assert scheduler.schedule_wait_seconds(r, 0) == 30
    assert scheduler.schedule_wait_seconds(r, 1) == 120
    assert scheduler.schedule_wait_seconds(r, 3) is None   # past the end


def test_is_due():
    rec = PaneRecord(pane_id="a", next_retry_at=None)
    assert scheduler.is_due(rec, 100.0)            # no pending wait
    rec.next_retry_at = 200.0
    assert not scheduler.is_due(rec, 150.0)
    assert scheduler.is_due(rec, 200.0)


def test_exhaustion():
    r = _rule(["30s", "2m"])
    rec = PaneRecord(pane_id="a", retry_count=2)
    assert scheduler.is_exhausted(r, rec)
    rec.retry_count = 1
    assert not scheduler.is_exhausted(r, rec)


def test_loop_protection_window():
    rec = PaneRecord(pane_id="a", recent_fires=(0.0, 1.0, 2.0))
    assert scheduler.loop_protection_tripped(rec, now=3.0)        # 3 within window
    assert not scheduler.loop_protection_tripped(rec, now=10_000) # all aged out (>1h)


def test_loop_protection_spans_an_hour_not_five_minutes():
    # the live incident: 4/9/3-min-apart sends — the OLD 5-min window pruned between them and never
    # tripped. The 1-hour window catches 3 sends spread across 16 min.
    rec = PaneRecord(pane_id="a", recent_fires=(0.0, 240.0, 960.0))   # 0, +4min, +16min
    assert scheduler.loop_protection_tripped(rec, now=1140.0)         # 3 in the last hour -> trip
    assert not scheduler.loop_protection_tripped(rec, now=5000.0)     # >1h later -> aged out


def test_send_cap_is_absolute_and_unreset():
    rec = PaneRecord(pane_id="a", total_sends=scheduler.MAX_TOTAL_SENDS_PER_PANE)
    assert scheduler.send_cap_reached(rec)
    rec.total_sends = 0
    assert not scheduler.send_cap_reached(rec)


def test_register_fire_increments_total_sends():
    r = _rule(["30s"])
    rec = PaneRecord(pane_id="a")
    scheduler.register_fire(rec, r, now=100.0)
    scheduler.register_fire(rec, r, now=200.0)
    assert rec.total_sends == 2 and rec.retry_count == 2


def test_register_fire_advances():
    r = _rule(["30s", "2m"])
    rec = PaneRecord(pane_id="a")
    scheduler.register_fire(rec, r, now=100.0)
    assert rec.retry_count == 1
    assert rec.last_action == "send_continue"
    assert rec.next_retry_at == 100.0 + 120   # schedule[1]
    assert rec.recent_fires == (100.0,)
