"""Tests for the soak report tool.

The fixture under `fixtures/soak/` is deliberately small and hand-checkable: it
carries every shape the tool has to survive — a capture that opens with build
output, ANSI-coloured serial lines, both backend log formats, a 1798 s session,
a lost close frame, a truncated answer, an underrun, and one ASGI traceback.
The numbers below are asserted because they are the ones the documentation
quotes; a silent change to the aggregation must break a test, not a runbook.
"""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts.soak_report import (
    ANCHOR_TOLERANCE_S,
    LogError,
    Section,
    _meta_time,
    build_gate,
    build_sessions,
    compare,
    derive_anchor,
    latest_event,
    percentile,
    report,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "soak"
UNTIL = datetime(2026, 1, 2, tzinfo=UTC)
BOOT = datetime(2026, 1, 1, tzinfo=UTC)


def _rows(section: Section) -> dict[str, str]:
    """Index a rendered section by label, so assertions name the metric."""
    return {label: value for label, value, _denominator in section.rows if label}


def test_percentile_uses_linear_interpolation_not_nearest_rank() -> None:
    # The choice is documented in --help and in docs/soak.md, and it changes the
    # answer on real data: nearest-rank would say 3 here.
    assert percentile([1.0, 3.0, 5.0], 0.5) == 3.0
    # position = (3-1)*0.9 = 1.8, so 5 + (1798-5)*0.8 = 1439.4; the report
    # rounds that to "1439 s" for display.
    assert percentile([3.0, 1798.0, 5.0], 0.9) == pytest.approx(1439.4)


def test_percentile_of_nothing_is_none_not_zero() -> None:
    # A zero would be indistinguishable from a real measurement in a report.
    assert percentile([], 0.5) is None


def test_derive_anchor_recovers_the_device_boot_time() -> None:
    text, payload = report(FIXTURE_DIR, UNTIL)

    meta = payload["meta"]
    assert datetime.fromisoformat(meta["window_start"]) == BOOT
    assert meta["anchor_spread_s"] == pytest.approx(0.0, abs=0.05)
    assert "device boot 2026-01-01T00:00:00" in text


def test_a_start_based_anchor_would_be_wrong_for_this_fixture() -> None:
    # The fixture opens with build output, exactly like the real capture whose
    # START-based anchor landed 35 minutes early. Nothing may depend on it.
    satellite = (FIXTURE_DIR / "satellite-soak.log").read_text().splitlines()
    backend = (FIXTURE_DIR / "backend.log").read_text().splitlines()

    boot, _spread = derive_anchor(satellite, backend)

    first_uptime_ms = 26  # the "I (26) boot:" line, not the acceptance event
    start_plus_uptime = BOOT + __import__("datetime").timedelta(
        milliseconds=first_uptime_ms
    )
    assert boot == BOOT
    assert boot != start_plus_uptime


def test_derive_anchor_rejects_an_inconsistent_log_pair() -> None:
    satellite = ["I (2000) ws: connected", "I (8000) ws: connected"]
    backend = [
        '2026-01-01T00:00:02.000000001Z INFO: 1 - "WebSocket /ws/voice" [accepted]',
        # 60 s later than the uptime implies: not the same events.
        '2026-01-01T00:02:08.000000001Z INFO: 1 - "WebSocket /ws/voice" [accepted]',
    ]

    with pytest.raises(LogError, match="anchor unstable"):
        derive_anchor(satellite, backend)


def test_the_anchor_tolerance_is_the_documented_one() -> None:
    # docs/soak.md tells an operator that a spread above 2 s is a hard error.
    assert ANCHOR_TOLERANCE_S == 2.0


def test_session_numbers_match_the_fixture() -> None:
    _text, payload = report(FIXTURE_DIR, UNTIL)
    sessions = _rows_dict(payload, "Sessions")

    assert sessions["device sessions ended"] == "3"
    assert sessions["server sessions opened"] == "3"
    assert sessions["server sessions closed (deduplicated)"] == "3"
    assert sessions["loss signature"] == "3 transport_poll_write"
    assert sessions["no close frame received"] == "0"
    assert sessions["mean"] == "602 s"
    assert sessions["p50"] == "5 s"
    assert sessions["p90"] == "1439 s"
    assert sessions["max"] == "1798 s"
    assert sessions["distribution"] == "2 <10 s, 1 >=1790 s"
    assert sessions["reconciliation"] == "3 closes vs 3 ends"


def test_the_gate_numbers_and_buckets_match_the_fixture() -> None:
    _text, payload = report(FIXTURE_DIR, UNTIL)
    gate = _rows_dict(payload, "Wake word gate")

    assert gate["detections"] == "3"
    assert gate["score p50"] == "0.97"
    assert gate["score below 0.60"] == "1"
    assert gate["accepted turns"] == "2"
    assert gate["one-breath turns"] == "1 (50%)"
    assert gate["rejections"] == "5"
    # One rejection per bucket, and the empty bucket is omitted rather than
    # printed as 0 — the fixture's 0.5-6 s case does not exist on purpose.
    assert gate["  never armed"] == "1"
    assert gate["  >60 s"] == "1"
    assert gate["  10-60 s"] == "1"
    assert gate["  6-10 s"] == "1"
    assert gate["  <=0.5 s"] == "1"
    assert "  0.5-6 s" not in gate


def test_latency_numbers_match_the_fixture() -> None:
    _text, payload = report(FIXTURE_DIR, UNTIL)
    latency = _rows_dict(payload, "Latency")

    assert latency["turns with timings"] == "2"
    assert latency["graph_ttft_ms"] == "p50 3000 · p90 3800 · max 4000 ms"
    assert latency["first audio > 3 s"] == "2 (100%)"


def test_playback_and_device_numbers_match_the_fixture() -> None:
    _text, payload = report(FIXTURE_DIR, UNTIL)
    playback = _rows_dict(payload, "Playback")
    device = _rows_dict(payload, "Device")

    assert playback["replies with audio"] == "2"
    assert playback["size p50"] == "24000 B (0.8 s)"
    assert playback["ring full (truncated)"] == "1 (50%)"
    assert playback["underruns"] == "1"
    assert device["LED transitions"] == "3 IDLE, 3 LISTENING, 1 THINKING, 1 SPEAKING"
    assert device["transcript frames"] == "2"
    assert device["boots"] == "1"


def test_asgi_exceptions_are_counted_per_session_not_per_class_name() -> None:
    # The real soak's traceback contains "ClientDisconnected" twice per session;
    # counting the class name doubled the metric. This is the definition that
    # survives that: one "Exception in ASGI application" per failed close.
    _text, payload = report(FIXTURE_DIR, UNTIL)
    errors = _rows_dict(payload, "Server errors")

    assert errors["ASGI exceptions"].startswith("1 ")


def test_a_section_with_no_source_lines_says_n_a_instead_of_zero(
    tmp_path: Path,
) -> None:
    (tmp_path / "satellite-soak.log").write_text(
        "I (2000) ws: connected\nI (3000) transport_ws: Error transport_poll_write\n",
        encoding="utf-8",
    )
    (tmp_path / "backend.log").write_text(
        '2026-01-01T00:00:02.000000001Z INFO: 1 - "WebSocket /ws/voice" [accepted]\n',
        encoding="utf-8",
    )

    text, payload = report(tmp_path, UNTIL)
    gate = _rows_dict(payload, "Wake word gate")

    assert gate["detections"] == "n/a (0 matching lines)"
    assert "n/a (0 matching lines)" in text


def test_main_exits_non_zero_when_a_section_has_no_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "sys.argv",
        ["soak_report", "--dir", str(tmp_path), "--until", "2026-01-02T00:00:00Z"],
    )
    (tmp_path / "satellite-soak.log").write_text(
        "I (2000) ws: connected\nI (3000) transport_ws: Error transport_poll_write\n",
        encoding="utf-8",
    )
    (tmp_path / "backend.log").write_text(
        '2026-01-01T00:00:02.000000001Z INFO: 1 - "WebSocket /ws/voice" [accepted]\n',
        encoding="utf-8",
    )

    import scripts.soak_report as module

    assert module.main() == 1
    assert "no source lines" in capsys.readouterr().err


