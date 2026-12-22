import json

from app.jsonl_ring import append_capped_jsonl, read_jsonl_records


def _append(path, number, *, high_water=5, trim_target=3):
  return append_capped_jsonl(
    path, {"n": number}, high_water=high_water, trim_target=trim_target,
  )


def test_ring_keeps_only_the_newest_records_once_past_the_high_water_mark(tmp_path):
  ring = tmp_path / "logs" / "ring.jsonl"

  for number in range(9):
    assert _append(ring, number)

  assert [record["n"] for record in read_jsonl_records(ring)] == [6, 7, 8]


def test_ring_below_the_high_water_mark_is_never_rewritten(tmp_path):
  ring = tmp_path / "ring.jsonl"

  for number in range(5):
    _append(ring, number)

  assert [record["n"] for record in read_jsonl_records(ring)] == [0, 1, 2, 3, 4]


def test_unwritable_ring_reports_failure_instead_of_raising(tmp_path):
  blocker = tmp_path / "not-a-directory"
  blocker.write_text("x")

  assert _append(blocker / "ring.jsonl", 1) is False


def test_reading_skips_damaged_lines_and_honors_the_limit(tmp_path):
  ring = tmp_path / "ring.jsonl"
  ring.write_text("\n".join([json.dumps({"n": 1}), "{broken", "", json.dumps({"n": 2}),
                             json.dumps({"n": 3})]) + "\n")

  assert [record["n"] for record in read_jsonl_records(ring)] == [1, 2, 3]
  assert [record["n"] for record in read_jsonl_records(ring, limit=2)] == [2, 3]
  assert read_jsonl_records(tmp_path / "missing.jsonl") == []


def test_a_truncated_last_record_does_not_consume_the_next_append(tmp_path):
  ring = tmp_path / "ring.jsonl"
  ring.write_bytes(b'{"n":1}\n{"n":')
  assert _append(ring, 2)
  assert read_jsonl_records(ring) == [{"n": 1}, {"n": 2}]


def test_an_unterminated_complete_record_is_preserved(tmp_path):
  ring = tmp_path / "ring.jsonl"
  ring.write_bytes(b'{"n":1}')
  assert _append(ring, 2)
  assert read_jsonl_records(ring) == [{"n": 1}, {"n": 2}]


def test_only_readable_objects_count_towards_the_limit(tmp_path):
  ring = tmp_path / "ring.jsonl"
  ring.write_bytes(b'{"n":1}\nnull\n{"n":2}\n[]\n')
  assert read_jsonl_records(ring, limit=2) == [{"n": 1}, {"n": 2}]


def test_invalid_bytes_do_not_stop_reads_or_trimming(tmp_path):
  ring = tmp_path / "ring.jsonl"
  ring.write_bytes(b'{"n":1}\n\xff\n{"n":2}\n')
  assert read_jsonl_records(ring) == [{"n": 1}, {"n": 2}]
  assert _append(ring, 3, high_water=3, trim_target=2)
  assert read_jsonl_records(ring) == [{"n": 2}, {"n": 3}]
