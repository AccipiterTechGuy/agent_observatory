from loop_engine import native_retry as nr


def test_detects_common_banners():
    assert nr.detect("retrying in 5s")
    assert nr.detect("attempt 2/5")
    assert nr.detect("Retrying after rate limit · attempt 3")
    assert nr.detect("re-trying in 10 seconds")


def test_ignores_ordinary_prose():
    assert not nr.detect("I will retry the approach with a new plan")
    assert not nr.detect("all good, continuing")


def test_observation_window():
    assert nr.within_observation_window(100.0, 100.0 + 60, minutes=15)
    assert not nr.within_observation_window(100.0, 100.0 + 16 * 60, minutes=15)
    assert not nr.within_observation_window(None, 100.0)
