"""Provider-neutral token accounting regression tests."""

from types import SimpleNamespace

from app.usage_metrics import (
  normalize_claude_helper_usage,
  normalize_claude_usage,
  normalize_codex_usage,
  run_usage_quality,
  summarize_chat_run_tokens,
)


def _breakdown(
  *,
  input_tokens: int,
  cached_input_tokens: int,
  cache_write_input_tokens: int = 0,
  output_tokens: int,
  reasoning_output_tokens: int,
  total_tokens: int,
):
  return SimpleNamespace(
    input_tokens=input_tokens,
    cached_input_tokens=cached_input_tokens,
    cache_write_input_tokens=cache_write_input_tokens,
    output_tokens=output_tokens,
    reasoning_output_tokens=reasoning_output_tokens,
    total_tokens=total_tokens,
  )


def test_claude_input_includes_cache_reads_and_writes():
  usage = normalize_claude_usage({
    "input_tokens": 100,
    "cache_creation_input_tokens": 20,
    "cache_read_input_tokens": 30,
    "output_tokens": 40,
  }, {
    "claude-main": {
      "contextWindow": 200_000,
      "inputTokens": 150,
      "outputTokens": 40,
    },
  }, {
    "input_tokens": 40,
    "cache_creation_input_tokens": 10,
    "cache_read_input_tokens": 100,
  })

  assert usage is not None
  assert usage["input_tokens"] == 150
  assert usage["uncached_input_tokens"] == 100
  assert usage["cache_creation_input_tokens"] == 20
  assert usage["cache_read_input_tokens"] == 30
  assert usage["output_tokens"] == 40
  assert usage["total_tokens"] == 190
  assert usage["model_context_window"] == 200_000
  assert usage["latest_model_input_tokens"] == 150
  assert usage["provider_model_usage"]["claude-main"]["inputTokens"] == 150


def test_codex_thread_delta_sums_every_model_call_in_the_turn():
  # The first notification says this thread had 800 tokens before the turn:
  # first.total (1,100) - first.last (300). The final cumulative total is
  # 1,900, so this turn processed 1,100 tokens across all model calls.
  first = SimpleNamespace(
    last=_breakdown(
      input_tokens=200,
      cached_input_tokens=100,
      output_tokens=100,
      reasoning_output_tokens=50,
      total_tokens=300,
    ),
    total=_breakdown(
      input_tokens=1_000,
      cached_input_tokens=400,
      output_tokens=100,
      reasoning_output_tokens=50,
      total_tokens=1_100,
    ),
    model_context_window=200_000,
  )
  final = SimpleNamespace(
    last=_breakdown(
      input_tokens=300,
      cached_input_tokens=150,
      output_tokens=100,
      reasoning_output_tokens=50,
      total_tokens=400,
    ),
    total=_breakdown(
      input_tokens=1_700,
      cached_input_tokens=800,
      output_tokens=200,
      reasoning_output_tokens=100,
      total_tokens=1_900,
    ),
    model_context_window=200_000,
  )

  usage = normalize_codex_usage(first, final)

  assert usage is not None
  assert usage["calculation"] == "thread_delta"
  assert usage["input_tokens"] == 900
  assert usage["cache_read_input_tokens"] == 500
  assert usage["uncached_input_tokens"] == 400
  assert usage["output_tokens"] == 200
  assert usage["reasoning_output_tokens"] == 100
  assert usage["total_tokens"] == 1_100
  assert usage["model_context_window"] == 200_000
  assert run_usage_quality(usage, "completed") == "final"
  # A turn that ended before Codex completed it may have cut a call short
  # whose usage never arrived: the same delta is only a lower bound.
  assert run_usage_quality(usage, "stopped") == "partial"


def test_codex_counter_reset_uses_labelled_latest_call_fallback():
  first = {
    "last": {
      "inputTokens": 100,
      "cachedInputTokens": 50,
      "outputTokens": 20,
      "reasoningOutputTokens": 10,
      "totalTokens": 120,
    },
    "total": {
      "inputTokens": 1_000,
      "cachedInputTokens": 500,
      "outputTokens": 200,
      "reasoningOutputTokens": 100,
      "totalTokens": 1_200,
    },
  }
  final = {
    "last": {
      "inputTokens": 80,
      "cachedInputTokens": 40,
      "outputTokens": 20,
      "reasoningOutputTokens": 10,
      "totalTokens": 100,
    },
    # Lower than the inferred 1,080-token baseline: the thread counter reset.
    "total": {
      "inputTokens": 80,
      "cachedInputTokens": 40,
      "outputTokens": 20,
      "reasoningOutputTokens": 10,
      "totalTokens": 100,
    },
  }

  usage = normalize_codex_usage(first, final)

  assert usage is not None
  assert usage["calculation"] == "last_call_fallback"
  assert usage["input_tokens"] == 80
  assert run_usage_quality(usage, "completed") == "partial"
  assert usage["total_tokens"] == 100