def test_compare_refuses_reports_of_different_kinds(tmp_path: Path) -> None:
    # Windows may differ (see the span test); what may not is the measurement
    # being a different kind of measurement.
    _text, current = report(FIXTURE_DIR, UNTIL)
    _copy_capture(tmp_path, satellite=None)
    _text, server_only = report(tmp_path, UNTIL, since=BOOT)

    code, message = compare(server_only, current)

    assert code == 1
    assert "NOT COMPARABLE" in message
    assert "anchor_source" in message


def test_compare_accepts_two_identical_reports() -> None:
    _text, payload = report(FIXTURE_DIR, UNTIL)
    code, message = compare(payload, payload)
    assert code == 0
    assert "Comparison" in message


def test_the_written_report_is_json_and_carries_no_duration_samples(
    tmp_path: Path,
) -> None:
    from scripts.soak_report import main as _main  # noqa: F401 - import check

    _text, payload = report(FIXTURE_DIR, UNTIL)
    encoded = json.dumps(payload)

    assert len(encoded) < 20_000, "report.json must stay diffable"
    assert "durations" not in payload["numbers"]["sessions"]
    assert payload["meta"]["percentile_rule"] == "linear, (n-1) basis"


def _rows_dict(payload: dict, section: str) -> dict[str, str]:
    """Index a payload section by label (the rendered rows are triples)."""
    return {
        label: value
        for label, value, _denominator in payload["sections"][section]
        if label
    }


