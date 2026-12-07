from chatvoice.api.v1.conversation_stats import (
    _compile_regex,
    _histogram_series,
    _min_max_avg,
    _outlier_cutoff,
)


def test_summary_has_median_and_quartiles():
    agg = _min_max_avg([1.0, 2.0, 3.0, 4.0, 100.0])
    assert agg["n"] == 5
    assert agg["median"] == 3.0
    assert agg["q1"] < agg["median"] < agg["q3"]
    single = _min_max_avg([7.0])
    assert single["median"] == 7.0 and single["q1"] is None and single["std"] is None


def test_outlier_goes_to_overflow_bin():
    # 20 short sessions and one left open for hours
    values = [float(v) for v in range(1, 21)] + [500.0]
    cutoff = _outlier_cutoff(values)
    assert cutoff is not None and cutoff < 500
    hist = _histogram_series(
        [{"name": None, "values": values, "mean": None}],
        integer=False,
        overflow_at=cutoff,
    )
    assert hist["overflow"] == 1
    assert hist["labels"][-1].startswith("> ")
    assert hist["series"][0]["counts"][-1] == 1
    assert sum(hist["series"][0]["counts"]) == len(values)


def test_no_overflow_without_outliers():
    assert _outlier_cutoff([float(v) for v in range(1, 30)]) is None
    hist = _histogram_series(
        [{"name": None, "values": [1.0, 2.0, 3.0], "mean": 2.0}], integer=True
    )
    assert hist["overflow"] == 0 and hist["labels"] == ["1", "2", "3"]


def test_regex_errors_are_in_spanish():
    assert _compile_regex("(")[1] == "falta cerrar un paréntesis «)» (al final)"
    assert "posición 1" in _compile_regex("*a")[1]
    assert _compile_regex("^p0")[1] is None


def test_quartiles_stay_within_the_data():
    # The default "exclusive" method gave -6.2 for these two values
    agg = _min_max_avg([10.0, 75.0])
    assert 10.0 <= agg["q1"] <= agg["q3"] <= 75.0


def test_number_formats():
    from chatvoice.api.v1.conversation_stats import _fmt_num, _fmt_seconds

    assert _fmt_num(2.0) == "2" and _fmt_num(9.46) == "9.5" and _fmt_num(None) == "—"
    assert _fmt_seconds(60) == "1m" and _fmt_seconds(119.6) == "2m"
    assert _fmt_seconds(125) == "2m 5s" and _fmt_seconds(7200) == "2h"
    assert _fmt_seconds(17.0) == "17s" and _fmt_seconds(2.14) == "2.1s"


def test_idle_tail_flags_sessions_left_open():
    from datetime import datetime, timedelta

    from chatvoice.api.v1.conversation_stats import _idle_tail

    last = datetime(2026, 1, 1, 10, 0)
    assert _idle_tail(last + timedelta(hours=36), last)
    assert not _idle_tail(last + timedelta(minutes=5), last)
    assert not _idle_tail(None, last)
