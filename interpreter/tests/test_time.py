"""M46 — clocks, durations, and the civil calendar.

Two halves, tested differently on purpose.

The **clocks** are builtins, so they are two implementations — Python in
`builtins.py`, LLVM in `llvm_runtime.py` — that can genuinely disagree,
and the thing most likely to be wrong is not the arithmetic but *which
clock* is read. Darwin's `CLOCK_MONOTONIC` is a different clock from
Linux's and keeps counting while the machine sleeps, so the native
backend reads `CLOCK_UPTIME_RAW` there instead, which is what CPython's
`time.monotonic_ns()` reads. That choice is checked by bracketing both
runtimes between two CPython readings: a wrong clock id is off by three
orders of magnitude and cannot land inside the window.

The **calendar** is written in Omni, so both runtimes run the same code
and a difference between them would be a language bug rather than a
calendar bug. Its correctness is therefore checked against an external
oracle — CPython's `datetime`, which is a real independent authority —
over a sweep that includes dates before 1970, leap years, century
boundaries and the ends of the supported range.

Omni's `/` **truncates** (`-7 / 2` is `-3`), so the calendar needs an
explicit floor division for negative timestamps. That is the single
most likely thing to be silently wrong here, which is why the sweep is
weighted toward negative inputs.
"""

from __future__ import annotations

import pathlib
import sys
from datetime import datetime, timedelta, timezone

import pytest

import two_runtimes

ROOT = pathlib.Path(__file__).resolve().parents[2]

PRELUDE = 'import "std/time.om" as time\n\n'

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _run(body: str, *, native: bool) -> str:
    return two_runtimes.output(body, native=native, prelude=PRELUDE)


def _lines(body: str) -> list[str]:
    return two_runtimes.lines(body, prelude=PRELUDE)


RUNTIMES = two_runtimes.RUNTIMES


def _expected_iso(ns: int) -> str:
    """CPython's answer for `time.format(ns)`.

    Computed with integer `divmod` and a `timedelta`, never
    `fromtimestamp(ns / 1e9)`: dividing by `1e9` first would round the
    nanoseconds away and make the oracle agree with a buggy
    implementation for the wrong reason.
    """
    seconds, nanos = divmod(ns, 1_000_000_000)
    moment = EPOCH + timedelta(seconds=seconds)
    text = moment.strftime("%Y-%m-%dT%H:%M:%S")
    if nanos:
        text += f".{nanos:09d}"
    return text + "Z"


#: Timestamps chosen to break things, not to pass.
SWEEP = [
    0,                        # the epoch itself
    1,                        # one nanosecond after
    999_999_999,              # the last nanosecond of 1969-12-31... no, of the epoch second
    1_000_000_000,            # exactly one second
    -1,                       # one nanosecond BEFORE the epoch -- floor division
    -999_999_999,
    -1_000_000_000,           # exactly one second before
    -1_000_000_001,
    1_700_000_000_123_456_789,
    951_782_400_000_000_000,  # 2000-02-29, a leap day in a century year
    -2_208_988_800_000_000_000,  # 1900-01-01, a century that is NOT a leap year
    4_107_542_400_000_000_000,   # 2100-03-01, after a non-leap century
    68_719_476_736,
    -68_719_476_736,
]


# -- the clocks ----------------------------------------------------------


@RUNTIMES
def test_the_wall_clock_is_a_plausible_timestamp(native):
    body = """let t = time.now()
println(to_string(t > 1700000000000000000))
println(to_string(t < 4000000000000000000))
"""
    assert _run(body, native=native).splitlines() == ["true", "true"]


@RUNTIMES
def test_the_monotonic_clock_never_goes_backwards(native):
    body = """var last = time.monotonic()
var ok = true
var i = 0
while i < 500 {
    let reading = time.monotonic()
    if reading < last { ok = false }
    last = reading
    i = i + 1
}
println(to_string(ok))
"""
    assert _run(body, native=native).splitlines() == ["true"]


@RUNTIMES
def test_sleep_waits_at_least_as_long_as_asked(native):
    body = """let start = time.monotonic()
time.sleep_millis(25)
let waited = time.elapsed(start)
println(to_string(waited >= 25000000))
println(to_string(waited < 5000000000))
"""
    assert _run(body, native=native).splitlines() == ["true", "true"]


@RUNTIMES
def test_a_non_positive_sleep_returns_immediately(native):
    """A duration is normally computed, so it goes negative exactly when
    the deadline has passed. `nanosleep(2)` answers `EINVAL` and
    CPython's `time.sleep` raises; both are the wrong answer for a
    caller doing arithmetic, so this is a no-op in both runtimes."""
    body = """let start = time.monotonic()
time.sleep(-1000000000)
time.sleep(0)
println(to_string(time.elapsed(start) < 1000000000))
"""
    assert _run(body, native=native).splitlines() == ["true"]