def test_gate_rejections_ignore_lines_outside_the_window() -> None:
    backend = [
        '2026-01-01T00:00:02.000000001Z INFO: 1 - "WebSocket /ws/voice" [accepted]',
        '2025-12-31T23:00:00.000000001Z {"message": "ignored: no wake word (speech=1.0s, since_arm=never)"}',
    ]
    section, data = build_gate(backend, BOOT, UNTIL, 0.5)

    assert data["rejected"] == 0
    assert _rows(section)["rejections"] == "n/a (0 matching lines)"


def _installed_german_locale() -> str:
    """Return the German locale this libc actually has, or skip.

    `de_DE.UTF-8` and `de_DE.utf8` are both in the wild, and glibc silently
    falls back to C for a name it does not know — which would make the
    comparison below vacuous instead of informative.
    """
    listing = subprocess.run(
        ["locale", "-a"], capture_output=True, text=True, check=False
    ).stdout
    available = {line.strip().replace("-", "").lower() for line in listing.splitlines()}
    for candidate in ("de_DE.UTF-8", "de_DE.utf8"):
        if candidate.replace("-", "").lower() in available:
            return candidate
    pytest.skip("no German locale installed, so there is nothing to compare against")


def test_the_report_is_identical_under_a_german_locale(tmp_path: Path) -> None:
    # The shell one-liners this tool replaced printed zeros in `de_DE`, because
    # `sort -n` wants a decimal comma there. Python's parsing and formatting are
    # locale-independent, so this run must not move a single digit; the test
    # exists to catch a future refactor that shells out or uses `locale.atof`.
    german = _installed_german_locale()
    script = Path(__file__).resolve().parents[1] / "scripts" / "soak_report.py"
    out = tmp_path / "report.json"

    def run_as(locale: str) -> str:
        result = subprocess.run(
            [
                sys.executable,
                str(script),
                "--dir",
                str(FIXTURE_DIR),
                "--until",
                "2026-01-02T00:00:00Z",
                "--out",
                str(out),
            ],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env={
                **os.environ,
                "LC_ALL": locale,
                "LC_NUMERIC": locale,
                "LANG": locale,
                "PYTHONPATH": str(script.parents[1]),
            },
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    assert run_as("C") == run_as(german)


def test_the_banner_supplies_the_firmware_and_the_boot_count() -> None:
    # The version is the only record of what actually ran on the device, and a
    # second boot resets the uptime clock — so both are read, and `boots` is a
    # gate (see the reboot tests), not decoration.
    _text, payload = report(FIXTURE_DIR, UNTIL)

    assert payload["meta"]["firmware_version"] == "v0.4.0-25-g9adf84f"
    assert payload["meta"]["idf_version"] == "v5.4.4"
    assert payload["meta"]["boots"] == 1
    assert payload["meta"]["anchor_source"] == "pairs"


def test_a_rebooted_capture_is_refused(tmp_path: Path) -> None:
    # derive_anchor pairs from the END, so with enough reconnects after a reboot
    # it silently re-anchors to the reboot with a spread of 0.00 — a confident
    # report about a window hours shorter than the capture.
    _copy_capture(tmp_path, satellite="satellite-reboot.log")

    with pytest.raises(LogError, match="rebooted"):
        report(tmp_path, UNTIL)


def test_allow_reboot_reports_the_final_segment_only(tmp_path: Path) -> None:
    _copy_capture(tmp_path, satellite="satellite-reboot.log")

    text, payload = report(tmp_path, UNTIL, allow_reboot=True)

    device = _rows_dict(payload, "Device")
    assert payload["meta"]["boots"] == 2
    assert payload["meta"]["firmware_version"] == "v0.4.0-25-g9adf84f"
    assert device["boots"] == "2"
    # One session end and three LISTENING transitions exist after the last boot;
    # the pre-reboot lines would double both if the cut were missing.
    assert _rows_dict(payload, "Sessions")["device sessions ended"] == "1"
    assert device["LED transitions"] == "3 LISTENING"
    assert "final boot segment only" in text


def test_a_server_only_capture_says_so_instead_of_zero(tmp_path: Path) -> None:
    # Absence is not a defect: the operator chose a capture with no device, so
    # no row may claim "0 matching lines" and no section may fail the run.
    _copy_capture(tmp_path, satellite=None)

    _text, payload = report(tmp_path, UNTIL, since=BOOT)

    sessions = _rows_dict(payload, "Sessions")
    assert sessions["device sessions ended"] == "n/a (no satellite log)"
    assert sessions["loss signature"] == "n/a (no satellite log)"
    assert sessions["no close frame received"] == "n/a (no satellite log)"
    assert _rows_dict(payload, "Playback")["underruns"] == "n/a (no satellite log)"
    assert _rows_dict(payload, "Device")["boots"] == "n/a (no satellite log)"
    assert payload["empty_sections"] == []
    assert payload["meta"]["anchor_source"] == "since"
    assert payload["meta"]["window_start"] == BOOT.isoformat()
    assert payload["meta"]["satellite_log"] is False


def test_a_server_only_capture_without_since_names_the_flag(tmp_path: Path) -> None:
    _copy_capture(tmp_path, satellite=None)

    with pytest.raises(LogError, match="--since"):
        report(tmp_path, UNTIL)


def test_since_defaults_to_the_meta_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Retyping the window by hand is how the first soak ended up 35 minutes off.
    _copy_capture(tmp_path, satellite=None)
    (tmp_path / "META").write_text(
        "satellite=off\ncapture_started_utc=2026-01-01T00:00:00Z\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "soak_report",
            "--dir",
            str(tmp_path),
            "--until",
            "2026-01-02T00:00:00Z",
            "--out",
            str(tmp_path / "report.json"),
        ],
    )

    import scripts.soak_report as module

    assert module.main() == 0
    written = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert written["meta"]["anchor_source"] == "since"
    assert written["meta"]["window_start"] == "2026-01-01T00:00:00+00:00"
    assert "from META" in capsys.readouterr().err