def test_codex_partial_counter_rollback_uses_latest_call_fallback():
  first = {
    "last": {
      "inputTokens": 200,
      "cachedInputTokens": 100,
      "outputTokens": 100,
      "reasoningOutputTokens": 50,
      "totalTokens": 300,
    },
    "total": {
      "inputTokens": 1_000,
      "cachedInputTokens": 400,
      "outputTokens": 100,
      "reasoningOutputTokens": 50,
      "totalTokens": 1_100,
    },
  }
  final = {
    "last": {
      "inputTokens": 80,
      "cachedInputTokens": 40,
      "outputTokens": 20,
      "reasoningOutputTokens": 10,
      "totalTokens": 100,
    },
    # Still above the inferred 800-token baseline, but below the first
    # cumulative total. Treating this as a delta would silently report only 50
    # tokens even though the latest call alone used 100.
    "total": {
      "inputTokens": 820,
      "cachedInputTokens": 350,
      "outputTokens": 90,
      "reasoningOutputTokens": 40,
      "totalTokens": 850,
    },
  }

  usage = normalize_codex_usage(first, final)

  assert usage is not None
  assert usage["calculation"] == "last_call_fallback"
  assert usage["input_tokens"] == 80
  assert usage["total_tokens"] == 100


def test_codex_impossible_initial_total_uses_latest_call_fallback():
  first = {
    "last": {
      "inputTokens": 100,
      "cachedInputTokens": 50,
      "outputTokens": 20,
      "reasoningOutputTokens": 10,
      "totalTokens": 120,
    },
    # A cumulative total cannot be smaller than the call it contains.
    "total": {
      "inputTokens": 80,
      "cachedInputTokens": 40,
      "outputTokens": 10,
      "reasoningOutputTokens": 5,
      "totalTokens": 90,
    },
  }
  final = {
    "last": {
      "inputTokens": 60,
      "cachedInputTokens": 30,
      "outputTokens": 20,
      "reasoningOutputTokens": 10,
      "totalTokens": 80,
    },
    "total": {
      "inputTokens": 140,
      "cachedInputTokens": 70,
      "outputTokens": 30,
      "reasoningOutputTokens": 15,
      "totalTokens": 170,
    },
  }

  usage = normalize_codex_usage(first, final)

  assert usage is not None
  assert usage["calculation"] == "last_call_fallback"
  assert usage["input_tokens"] == 60
  assert usage["total_tokens"] == 80


def test_codex_impossible_final_total_uses_latest_call_fallback():
  first = {
    "last": {
      "inputTokens": 20,
      "cachedInputTokens": 10,
      "outputTokens": 10,
      "reasoningOutputTokens": 5,
      "totalTokens": 30,
    },
    "total": {
      "inputTokens": 100,
      "cachedInputTokens": 50,
      "outputTokens": 40,
      "reasoningOutputTokens": 20,
      "totalTokens": 140,
    },
  }
  final = {
    # The cumulative snapshot moved forward from the first notification, but
    # it still cannot be smaller than the latest call it claims to contain.
    "last": {
      "inputTokens": 180,
      "cachedInputTokens": 90,
      "outputTokens": 60,
      "reasoningOutputTokens": 30,
      "totalTokens": 240,
    },
    "total": {
      "inputTokens": 160,
      "cachedInputTokens": 80,
      "outputTokens": 50,
      "reasoningOutputTokens": 25,
      "totalTokens": 210,
    },
  }

  usage = normalize_codex_usage(first, final)

  assert usage is not None
  assert usage["calculation"] == "last_call_fallback"
  assert usage["input_tokens"] == 180
  assert usage["total_tokens"] == 240


def test_codex_turn_must_contain_the_latest_call_even_when_totals_increase():
  first = {"total": {"input_tokens": 1000}, "last": {"input_tokens": 100}}
  final = {"total": {"input_tokens": 1050}, "last": {"input_tokens": 200}}

  usage = normalize_codex_usage(first, final)

  assert usage["input_tokens"] == 200
  assert usage["calculation"] == "last_call_fallback"
  assert run_usage_quality(usage, "completed") == "partial"


def test_codex_inconsistent_cache_delta_falls_back_as_one_call():
  first = {
    "total": {"input_tokens": 1000, "cached_input_tokens": 800},
    "last": {"input_tokens": 100, "cached_input_tokens": 50},
  }
  final = {
    "total": {"input_tokens": 1300, "cached_input_tokens": 820},
    "last": {"input_tokens": 300, "cached_input_tokens": 120},
  }

  usage = normalize_codex_usage(first, final)

  assert usage["calculation"] == "last_call_fallback"
  assert usage["input_tokens"] == 300
  assert usage["cache_read_input_tokens"] == 120
  assert usage["uncached_input_tokens"] == 180


