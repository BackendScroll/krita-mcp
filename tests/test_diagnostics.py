"""Diagnostics: which side a failure came from, and the per-command log.

A failure surfaces in AutoPainter as a bridge error whatever caused it, so
the log has to say whether the client sent something wrong ("client"), the
plugin itself failed ("bridge"), or Krita's API refused or misbehaved
("krita"), and who the client was.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

MODULE_PATH = Path(__file__).parents[1] / "krita-plugin" / "kritamcp" / "protocol_v5.py"
SPEC = importlib.util.spec_from_file_location("krita_protocol_v5_diagnostics", MODULE_PATH)
protocol = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(protocol)


def test_fault_origin_names_the_side_that_failed():
    assert protocol.fault_origin("invalid_strokes") == "client"
    assert protocol.fault_origin("revision_conflict") == "client"
    assert protocol.fault_origin("transaction_commit_failed") == "krita"
    assert protocol.fault_origin("image_busy") == "krita"
    assert protocol.fault_origin("internal_error") == "bridge"
    assert protocol.fault_origin("something_new") == "bridge"


def test_every_error_code_raised_in_the_plugin_has_an_explicit_origin():
    import re

    source = "".join(
        p.read_text() for p in (MODULE_PATH.parent / "__init__.py", MODULE_PATH)
    )
    codes = set(re.findall(r'ProtocolError\(\s*"([a-z_]+)"', source))
    assert codes, "no ProtocolError codes found"
    assert codes <= set(protocol.FAULT_ORIGINS), sorted(codes - set(protocol.FAULT_ORIGINS))


def test_error_response_carries_the_origin():
    error = protocol.ProtocolError("capture_failed", "x")
    assert protocol.error_response("r1", error)["error"]["origin"] == "krita"


def _rgba8(pixels):
    return bytes(b for p in pixels for b in p)


def test_count_changed_pixels_sees_colour_changes_alpha_cannot():
    before = _rgba8([(10, 10, 10, 255), (20, 20, 20, 255), (0, 0, 0, 0)])
    after = _rgba8([(10, 10, 10, 255), (90, 20, 20, 255), (5, 5, 5, 255)])
    assert protocol.count_marked_pixels(after, 3, 1) - protocol.count_marked_pixels(before, 3, 1) == 1
    assert protocol.count_changed_pixels(before, after, 3, 1) == 2
    assert protocol.count_changed_pixels(before, after[:-1], 3, 1) == -1


def test_command_record_classifies_and_summarises_paint_results():
    envelope = {"request_id": "r1", "session_id": "s1", "action": "paint_strokes", "params": {"strokes": [{}, {}]}}
    response = {"ok": True, "result": {"strokes": [
        {"stroke_id": "a", "painted_pixels": 0, "brush_name": "k) Blender Basic"},
        {"stroke_id": "b", "painted_pixels": 40},
    ]}}
    record = protocol.command_record(envelope, response, 12.3456, "autopainter:swatch")
    assert record["client"] == "autopainter:swatch" and record["action"] == "paint_strokes"
    assert record["ok"] is True and record["ms"] == 12.3
    assert record["strokes"] == 2 and record["unmarked"] == [{"stroke_id": "a", "brush": "k) Blender Basic"}]

    failed = protocol.command_record(envelope, protocol.error_response("r1", protocol.ProtocolError("invalid_strokes", "bad")), 1.0, None)
    assert failed["ok"] is False and failed["code"] == "invalid_strokes" and failed["origin"] == "client"
    assert failed["client"] == "unknown"


def test_command_log_appends_json_lines_rotates_and_never_raises(tmp_path):
    path = tmp_path / "commands.jsonl"
    log = protocol.CommandLog(path, max_bytes=200)
    for i in range(10):
        log.write({"i": i, "pad": "x" * 40})
    assert [json.loads(line)["i"] for line in path.read_text().splitlines()][-1] == 9
    assert path.with_suffix(".jsonl.1").is_file()
    assert path.stat().st_size <= 200
    protocol.CommandLog(tmp_path / "missing" / "dir" / "\0bad", max_bytes=10).write({"a": 1})


def test_logging_a_command_never_raises_even_for_a_malformed_envelope(tmp_path):
    log = protocol.CommandLog(tmp_path / "c.jsonl")
    log.command({"params": "not a dict", "action": "paint_strokes"}, {"ok": True, "result": "junk"}, 1.0, None)
    log.command(None, None, 1.0, None)
    assert (tmp_path / "c.jsonl").read_text().count("\n") >= 1