def test_both_runtimes_read_the_same_clocks_as_cpython():
    """**The clock-id check.** Each runtime prints both clocks, and both
    readings must land between two CPython readings taken either side.

    This is what catches a wrong clock id, and nothing cheaper does.
    Darwin's `CLOCK_MONOTONIC` (6) and `CLOCK_UPTIME_RAW` (8) differ by
    three orders of magnitude — 5321386393031000 against
    1796190440268315 when this was written — so picking the wrong one
    puts the reading nowhere near the window. A test that only checked
    "monotonic increases" would pass with either.
    """
    import time as pytime

    body = "println(to_string(time.now()))\nprintln(to_string(time.monotonic()))\n"
    wall_before, mono_before = pytime.time_ns(), pytime.monotonic_ns()
    readings = {
        "native": _run(body, native=True).split(),
        "omni run": _run(body, native=False).split(),
    }
    wall_after, mono_after = pytime.time_ns(), pytime.monotonic_ns()

    for label, (wall, mono) in readings.items():
        assert wall_before <= int(wall) <= wall_after, (
            f"{label}'s wall clock is outside the window CPython bracketed"
        )
        assert mono_before <= int(mono) <= mono_after, (
            f"{label}'s monotonic clock has a different origin from "
            "CPython's — that is a wrong clock id, not a slow test"
        )


# -- durations -----------------------------------------------------------


def test_duration_constructors():
    body = """println(to_string(time.seconds(3)))
println(to_string(time.millis(1500)))
println(to_string(time.micros(7)))
println(to_string(time.as_seconds(1500000000)))
println(to_string(time.as_millis(1500000000)))
"""
    assert _lines(body) == ["3000000000", "1500000000", "7000", "1.5", "1500.0"]


def test_the_nanosecond_constants():
    body = """println(to_string(time.NANOS_PER_MICRO))
println(to_string(time.NANOS_PER_MILLI))
println(to_string(time.NANOS_PER_SECOND))
println(to_string(time.NANOS_PER_MINUTE))
println(to_string(time.NANOS_PER_HOUR))
println(to_string(time.NANOS_PER_DAY))
"""
    assert _lines(body) == [
        "1000",
        "1000000",
        "1000000000",
        "60000000000",
        "3600000000000",
        "86400000000000",
    ]


# -- the calendar, against CPython ---------------------------------------


def test_utc_formatting_matches_cpython_over_the_sweep():
    """Including negative timestamps, which is where truncating division
    gives a date that is a day out and an hour that is negative."""
    body = "".join(f"println(time.format({ns}))\n" for ns in SWEEP)
    got = _lines(body)
    expected = [_expected_iso(ns) for ns in SWEEP]
    assert got == expected, "\n".join(
        f"{ns}: expected {want}, got {real}"
        for ns, want, real in zip(SWEEP, expected, got)
        if want != real
    )


def test_a_dense_sweep_of_days_matches_cpython():
    """One reading a day for a decade either side of the epoch, which
    walks every month length, every leap year and the 2000 century
    boundary."""
    stamps = [day * 86_400_000_000_000 for day in range(-3650, 3650, 37)]
    body = "".join(f"println(time.format({ns}))\n" for ns in stamps)
    got = _lines(body)
    assert got == [_expected_iso(ns) for ns in stamps]


def test_timestamp_is_the_exact_inverse_of_utc():
    body = "".join(
        f"println(to_string(time.timestamp(time.utc({ns})) == {ns}))\n" for ns in SWEEP
    )
    assert _lines(body) == ["true"] * len(SWEEP)


def test_the_calendar_fields_match_cpython():
    body = "".join(
        f"""let d{i} = time.utc({ns})
println(to_string(d{i}.year) + " " + to_string(d{i}.month) + " " + to_string(d{i}.day)
    + " " + to_string(d{i}.hour) + " " + to_string(d{i}.minute) + " " + to_string(d{i}.second)
    + " " + to_string(d{i}.nanosecond))
"""
        for i, ns in enumerate(SWEEP)
    )
    got = _lines(body)
    expected = []
    for ns in SWEEP:
        seconds, nanos = divmod(ns, 1_000_000_000)
        m = EPOCH + timedelta(seconds=seconds)
        expected.append(
            f"{m.year} {m.month} {m.day} {m.hour} {m.minute} {m.second} {nanos}"
        )
    assert got == expected