def test_codex_cost_usd_prices_known_models():
  from app.usage_metrics import codex_cost_usd

  # gpt-5.6-sol: $5 uncached / $0.50 cached-read / $30 output per 1M tokens.
  metrics = {
    "uncached_input_tokens": 200_000,
    "cache_read_input_tokens": 800_000,
    "output_tokens": 100_000,
  }
  # (200000*5 + 800000*0.5 + 100000*30) / 1e6 = 4.4
  assert codex_cost_usd("gpt-5.6-sol", metrics) == 4.4

  # Each column priced in isolation, 1M tokens each.
  assert codex_cost_usd(
    "gpt-5.6-terra", {"uncached_input_tokens": 1_000_000}
  ) == 2.5
  assert codex_cost_usd(
    "gpt-5.6-sol", {"cache_read_input_tokens": 1_000_000}
  ) == 0.5
  assert codex_cost_usd(
    "gpt-5.6-luna", {"output_tokens": 1_000_000}
  ) == 6.0
  assert codex_cost_usd(
    "gpt-5.4-mini", {"uncached_input_tokens": 1_000_000}
  ) == 0.75


def test_codex_cache_writes_are_normalized_and_priced():
  from app.usage_metrics import codex_cost_usd

  usage = SimpleNamespace(
    last=_breakdown(
      input_tokens=1_000,
      cached_input_tokens=100,
      cache_write_input_tokens=600,
      output_tokens=50,
      reasoning_output_tokens=20,
      total_tokens=1_050,
    ),
    total=_breakdown(
      input_tokens=1_000,
      cached_input_tokens=100,
      cache_write_input_tokens=600,
      output_tokens=50,
      reasoning_output_tokens=20,
      total_tokens=1_050,
    ),
    model_context_window=1_050_000,
  )
  metrics = normalize_codex_usage(usage, usage, [usage.last])
  assert metrics["uncached_input_tokens"] == 300
  assert metrics["cache_read_input_tokens"] == 100
  assert metrics["cache_creation_input_tokens"] == 600

  # Sol cache writes cost 1.25 × its $5/M uncached-input rate.
  assert codex_cost_usd("gpt-5.6-sol", {
    "cache_creation_input_tokens": 1_000_000,
  }) == 6.25


def test_codex_long_context_is_priced_per_model_call():
  from app.usage_metrics import codex_cost_usd

  long_call = {
    "input_tokens": 300_000,
    "cached_input_tokens": 0,
    "cache_write_input_tokens": 0,
    "output_tokens": 100_000,
  }
  # Sol's full >272K request: input 2× ($10/M), output 1.5× ($45/M).
  assert codex_cost_usd("gpt-5.6-sol", {
    "model_calls": [long_call],
  }) == 7.5

  # Two ordinary calls must not be mistaken for one 400K-token request.
  ordinary_call = {
    "input_tokens": 200_000,
    "cached_input_tokens": 0,
    "cache_write_input_tokens": 0,
    "output_tokens": 0,
  }
  assert codex_cost_usd("gpt-5.6-sol", {
    "model_calls": [ordinary_call, ordinary_call],
  }) == 2.0


def test_codex_cost_usd_none_for_unpriced_or_missing():
  from app.usage_metrics import codex_cost_usd

  metrics = {"uncached_input_tokens": 1_000_000}
  # Unpriced model (e.g. the codex-spark tier is absent) is left uncharged,
  # never guessed — same as the pre-existing cost_usd=None behavior.
  assert codex_cost_usd("gpt-5.3-codex-spark", metrics) is None
  assert codex_cost_usd(None, metrics) is None
  assert codex_cost_usd("gpt-5.6-sol", None) is None
  assert codex_cost_usd("gpt-5.6-sol", {}) is None


def test_codex_cost_usd_flows_from_normalized_usage():
  # End-to-end: real normalize_codex_usage output feeds the pricer, proving the
  # field names line up (uncached_input_tokens / cache_read_input_tokens /
  # output_tokens) rather than only testing a hand-built dict.
  from app.usage_metrics import codex_cost_usd, normalize_codex_usage

  usage = SimpleNamespace(
    last=_breakdown(
      input_tokens=1_000, cached_input_tokens=0,
      output_tokens=500, reasoning_output_tokens=200, total_tokens=1_500,
    ),
    total=_breakdown(
      input_tokens=1_000, cached_input_tokens=0,
      output_tokens=500, reasoning_output_tokens=200, total_tokens=1_500,
    ),
    model_context_window=200_000,
  )
  metrics = normalize_codex_usage(usage, usage)
  assert metrics["uncached_input_tokens"] == 1_000
  assert metrics["cache_read_input_tokens"] == 0
  assert metrics["output_tokens"] == 500
  # gpt-5.6-terra: 1000 uncached * $2.50 + 500 output * $15, per 1M = 0.01.
  assert codex_cost_usd("gpt-5.6-terra", metrics) == round(
    (1_000 * 2.5 + 500 * 15.0) / 1_000_000, 6
  )