def test_compare_refuses_reports_with_different_anchor_sources() -> None:
    _text, anchored = report(FIXTURE_DIR, UNTIL)
    _text, wall_clock = report(FIXTURE_DIR, UNTIL)
    wall_clock["meta"]["anchor_source"] = "since"

    code, message = compare(wall_clock, anchored)

    assert code == 1
    assert "anchor_source" in message


def test_compare_refuses_a_firmware_change_unless_allowed() -> None:
    _text, current = report(FIXTURE_DIR, UNTIL)
    _text, previous = report(FIXTURE_DIR, UNTIL)
    previous["meta"]["firmware_version"] = "v0.4.0-24-gdeadbee"

    code, message = compare(current, previous)

    assert code == 1
    assert "firmware_version" in message
    assert compare(current, previous, allow_firmware_change=True)[0] == 0


def test_compare_refuses_a_report_from_the_previous_schema() -> None:
    _text, current = report(FIXTURE_DIR, UNTIL)
    _text, previous = report(FIXTURE_DIR, UNTIL)
    previous["meta"]["schema_version"] = 1

    code, message = compare(current, previous)

    assert code == 1
    assert "schema_version" in message


def _copy_capture(tmp_path: Path, *, satellite: str | None) -> None:
    """Lay out a capture directory, optionally with a serial log.

    Args:
        tmp_path: Where to write.
        satellite: Fixture filename for `satellite-soak.log`, or None for a
            server-only capture.
    """
    for name in ("backend.log", "frontend.log"):
        (tmp_path / name).write_text(
            (FIXTURE_DIR / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    if satellite is not None:
        (tmp_path / "satellite-soak.log").write_text(
            (FIXTURE_DIR / satellite).read_text(encoding="utf-8"), encoding="utf-8"
        )


def test_pointing_at_the_parent_directory_names_a_run(tmp_path: Path) -> None:
    # Soak captures now live one directory per run, so `--dir ~/wake-soak` is
    # the easy mistake. The error has to say what to do instead of only that a
    # file is missing.
    (tmp_path / "20260101T000000Z").mkdir()
    (tmp_path / "20260102T000000Z").mkdir()

    with pytest.raises(LogError, match="run directories"):
        report(tmp_path, UNTIL)


def test_a_section_with_some_numbers_is_not_reported_as_empty() -> None:
    # A gate that saw 9 rejections and 0 detections has data. Treating any n/a
    # row as "no source lines" mislabelled whole sections and failed captures
    # that worked — the first real run of this tool hit it.
    section = Section("Gate")
    section.add("detections", None)
    section.add("rejections", 9)

    assert section.empty is False

    empty_section = Section("Latency")
    empty_section.add("stt_ms", None)
    assert empty_section.empty is True


def test_until_defaults_to_the_recorded_capture_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The collector records both bounds, so the report after a soak needs no
    # arguments at all — and a hand-typed bound cannot drift.
    _copy_capture(tmp_path, satellite="satellite-soak.log")
    (tmp_path / "META").write_text(
        "capture_started_utc=2026-01-01T00:00:00Z\n"
        "capture_ended_utc=2026-01-02T00:00:00Z\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "sys.argv",
        ["soak_report", "--dir", str(tmp_path), "--out", str(tmp_path / "report.json")],
    )

    import scripts.soak_report as module

    assert module.main() == 0
    written = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert written["meta"]["until"] == "2026-01-02T00:00:00+00:00"
    assert "from META" in capsys.readouterr().err


def test_until_is_required_when_nothing_records_an_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # No META and no timestamped line anywhere: there is nothing to derive the
    # window from, so the tool asks rather than inventing one.
    monkeypatch.setattr(
        "sys.argv",
        ["soak_report", "--dir", str(tmp_path), "--out", str(tmp_path / "r.json")],
    )

    import scripts.soak_report as module

    assert module.main() == 1
    assert "--until" in capsys.readouterr().err


def test_compare_accepts_two_soaks_with_different_windows() -> None:
    # Two captures start at different boots and end at different --until bounds
    # by construction. Refusing on that made the comparison this tool exists
    # for — "is this soak worse than the last one?" — impossible.
    _text, early = report(FIXTURE_DIR, datetime(2026, 1, 2, tzinfo=UTC))
    _text, late = report(FIXTURE_DIR, datetime(2026, 1, 3, tzinfo=UTC))

    code, message = compare(late, early)

    assert code == 0
    assert "window" in message
    assert "different spans" in message


def test_compare_still_refuses_a_different_threshold() -> None:
    _text, current = report(FIXTURE_DIR, UNTIL)
    _text, previous = report(FIXTURE_DIR, UNTIL)
    current["meta"]["voice_settings"] = {"voice_wake_word_threshold": 0.5}
    previous["meta"]["voice_settings"] = {"voice_wake_word_threshold": 0.3}

    code, message = compare(current, previous)

    assert code == 1
    assert "voice_wake_word_threshold" in message


def test_until_falls_back_to_the_last_recorded_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A capture stopped by an older build has no capture_ended_utc. Nothing
    # exists after the last line, so deriving the bound from it is observed, not
    # guessed — and it beats making the operator retype a timestamp.
    _copy_capture(tmp_path, satellite="satellite-soak.log")
    (tmp_path / "META").write_text("capture_started_utc=2026-01-01T00:00:00Z\n")
    monkeypatch.setattr(
        "sys.argv",
        ["soak_report", "--dir", str(tmp_path), "--out", str(tmp_path / "report.json")],
    )

    import scripts.soak_report as module

    assert module.main() == 0
    err = capsys.readouterr().err
    assert "from the last line in the capture" in err
    written = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    # The fixture's newest line is the 1798 s nginx session closing at
    # 00:30:10. The bound is exclusive, so it has to sit one second later.
    assert written["meta"]["until"] == "2026-01-01T00:30:11+00:00"


def test_latest_event_ignores_lines_without_a_timestamp(tmp_path: Path) -> None:
    (tmp_path / "backend.log").write_text(
        "no timestamp here\n"
        '2026-01-01T00:00:10.900000001Z {"message": "a"}\n'
        '2026-01-01T00:00:12.500000001Z {"message": "b"}\n',
        encoding="utf-8",
    )

    assert latest_event(tmp_path) == datetime(2026, 1, 1, 0, 0, 13, tzinfo=UTC)


def _sessions_from(
    satellite: list[str] | None,
    backend: list[str] | None = None,
    frontend: list[str] | None = None,
    *,
    forced_close_at: datetime | None = None,
) -> tuple[Section, dict]:
    """Build the Sessions section from synthetic lines."""
    return build_sessions(
        satellite,
        backend or [],
        frontend,
        BOOT,
        UNTIL,
        forced_close_at,
    )


def test_the_loss_predicate_counts_none_1006_and_server_errors() -> None:
    satellite = [
        "I (1000) ws: session ended after 10 s (none) code=none",
        "I (2000) ws: session ended after 10 s (close frame) code=1006",
        "I (3000) ws: session ended after 10 s (close frame) code=1000",
        "I (4000) ws: session ended after 10 s (server close) code=1011",
        "I (5000) ws: session ended after 10 s (server close) code=1012",
        "I (6000) ws: session ended after 10 s (disconnected) code=none",
    ]

    section, data = _sessions_from(satellite)

    assert data["losses"] == 4
    assert {label: value for label, value, _d in section.rows}[
        "losses (predicate)"
    ] == "4"


def test_a_raw_transport_line_counts_once_and_the_forced_window_excludes_it() -> None:
    satellite = [
        "E (1500) transport_ws: Error transport_poll_write",
        "I (2000) ws: session ended after 10 s (close frame) code=1000",
        "E (2500) transport_ws: Error transport_poll_write",
        "I (200000) ws: session ended after 10 s (none) code=none",
    ]
    forced = BOOT + timedelta(seconds=2)

    section, data = _sessions_from(satellite, forced_close_at=forced)
    rows = {label: value for label, value, _d in section.rows}

    assert data["poll_write"] == 1
    assert data["forced_raw"] == 1
    assert data["forced_sessions"] == 1
    assert data["losses"] == 1
    assert rows["loss signature"] == "1 transport_poll_write"
    assert rows["forced close (excluded)"] == "1 sessions, 1 raw lines"


def test_a_new_style_nginx_line_is_read_and_an_old_one_is_absent() -> None:
    new = [
        '2026-01-01T00:00:10.000000001Z 172.18.0.10 "GET /ws/voice" 101 rt=5.0 urt=0.01 sent=1'
    ]
    old = [
        (
            "2026-01-01T00:00:10.000000001Z 172.18.0.10 - - [01/Jan/2026:00:00:10 +0000] "
            '"GET /ws/voice?api_key=REDACTED HTTP/1.1" 101 0 "-" "-"'
        )
    ]

    section, data = _sessions_from(None, frontend=new)
    rows = {label: value for label, value, _d in section.rows}
    assert rows["nginx session p50"] == "5 s"
    assert data["nginx_sessions"] == [5.0]

    old_section, _old_data = _sessions_from(None, frontend=old)
    old_rows = {label: value for label, value, _d in old_section.rows}
    assert old_rows["nginx session p50"].startswith("n/a (old nginx format)")


def test_meta_time_returns_the_last_entry(tmp_path: Path) -> None:
    (tmp_path / "META").write_text(
        "forced_close_utc=2026-01-01T00:00:00Z\n"
        "forced_close_utc=2026-01-01T00:10:00Z\n"
        "forced_close_utc=not-a-time\n",
        encoding="utf-8",
    )

    assert _meta_time(tmp_path, "forced_close_utc") == datetime(
        2026, 1, 1, 0, 10, tzinfo=UTC
    )


def test_the_renamed_close_metric_has_no_numeric_delta() -> None:
    current = {
        "meta": {"schema_version": 2, "anchor_source": "pairs"},
        "sections": {"Sessions": [["server sessions closed (deduplicated)", "3", ""]]},
    }
    previous = {
        "meta": {"schema_version": 2, "anchor_source": "pairs"},
        "sections": {"Sessions": [["server sessions closed", "6", ""]]},
    }

    code, text = compare(current, previous)

    assert code == 0
    assert "6 -> 3" not in text


def test_server_sessions_are_segmented_by_open_not_by_session_id() -> None:
    # The satellite reuses ONE session id (`sat-<device>`) for every socket, so
    # keying the server stats by `session=` collapsed a whole soak into a single
    # entry — the 23 h run reported "server rx audio frames p50 [n=1]".
    backend = [
        '2026-01-01T00:00:01Z {"logger": "app.api.routes", "message": "voice session open (output_rate=16000, resampling=True)"}',
        '2026-01-01T00:00:10Z {"logger": "app.voice.session", "message": "voice session stats: device=d session=sat-d rx_audio_frames=500 rx_audio_s=10.0 tx_audio_frames=10 tx_audio_s=1.0 tx_control_frames=2 turns=1 detections=1 rejected=0 keepalives=0 max_gap_s=0.10 gaps_gt_1s=0 tx_max_send_ms=1.0 tx_slow_sends=0 tx_audio_failed=0 duration_s=10.0"}',
        '2026-01-01T00:00:11Z {"logger": "app.api.routes", "message": "voice session closed: client gone (code=1005, session=sat-d)"}',
        '2026-01-01T00:01:01Z {"logger": "app.api.routes", "message": "voice session open (output_rate=16000, resampling=True)"}',
        '2026-01-01T00:01:10Z {"logger": "app.voice.session", "message": "voice session stats: device=d session=sat-d rx_audio_frames=900 rx_audio_s=18.0 tx_audio_frames=20 tx_audio_s=2.0 tx_control_frames=4 turns=2 detections=2 rejected=1 keepalives=0 max_gap_s=0.20 gaps_gt_1s=0 tx_max_send_ms=2.0 tx_slow_sends=0 tx_audio_failed=0 duration_s=9.0"}',
        '2026-01-01T00:01:11Z {"logger": "app.api.routes", "message": "voice session closed: client gone (code=1005, session=sat-d)"}',
    ]

    section, data = _sessions_from(None, backend)
    rows = {label: value for label, value, _d in section.rows}

    assert data["opens"] == 2
    assert data["closes"] == 2
    assert rows["server sessions opened"] == "2"
    assert rows["server rx audio frames p50"] == "700"
    assert rows["server rx audio frames p50"].startswith("700")


def test_a_stats_line_after_its_close_stays_with_that_session() -> None:
    # The session writes its stats in a `finally`, the route logs the close in
    # its own — order can invert, and neither may split the group.
    backend = [
        '2026-01-01T00:00:01Z {"logger": "app.api.routes", "message": "voice session open (output_rate=16000, resampling=True)"}',
        '2026-01-01T00:00:02Z {"logger": "app.api.routes", "message": "voice session closed: client gone (code=1005, session=sat-d)"}',
        '2026-01-01T00:00:03Z {"logger": "app.voice.session", "message": "voice session stats: device=d session=sat-d rx_audio_frames=42 rx_audio_s=0.8 tx_audio_frames=1 tx_audio_s=0.1 tx_control_frames=1 turns=0 detections=0 rejected=0 keepalives=0 max_gap_s=n/a gaps_gt_1s=0 tx_max_send_ms=0.5 tx_slow_sends=0 tx_audio_failed=0 duration_s=2.0"}',
    ]

    _section, data = _sessions_from(None, backend)

    assert data["opens"] == 1
    assert data["closes"] == 1


def test_the_failing_write_kind_separates_timeout_from_socket_error() -> None:
    def line(fail_ms: str, fail_len: str) -> list[str]:
        body = (
            "I (1000) ws: session ended after 10 s (none) code=none link=1 "
            "queue=11/11 tx_audio=10 tx_text=1 tx_audio_failed=1 rx_audio=0 rx_text=1 "
            f"tx_max_ms=1345 tx_slow=2 tx_fail_ms={fail_ms} tx_fail_len={fail_len}"
        )
        return [body]

    socket_error, _ = _sessions_from(line("1345", "0"))
    timeout, _ = _sessions_from(line("2000", "0"))

    rows = {label: value for label, value, _d in socket_error.rows}
    assert (
        rows["device failing write"] == "socket error after 1345 ms (returned 0 bytes)"
    )
    assert {l: v for l, v, _d in timeout.rows}["device failing write"] == (
        "timeout after 2000 ms (returned 0 bytes)"
    )


def test_the_failing_write_row_is_absent_when_nothing_failed() -> None:
    # A healthy session must say so rather than invent a duration.
    line = (
        "I (1000) ws: session ended after 10 s (close frame) code=1000 link=1 "
        "queue=0/11 tx_audio=10 tx_text=1 tx_audio_failed=0 rx_audio=0 rx_text=1 "
        "tx_max_ms=120 tx_slow=1 tx_fail_ms=none tx_fail_len=0"
    )
    satellite = [line]

    section, _ = _sessions_from(satellite)
    rows = {label: value for label, value, _d in section.rows}

    assert rows["device failing write"].startswith("n/a (no failed send)")


def test_a_measured_zero_loss_is_reported_as_zero_not_as_missing() -> None:
    # The passing capture (1 session, closed deliberately) rendered
    # "losses (predicate): n/a (0 matching lines)", which reads as a broken
    # report on the one run that succeeded.
    line = (
        "I (1000) ws: session ended after 83034 s (close frame) code=1012 link=1 "
        "queue=0/11 tx_audio=10 tx_text=1 tx_audio_failed=0 rx_audio=0 rx_text=1 "
        "tx_max_ms=921 tx_slow=1 tx_fail_ms=none tx_fail_len=0"
    )
    satellite = [line]

    section, data = _sessions_from(satellite, forced_close_at=BOOT)
    rows = {label: value for label, value, _d in section.rows}

    assert data["losses"] == 0
    assert rows["losses (predicate)"] == "0"
    assert rows["loss signature"] == "0 transport_poll_write"