def test_weekday_matches_cpython_isoweekday():
    stamps = [day * 86_400_000_000_000 for day in range(-400, 400, 13)]
    body = "".join(
        f"println(to_string(time.weekday(time.utc({ns}))))\n" for ns in stamps
    )
    got = _lines(body)
    expected = [
        str((EPOCH + timedelta(seconds=ns // 1_000_000_000)).isoweekday())
        for ns in stamps
    ]
    assert got == expected


def test_day_of_year_matches_cpython():
    stamps = [day * 86_400_000_000_000 for day in range(-800, 800, 29)]
    body = "".join(
        f"println(to_string(time.day_of_year(time.utc({ns}))))\n" for ns in stamps
    )
    got = _lines(body)
    expected = [
        str((EPOCH + timedelta(seconds=ns // 1_000_000_000)).timetuple().tm_yday)
        for ns in stamps
    ]
    assert got == expected


def test_leap_years_match_cpython():
    import calendar

    years = [1, 4, 100, 400, 1600, 1700, 1800, 1900, 1996, 2000, 2024, 2100, 2400]
    body = "".join(f"println(to_string(time.is_leap_year({y})))\n" for y in years)
    got = _lines(body)
    assert got == ["true" if calendar.isleap(y) else "false" for y in years]


def test_days_in_month_matches_cpython():
    import calendar

    cases = [(y, m) for y in (1900, 1999, 2000, 2024) for m in range(1, 13)]
    body = "".join(
        f"println(to_string(time.days_in_month({y}, {m})))\n" for y, m in cases
    )
    got = _lines(body)
    assert got == [str(calendar.monthrange(y, m)[1]) for y, m in cases]


def test_days_in_month_rejects_a_month_out_of_range():
    body = """println(to_string(time.days_in_month(2024, 0)))
println(to_string(time.days_in_month(2024, 13)))
"""
    assert _lines(body) == ["0", "0"]


# -- the truncating-division trap ----------------------------------------


def test_negative_timestamps_are_not_off_by_a_day():
    """The regression that truncating division causes, written out.

    `-1 / 1000000000` is `0` in Omni, not `-1`, so a timestamp one
    nanosecond before the epoch would land on 1970-01-01 with a
    *negative* nanosecond field instead of on 1969-12-31. The explicit
    `floor_div` is what prevents it, and this is the test that would
    fail if it were removed.
    """
    body = """let d = time.utc(-1)
println(to_string(d.year) + "-" + to_string(d.month) + "-" + to_string(d.day))
println(to_string(d.hour) + ":" + to_string(d.minute) + ":" + to_string(d.second))
println(to_string(d.nanosecond))
"""
    assert _lines(body) == ["1969-12-31", "23:59:59", "999999999"]


# -- parsing -------------------------------------------------------------


def test_round_trips_through_iso8601():
    body = "".join(
        f"""match time.parse_iso8601(time.format({ns})) {{
    case Ok(p) => println(to_string(time.timestamp(p) == {ns}))
    case Err(e) => println("err " + e)
}}
"""
        for ns in SWEEP
        if -62_135_596_800_000_000_000 < ns  # within CPython's year range
    )
    got = _lines(body)
    assert got == ["true"] * len(got)
    assert len(got) == len([n for n in SWEEP if -62_135_596_800_000_000_000 < n])


def test_parsing_accepts_what_rfc3339_allows():
    body = """let forms: Array<String> = [
    "2024-01-15T12:30:45Z",
    "2024-01-15t12:30:45z",
    "2024-01-15T12:30:45.5Z",
    "2024-01-15T12:30:45.123456789Z",
    "1969-12-31T23:59:59Z"
]
for f in forms {
    match time.parse_iso8601(f) {
        case Ok(p) => println(time.iso8601(p))
        case Err(e) => println("err: " + e)
    }
}
"""
    assert _lines(body) == [
        "2024-01-15T12:30:45Z",
        "2024-01-15T12:30:45Z",
        "2024-01-15T12:30:45.500000000Z",
        "2024-01-15T12:30:45.123456789Z",
        "1969-12-31T23:59:59Z",
    ]


def test_a_fraction_is_scaled_not_read_as_an_integer():
    """`.5` is half a second, not five nanoseconds. Reading the digits
    as an integer is the obvious implementation and is wrong by eight
    orders of magnitude."""
    body = """match time.parse_iso8601("1970-01-01T00:00:00.5Z") {
    case Ok(p) => println(to_string(time.timestamp(p)))
    case Err(e) => println("err: " + e)
}
"""
    assert _lines(body) == ["500000000"]


@pytest.mark.parametrize(
    "text, because",
    [
        ("2024-01-15T12:30:45+05:00", "an offset is not UTC"),
        ("2024-01-15T12:30:45", "no zone at all"),
        ("2024-01-15 12:30:45Z", "a space instead of T"),
        ("2024-13-15T12:30:45Z", "month 13"),
        ("2024-02-30T12:30:45Z", "February never has 30 days"),
        ("2023-02-29T12:30:45Z", "2023 is not a leap year"),
        ("2024-01-15T24:30:45Z", "hour 24"),
        ("2024-01-15T12:60:45Z", "minute 60"),
        ("2024-01-15T12:30:60Z", "a leap second"),
        ("2024-01-15T12:30:45.Z", "a dot with no digits"),
        ("2024-01-15T12:30:45.1234567890Z", "finer than nanoseconds"),
        ("2024-01-15T12:30:45Zx", "trailing text"),
        ("x024-01-15T12:30:45Z", "a non-digit in the year"),
        ("", "empty"),
    ],
)
def test_parsing_refuses(text, because):
    body = f"""match time.parse_iso8601("{text}") {{
    case Ok(_p) => println("ACCEPTED")
    case Err(_e) => println("refused")
}}
"""
    assert _lines(body) == ["refused"], because


def test_february_29_is_accepted_in_a_leap_year():
    body = """match time.parse_iso8601("2024-02-29T00:00:00Z") {
    case Ok(p) => println(time.iso8601(p))
    case Err(e) => println("err: " + e)
}
"""
    assert _lines(body) == ["2024-02-29T00:00:00Z"]


# -- mechanism -----------------------------------------------------------


def test_the_monotonic_clock_id_is_written_down_once():
    """Darwin and Linux disagree on the number *and* on what the clock
    means, so the choice lives in one function rather than at each use.
    """
    from omnilang.llvm_runtime import RuntimeHelpers

    assert RuntimeHelpers._clock_id("realtime") == 0
    monotonic = RuntimeHelpers._clock_id("monotonic")
    import sys

    assert monotonic == (8 if sys.platform == "darwin" else 1)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows has no POSIX clock_gettime; its shim writes the struct itself",
)
def test_the_timespec_layout_matches_this_platform():
    """Linux has no `clock_gettime_nsec_np`, so there `struct timespec`
    is unavoidable and the field offsets are load-bearing.

    Measured through `ctypes` against the platform the suite is running
    on, not asserted from a header — the form of test the `struct
    dirent` bug taught. On Darwin this also confirms the layout the
    fallback *would* use if the `_np` call ever went away.

    **Not Windows**, on two counts, and both would have been misleading
    rather than informative: `c_long` is 4 bytes there, so this
    `Timespec` is 8 bytes and not the platform's; and `clock_gettime`
    does not exist to call — `_windows_clock_gettime` is the only writer
    of that struct, so it and `clock_read` agree by construction and
    there is no ABI between them to measure.
    """
    import ctypes

    from omnilang.llvm_runtime import RuntimeHelpers

    class Timespec(ctypes.Structure):
        _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]

    assert ctypes.sizeof(Timespec) == 16
    assert Timespec.tv_sec.offset == RuntimeHelpers._TIMESPEC_SEC
    assert Timespec.tv_nsec.offset == RuntimeHelpers._TIMESPEC_NSEC

    libc = ctypes.CDLL(None)
    libc.clock_gettime.argtypes = [ctypes.c_int, ctypes.POINTER(Timespec)]
    ts = Timespec()
    assert libc.clock_gettime(RuntimeHelpers._clock_id("realtime"), ctypes.byref(ts)) == 0
    # Reading the fields at those offsets must give a sane wall clock.
    import time as pytime

    seconds = ts.tv_sec + ts.tv_nsec / 1e9
    assert abs(seconds - pytime.time()) < 5, (
        "the timespec fields do not read as a wall clock at these offsets"
    )


def test_the_calendar_allocates_nothing_per_conversion():
    """`DateTime` is a value class, so breaking a timestamp apart is
    seven machine words on the stack rather than a heap object (ADR
    #66). `civil_from_days` returns an `Array<Int>`, which *is* an
    allocation, so the count is checked rather than assumed to be zero.
    """
    from test_llvm_codegen import _live_objects

    source = PRELUDE + """var total = 0
var i = 0
while i < 500 {
    let d = time.utc(i * 86400000000000)
    total = total + d.year + d.month + d.day
    i = i + 1
}
println(to_string(total))
"""
    # `_live_objects` parses the source itself, so an `import` needs a
    # real file path to resolve `std/time.om` against -- hence a driver
    # written inside the project rather than a temp directory.
    driver = ROOT / "interpreter" / "_time_leak_driver.om"
    driver.write_text(source)
    try:
        assert _live_objects(source, driver) == 0
    finally:
        driver.unlink(missing_ok=True)