# ------------------------------------------------------- hosted Claude helpers


def _call(input_tokens, output_tokens, cache_read=0, cache_write=0):
  return {
    "input_tokens": input_tokens, "output_tokens": output_tokens,
    "cache_read_input_tokens": cache_read,
    "cache_creation_input_tokens": cache_write,
  }


def test_helper_usage_sums_every_model_call_of_the_turn():
  """A hosted helper's task total is only its last call; the turn's own
  per-call usage is summed instead, keeping Claude's input/cache split."""
  usage = normalize_claude_helper_usage(
    [_call(10, 5, cache_read=1_000, cache_write=200), _call(20, 7, cache_read=1_200)],
    duration_ms=4_000,
  )
  assert (usage["scope"], usage["calculation"]) == ("helper_turn", "helper_call_sum")
  assert usage["uncached_input_tokens"] == 30
  assert usage["cache_read_input_tokens"] == 2_200
  assert usage["cache_creation_input_tokens"] == 200
  assert usage["input_tokens"] == 2_430
  assert usage["output_tokens"] == 12
  assert usage["total_tokens"] == 2_442
  # Context occupancy is the latest call's input, never the sum.
  assert usage["latest_model_input_tokens"] == 1_220
  assert usage["duration_ms"] == 4_000
  # Output counts can be relayed before a call finishes: never final.
  assert run_usage_quality(usage, "completed") == "partial"


def test_helper_without_model_calls_has_no_usage():
  assert normalize_claude_helper_usage([], duration_ms=1) is None


def test_usage_quality_labels_new_and_older_shapes_honestly():
  claude = normalize_claude_usage({"input_tokens": 1, "output_tokens": 1})
  assert run_usage_quality(claude, "completed") == "final"
  # A stopped or failed turn may have cut its last call short, whatever the
  # provider: its aggregate is only a lower bound.
  for status in ("stopped", "failed", "interrupted"):
    assert run_usage_quality(claude, status) == "partial"
    assert run_usage_quality({"calculation": "thread_delta"}, status) == "partial"
  assert run_usage_quality({"calculation": "thread_delta"}, "completed") == "final"
  # Codex's counter-reset fallback is the latest call only: a lower bound.
  assert run_usage_quality({"calculation": "last_call_fallback"}, "completed") == "partial"
  # The older hosted-helper shape (a task total) and unrecognized shapes.
  assert run_usage_quality({"total_tokens": 9, "duration_ms": 1}, "completed") == "unknown"
  assert run_usage_quality({}, "completed") == "unknown"
  assert run_usage_quality("legacy", "completed") == "unknown"
  assert run_usage_quality(None, "running") == "missing"


def _run(usage, status="completed", **counts):
  from app.usage_metrics import CHAT_TOKEN_FIELDS
  return SimpleNamespace(
    **{field: counts.get(field) for field in CHAT_TOKEN_FIELDS},
    usage_json=usage, status=status,
  )


def test_summary_adds_final_and_partial_runs_but_never_unknown_ones():
  final = _run({"calculation": "thread_delta"}, input_tokens=100,
               cache_read_input_tokens=80, output_tokens=10, total_tokens=110)
  partial = _run({"calculation": "thread_delta"}, "stopped", total_tokens=7)
  old_helper = _run({"total_tokens": 500, "duration_ms": 1}, total_tokens=500)
  missing = _run(None, "running")

  only_final = summarize_chat_run_tokens([final])
  # Cached input is inside input_tokens; it is never added a second time.
  assert only_final["totals"]["input_tokens"] == 100
  assert only_final["coverage"]["runs_by_quality"]["final"] == 1

  mixed = summarize_chat_run_tokens([final, partial, old_helper, missing])
  assert mixed["coverage"]["runs"] == 4
  assert mixed["coverage"]["runs_with_usage"] == 3
  assert mixed["coverage"]["runs_by_quality"] == {
    "final": 1, "partial": 1, "unknown": 1, "missing": 1,
  }
  # The old helper's task total is not this run's usage: never summed.
  assert mixed["totals"]["total_tokens"] == 117

  alone = summarize_chat_run_tokens([old_helper])
  assert alone["coverage"]["runs_by_quality"]["unknown"] == 1
  assert alone["totals"]["total_tokens"] is None
  empty = summarize_chat_run_tokens([])
  assert empty["totals"]["total_tokens"] is None
  assert set(empty["coverage"]["runs_by_quality"].values()) == {0}
