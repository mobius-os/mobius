"""Tests for the model registry (providers.list_models) — the picker's
source of truth for which models each provider offers.

Two gaps this guards:

- The Claude /v1/models fetch must refresh an EXPIRED OAuth access token
  instead of 401ing. Before the fix, `_fetch_claude_models` read
  `accessToken` verbatim and never checked `expiresAt`, so once the CLI's
  token expired every call 401'd and the picker silently fell back to the
  static KNOWN_MODELS list forever. We now refresh via the refresh-token
  grant and write the result back.

- The KNOWN_MODELS fallback (served whenever the live fetch fails) must
  list the current model ids so a fresh container with no working live
  fetch still offers today's models, not a stale snapshot.
"""

import asyncio
import json
import stat
import time
from types import SimpleNamespace

import httpx
import pytest

from app import providers


# --- KNOWN_MODELS fallback is current ---------------------------------


def test_known_models_fallback_lists_current_claude_and_codex():
  """The static fallback (used on any live-fetch failure) must include each
  current canonical model id, so a container that can't reach the live
  endpoint still offers today's models — not a stale snapshot.

  These assert PRESENCE of the known-current ids rather than freezing an
  exact list: the registry is meant to grow (new provider IDs get appended
  as Anthropic ships them), and an exact-match would force a test edit on
  every additive bump. But a missing or renamed CANONICAL id (e.g. a typo'd
  Opus suffix or a dropped default) is a real regression the prefix-only
  checks would have waved through, so each current id is named explicitly."""
  claude = providers.KNOWN_MODELS["claude"]
  codex = providers.KNOWN_MODELS["codex"]
  # Current Claude family — each canonical id must be present by name. The
  # dated Haiku/Sonnet/Opus ids are the literal entries in KNOWN_MODELS;
  # asserting them by name catches a wrong date suffix that a startswith
  # check would miss.
  for model_id in (
    "claude-fable-5-1",
    "claude-fable-5",
    "claude-opus-5-6",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-opus-4-5-20251101",
    "claude-sonnet-4-6",
    "claude-sonnet-4-5-20250929",
    "claude-haiku-4-5-20251001",
  ):
    assert model_id in claude, f"{model_id} missing from KNOWN_MODELS[claude]"
  assert claude[:6] == [
    "claude-fable-5-1",
    "claude-fable-5",
    "claude-opus-5-6",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5",
  ]
  # Current Codex family — each canonical id present by name.
  for model_id in (
    "gpt-6.2-sol",
    "gpt-6.1-terra",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.3-codex-spark",
  ):
    assert model_id in codex, f"{model_id} missing from KNOWN_MODELS[codex]"
  assert codex[0] == providers.DEFAULT_MODELS["codex"]
  # A default outside the offline list would not resolve before the first read.
  for defaults in (providers.DEFAULT_MODELS, providers.DEFAULT_BACKGROUND_MODELS):
    assert defaults["claude"] in claude and defaults["codex"] in codex


def _list_codex(monkeypatch, *model_ids):
  monkeypatch.setitem(
    providers._model_registry_cache, "codex",
    (time.monotonic(), [{"id": model_id} for model_id in model_ids]),
  )


def test_retired_default_moves_to_the_newest_model_of_its_family(monkeypatch):
  monkeypatch.setitem(providers.DEFAULT_MODELS, "codex", "gpt-5.6-sol")
  monkeypatch.setitem(providers.DEFAULT_BACKGROUND_MODELS, "codex", "gpt-5.6-terra")
  _list_codex(
    monkeypatch, "gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.1-sol",
  )
  assert providers.default_model("codex") == "gpt-6.2-sol"
  assert providers.default_model("codex", background=True) == "gpt-6.1-terra"


def test_default_model_stays_put_when_listed_unknown_or_without_a_family(monkeypatch):
  monkeypatch.setitem(providers.DEFAULT_MODELS, "codex", "gpt-5.6-sol")
  _list_codex(monkeypatch, "gpt-6.2-sol", "gpt-5.6-sol")
  assert providers.default_model("codex") == "gpt-5.6-sol"
  # Never a different family: the run fails and says why.
  _list_codex(monkeypatch, "gpt-6.3-astra", "gpt-6-luna")
  assert providers.default_model("codex") == "gpt-5.6-sol"
  monkeypatch.delitem(providers._model_registry_cache, "codex")
  assert providers.default_model("codex") == "gpt-5.6-sol"


def test_saved_background_default_follows_a_retirement_and_a_real_pick_does_not(
  tmp_path, monkeypatch,
):
  from app.background_agents import resolve_background_agents

  def saved(model):
    providers.write_agent_settings(str(tmp_path), {"background_agents": {"providers": [
      {"provider": "codex", "model": model, "effort": "high", "enabled": True},
    ]}})
    shown = providers.background_agent_settings(str(tmp_path), "codex")["providers"]
    run = resolve_background_agents(str(tmp_path))["primary"]["model"]
    assert next(row for row in shown if row["provider"] == "codex")["model"] == run
    return run

  # Settings saved this one itself when Codex was connected.
  monkeypatch.delitem(providers._model_registry_cache, "codex", raising=False)
  assert saved("gpt-5.6-terra") == providers.DEFAULT_BACKGROUND_MODELS["codex"]
  _list_codex(monkeypatch, "gpt-7-terra", "gpt-6.3-astra")
  assert saved("gpt-5.6-terra") == "gpt-7-terra"
  assert saved(providers.DEFAULT_BACKGROUND_MODELS["codex"]) == "gpt-7-terra"
  assert saved("gpt-6-sol") == "gpt-6-sol"
  _list_codex(monkeypatch, "gpt-7-terra", "gpt-5.6-terra")
  assert saved("gpt-5.6-terra") == "gpt-5.6-terra"


def test_default_model_visibility_is_curated_until_owner_saves_preferences():
  hidden = set(providers.hidden_model_ids(None))
  for model_id in (
    "claude-fable-5-1",
    "claude-fable-5",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-opus-4-8",
    "claude-sonnet-4-6",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
  ):
    assert model_id not in hidden
  assert "claude-opus-4-7" in hidden
  assert "gpt-5.4" in hidden
  assert providers.hidden_model_ids({"hidden_ids": []}) == []


def test_adding_a_model_to_the_offline_fallback_never_hides_it(monkeypatch):
  """A live-only model is visible, so listing it in the fallback must not
  flip it to hidden; only the curated older models start hidden."""
  monkeypatch.setitem(
    providers.KNOWN_MODELS, "claude",
    ["claude-future-9", *providers.KNOWN_MODELS["claude"]],
  )
  hidden = providers.hidden_model_ids(None)
  assert "claude-future-9" not in hidden
  assert set(hidden) == set().union(*providers.DEFAULT_HIDDEN_MODELS.values())


@pytest.mark.asyncio
async def test_mobius_switch_filters_picker_and_default_without_hiding_other_models(
  tmp_path, monkeypatch,
):
  data_dir = str(tmp_path)
  assert providers.mobius_models_enabled(data_dir)
  async def no_registry_refresh(*_args, **_kwargs):
    return None

  monkeypatch.setattr(providers, "refresh_app_model_providers", no_registry_refresh)
  providers.invalidate_model_cache()
  try:
    for provider_id in providers.PROVIDERS:
      providers._model_registry_cache[provider_id] = (
        time.monotonic(), providers._fallback_models(provider_id),
      )
    before = await providers.list_models(data_dir)
    assert "mobius" in before
    assert "claude" in before and "codex" in before
    assert providers.update_agent_settings(
      data_dir, lambda settings: {**settings, "mobius_models_enabled": False},
    )
    assert not providers.mobius_models_enabled(data_dir)
    after = await providers.list_models(data_dir)
    assert "mobius" not in after
    assert "claude" in after and "codex" in after
    assert providers.PROVIDERS["mobius"].check_auth(data_dir) == (
      "Möbius models are turned off in Settings."
    )
    assert providers.resolve_default_provider(data_dir, "mobius") != "mobius"
  finally:
    providers.invalidate_model_cache()


def test_fallback_models_shape_matches_registry_entries():
  """`_fallback_models` returns the same {id,label,provider,available}
  shape the live path produces, so the picker renders identically whether
  the data came live or from the fallback."""
  entries = providers._fallback_models("claude")
  assert entries, "fallback must be non-empty for a known provider"
  for e in entries:
    # effort_levels is optional capability metadata, present only for models
    # whose scale differs from the provider default.
    assert set(e) - {"effort_levels"} == {
      "id", "label", "provider", "available", "context_window",
    }
    assert e["provider"] == "claude"
    assert e["available"] is True
  ids = [e["id"] for e in entries]
  assert ids == providers.KNOWN_MODELS["claude"], "order preserved"


def test_live_catalog_is_authoritative_when_discovery_succeeds():
  """Provider newest-first order and membership reach pickers unchanged."""
  entries = providers._live_model_entries("claude", [
    {"id": "claude-future-6", "label": "Claude Future 6"},
    {"id": "claude-fable-5-1", "label": "Claude Fable 5.1"},
  ])
  ids = [entry["id"] for entry in entries]

  assert ids == ["claude-future-6", "claude-fable-5-1"]


def test_model_specific_effort_levels_are_registry_metadata(monkeypatch):
  """A future model can declare a different effort scale in one backend map;
  pickers receive it without model-id conditionals in the frontend."""
  monkeypatch.setitem(
    providers.MODEL_EFFORT_LEVELS,
    "claude-opus-4-8",
    ["low", "medium", "high", "max"],
  )
  entry = next(
    row for row in providers._fallback_models("claude")
    if row["id"] == "claude-opus-4-8"
  )
  assert entry["effort_levels"] == ["low", "medium", "high", "max"]


def test_models_without_effort_publish_an_explicit_empty_scale():
  # Anthropic rejects the effort parameter on these models, so the offline
  # registry must say "no effort" rather than fall back to the full scale.
  by_id = {row["id"]: row for row in providers._fallback_models("claude")}
  for model_id in ("claude-haiku-4-5-20251001", "claude-sonnet-4-5-20250929"):
    assert by_id[model_id]["effort_levels"] == []
  assert "effort_levels" not in by_id["claude-opus-4-8"]


@pytest.mark.asyncio
async def test_effort_support_uses_claude_cache_without_turn_time_discovery(monkeypatch):
  """A known Claude entry wins without fetching any provider catalog."""
  monkeypatch.setitem(
    providers._model_registry_cache, "claude", (time.monotonic(), [
      {"id": "claude-live-no-effort", "effort_levels": []},
      {"id": "claude-live-default"},
      {"id": "claude-haiku-4-5-20251001", "effort_levels": ["low", "high"]},
    ]),
  )
  monkeypatch.setitem(providers._model_registry_cache, "app-provider", (
    time.monotonic(), [{"id": "claude-unlisted", "effort_levels": []}],
  ))
  monkeypatch.setattr(providers, "list_models", lambda *_a, **_kw: pytest.fail(
    "a Claude turn must not refresh provider catalogs"
  ))

  assert await providers.model_supports_effort("/data", "claude-live-no-effort") is False
  assert await providers.model_supports_effort("/data", "claude-live-default") is True
  # The live entry outranks the static fallback row for the same model.
  assert await providers.model_supports_effort("/data", "claude-haiku-4-5-20251001") is True
  # Other providers cannot decide a Claude model's capability by ID collision.
  assert await providers.model_supports_effort("/data", "claude-unlisted") is True
  assert await providers.model_supports_effort("/data", "claude-sonnet-4-5-20250929") is False
  assert await providers.model_supports_effort("/data", None) is True


def _only_claude_discovery(monkeypatch, calls, answer):
  async def claude_models(_data_dir):
    calls.append("claude")
    return answer

  async def other_models(_data_dir):
    pytest.fail("a Claude turn must not fetch another provider")

  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", claude_models)
  monkeypatch.setattr(providers.PROVIDERS["codex"], "fetch_models", other_models)
  monkeypatch.setattr(providers, "sync_app_model_providers", lambda *_a, **_kw: pytest.fail(
    "a Claude turn must not sync app providers"
  ))
  monkeypatch.setattr(providers, "list_models", lambda *_a, **_kw: pytest.fail(
    "a Claude turn must not list all providers"
  ))


@pytest.mark.asyncio
async def test_effort_support_fetches_only_claude_when_cache_is_cold(
  monkeypatch, tmp_path,
):
  monkeypatch.setattr(providers, "_model_registry_cache", {})
  calls = []
  _only_claude_discovery(
    monkeypatch, calls, [{"id": "claude-live-no-effort", "effort_levels": []}],
  )
  data_dir = str(tmp_path)
  assert await providers.model_supports_effort(data_dir, "claude-live-no-effort") is False
  assert await providers.model_supports_effort(data_dir, "claude-live-no-effort") is False
  assert calls == ["claude"]
  assert await providers.model_supports_effort(data_dir, "claude-haiku-4-5-20251001") is False
  assert await providers.model_supports_effort(data_dir, "claude-opus-4-8") is True


@pytest.mark.asyncio
async def test_effort_support_waits_for_fresh_claude_capability_at_execution(
  monkeypatch, tmp_path,
):
  """A stale picker row cannot make execution send rejected saved effort."""
  monkeypatch.setattr(providers, "_model_registry_cache", {})
  monkeypatch.setattr(providers, "_model_refresh_tasks", {})
  monkeypatch.setitem(providers._model_registry_cache, "claude", (
    time.monotonic() - 10_000,
    [{"id": "claude-live-no-effort", "effort_levels": ["low"]}],
  ))
  calls = []
  _only_claude_discovery(
    monkeypatch, calls, [{"id": "claude-live-no-effort", "effort_levels": []}],
  )
  data_dir = str(tmp_path)
  assert await providers.model_supports_effort(data_dir, "claude-live-no-effort") is False
  assert calls == ["claude"]


@pytest.mark.asyncio
async def test_expired_model_list_is_served_without_waiting_while_one_refresh_runs(
  monkeypatch, tmp_path,
):
  """Stale-while-revalidate: callers of an expired catalog never wait on the
  ~1 s discovery subprocess, and concurrent callers start one refresh."""
  monkeypatch.setattr(providers, "_model_registry_cache", {})
  monkeypatch.setattr(providers, "_model_refresh_tasks", {})
  monkeypatch.setattr(providers, "sync_app_model_providers", lambda *_a, **_kw: None)
  monkeypatch.setattr(providers, "provider_selectable", lambda _d, pid: pid == "codex")
  stale = [{"id": "gpt-old", "label": "Old"}]
  monkeypatch.setitem(
    providers._model_registry_cache, "codex", (time.monotonic() - 10_000, stale),
  )
  release = asyncio.Event()
  calls = []

  async def slow_codex_models(_data_dir):
    calls.append("codex")
    await release.wait()
    return [{"id": "gpt-new", "label": "New"}]

  monkeypatch.setattr(providers.PROVIDERS["codex"], "fetch_models", slow_codex_models)
  data_dir = str(tmp_path)

  first, second = await asyncio.wait_for(asyncio.gather(
    providers.list_models(data_dir), providers.list_models(data_dir),
  ), timeout=1.0)
  assert first["codex"] == stale and second["codex"] == stale
  await asyncio.sleep(0)
  assert calls == ["codex"]

  release.set()
  await providers._model_refresh_tasks["codex"]
  fresh = await providers.list_models(data_dir)
  assert [row["id"] for row in fresh["codex"]] == ["gpt-new"]
  assert calls == ["codex"]


@pytest.mark.asyncio
async def test_model_list_with_no_catalog_waits_for_discovery(monkeypatch, tmp_path):
  monkeypatch.setattr(providers, "_model_registry_cache", {})
  monkeypatch.setattr(providers, "_model_refresh_tasks", {})
  monkeypatch.setattr(providers, "sync_app_model_providers", lambda *_a, **_kw: None)
  monkeypatch.setattr(providers, "provider_selectable", lambda _d, pid: pid == "codex")

  async def codex_models(_data_dir):
    return [{"id": "gpt-new", "label": "New"}]

  monkeypatch.setattr(providers.PROVIDERS["codex"], "fetch_models", codex_models)
  result = await providers.list_models(str(tmp_path))
  assert [row["id"] for row in result["codex"]] == ["gpt-new"]
  assert providers._model_refresh_tasks == {}


@pytest.mark.asyncio
async def test_failed_background_refresh_keeps_the_live_catalog_and_retries_sooner(
  monkeypatch, tmp_path,
):
  """A refresh failure must not downgrade a live catalog to KNOWN_MODELS for
  a full TTL; the live rows stay and the next refresh comes sooner."""
  monkeypatch.setattr(providers, "_model_registry_cache", {})
  monkeypatch.setattr(providers, "_model_refresh_tasks", {})
  monkeypatch.setattr(providers, "sync_app_model_providers", lambda *_a, **_kw: None)
  monkeypatch.setattr(providers, "provider_selectable", lambda _d, pid: pid == "codex")
  live = [{"id": "gpt-live", "label": "Live"}]
  monkeypatch.setitem(
    providers._model_registry_cache, "codex", (time.monotonic() - 10_000, live),
  )

  async def failing_codex_models(_data_dir):
    raise RuntimeError("discovery down")

  monkeypatch.setattr(providers.PROVIDERS["codex"], "fetch_models", failing_codex_models)
  data_dir = str(tmp_path)
  assert (await providers.list_models(data_dir))["codex"] == live
  await asyncio.gather(
    providers._model_refresh_tasks["codex"], return_exceptions=True,
  )

  stamped_at, entries = providers._model_registry_cache["codex"]
  assert entries == live
  remaining = providers._MODEL_CACHE_TTL_SECONDS - (time.monotonic() - stamped_at)
  assert 0 < remaining <= providers._MODEL_REFRESH_RETRY_SECONDS
  assert (await providers.list_models(data_dir))["codex"] == live


@pytest.mark.asyncio
async def test_cold_refresh_failure_still_serves_known_models(monkeypatch, tmp_path):
  monkeypatch.setattr(providers, "_model_registry_cache", {})

  async def failing_codex_models(_data_dir):
    raise RuntimeError("discovery down")

  monkeypatch.setattr(providers.PROVIDERS["codex"], "fetch_models", failing_codex_models)
  _, entries = await providers._fetch_model_entries(str(tmp_path), "codex")
  assert entries == providers._fallback_models("codex")
  assert providers._fresh_model_entries("codex") == entries


@pytest.mark.asyncio
async def test_refresh_task_on_a_closed_loop_does_not_block_new_refreshes(
  monkeypatch, tmp_path,
):
  """A task whose loop closed never reports done(); refreshes must resume."""
  monkeypatch.setattr(providers, "_model_registry_cache", {})
  dead_loop = asyncio.new_event_loop()
  dead_loop.close()
  orphan = SimpleNamespace(done=lambda: False, get_loop=lambda: dead_loop)
  monkeypatch.setattr(providers, "_model_refresh_tasks", {"codex": orphan})
  stale = [{"id": "gpt-old", "label": "Old"}]
  monkeypatch.setitem(
    providers._model_registry_cache, "codex", (time.monotonic() - 10_000, stale),
  )

  async def codex_models(_data_dir):
    return [{"id": "gpt-new", "label": "New"}]

  monkeypatch.setattr(providers.PROVIDERS["codex"], "fetch_models", codex_models)
  assert providers._served_model_entries(str(tmp_path), "codex") == stale
  refresh = providers._model_refresh_tasks["codex"]
  assert refresh is not orphan
  await refresh
  assert [row["id"] for row in providers._model_registry_cache["codex"][1]] == ["gpt-new"]


def _expired_claude_catalog(monkeypatch, entries):
  monkeypatch.setattr(providers, "_model_registry_cache", {})
  monkeypatch.setattr(providers, "_model_refresh_tasks", {})
  # A lock that waited under another test's event loop stays bound to it.
  monkeypatch.setitem(providers._model_registry_locks, "claude", asyncio.Lock())
  monkeypatch.setitem(
    providers._model_registry_cache, "claude", (time.monotonic() - 10_000, entries),
  )


@pytest.mark.asyncio
async def test_turn_prefetch_overlaps_the_effort_check_refresh_with_setup(
  monkeypatch, tmp_path,
):
  """A turn admitted with an expired catalog starts the one refresh at once;
  the pre-spawn effort check then waits for that refresh instead of starting
  its own after the turn's setup, and still answers from the new catalog."""
  _expired_claude_catalog(
    monkeypatch, [{"id": "claude-live-no-effort", "effort_levels": ["low"]}],
  )
  release = asyncio.Event()
  calls = []

  async def slow_claude_models(_data_dir):
    calls.append("claude")
    await release.wait()
    return [{"id": "claude-live-no-effort", "effort_levels": []}]

  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", slow_claude_models)
  data_dir = str(tmp_path)

  providers.prefetch_model_catalog(data_dir, "claude")
  providers.prefetch_model_catalog(data_dir, "claude")
  await asyncio.sleep(0)
  assert calls == ["claude"], "admission starts exactly one refresh"

  check = asyncio.create_task(
    providers.model_supports_effort(data_dir, "claude-live-no-effort"),
  )
  await asyncio.sleep(0.01)
  assert not check.done(), "an expired catalog never answers the check"
  release.set()
  assert await asyncio.wait_for(check, timeout=1) is False
  assert calls == ["claude"]
  await asyncio.sleep(0)
  assert providers._model_refresh_tasks == {}

  # Fresh now: a later admission starts nothing.
  providers.prefetch_model_catalog(data_dir, "claude")
  assert providers._model_refresh_tasks == {}
  assert calls == ["claude"]


@pytest.mark.asyncio
async def test_turn_prefetch_skips_app_providers_and_unknown_ids(monkeypatch, tmp_path):
  monkeypatch.setattr(providers, "_model_registry_cache", {})
  monkeypatch.setattr(providers, "_model_refresh_tasks", {})
  app_provider = object.__new__(providers.AppModelProvider)
  monkeypatch.setitem(providers.PROVIDERS, "app-test-models", app_provider)
  monkeypatch.setitem(providers._model_registry_locks, "app-test-models", asyncio.Lock())

  providers.prefetch_model_catalog(str(tmp_path), "app-test-models")
  providers.prefetch_model_catalog(str(tmp_path), None)
  providers.prefetch_model_catalog(str(tmp_path), "not-installed")
  assert providers._model_refresh_tasks == {}


@pytest.mark.asyncio
async def test_cancelled_turn_prefetch_leaves_the_effort_check_to_refresh(
  monkeypatch, tmp_path, caplog,
):
  """A refresh cancelled mid-flight writes nothing; the check refreshes itself
  exactly as it did without the prefetch, and nothing logs a failure."""
  _expired_claude_catalog(
    monkeypatch, [{"id": "claude-live-no-effort", "effort_levels": ["low"]}],
  )
  calls = []
  started = asyncio.Event()

  async def claude_models(_data_dir):
    calls.append("claude")
    if len(calls) == 1:
      started.set()
      await asyncio.Event().wait()
    return [{"id": "claude-live-no-effort", "effort_levels": []}]

  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", claude_models)
  data_dir = str(tmp_path)
  providers.prefetch_model_catalog(data_dir, "claude")
  await started.wait()
  refresh = providers._model_refresh_tasks["claude"]
  refresh.cancel()
  await asyncio.gather(refresh, return_exceptions=True)

  with caplog.at_level("WARNING", logger=providers._model_registry_log.name):
    assert await providers.model_supports_effort(data_dir, "claude-live-no-effort") is False
  assert calls == ["claude", "claude"]
  assert providers._model_refresh_tasks == {}
  assert "refresh failed" not in caplog.text


@pytest.mark.asyncio
async def test_failed_turn_prefetch_gives_the_check_the_same_answer(monkeypatch, tmp_path):
  """A failed prefetch records nothing; the check's own refresh fails too and
  keeps the last live catalog for the retry interval, as it did without it."""
  live = [{"id": "claude-live-no-effort", "effort_levels": []}]
  _expired_claude_catalog(monkeypatch, live)
  calls = []

  async def failing_claude_models(_data_dir):
    calls.append("claude")
    raise RuntimeError("models endpoint down")

  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", failing_claude_models)
  data_dir = str(tmp_path)
  providers.prefetch_model_catalog(data_dir, "claude")
  refresh = providers._model_refresh_tasks["claude"]
  await asyncio.gather(refresh, return_exceptions=True)
  assert providers._fresh_model_entries("claude") is None
  assert await providers.model_supports_effort(data_dir, "claude-live-no-effort") is False
  assert calls == ["claude", "claude"]
  assert providers._model_registry_cache["claude"][1] == live
  assert providers._fresh_model_entries("claude") == live


@pytest.mark.asyncio
@pytest.mark.parametrize("cold", [False, True])
async def test_check_recovers_when_discovery_clears_after_a_failed_prefetch(
  monkeypatch, tmp_path, cold,
):
  """Discovery fails at admission but recovers before spawn: the check asks
  again and answers from the live list, not the kept or built-in fallback."""
  _expired_claude_catalog(
    monkeypatch, [{"id": "claude-live-no-effort", "effort_levels": ["low"]}],
  )
  if cold:
    providers._model_registry_cache.clear()
  calls = []

  async def flaky_claude_models(_data_dir):
    calls.append("claude")
    if len(calls) == 1:
      raise RuntimeError("models endpoint down")
    return [{"id": "claude-live-no-effort", "effort_levels": []}]

  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", flaky_claude_models)
  data_dir = str(tmp_path)
  providers.prefetch_model_catalog(data_dir, "claude")
  refresh = providers._model_refresh_tasks["claude"]
  await asyncio.gather(refresh, return_exceptions=True)
  assert await providers.model_supports_effort(data_dir, "claude-live-no-effort") is False
  assert calls == ["claude", "claude"]
  assert [row["id"] for row in providers._fresh_model_entries("claude")] == [
    "claude-live-no-effort",
  ]


@pytest.mark.asyncio
@pytest.mark.parametrize("cold", [False, True])
async def test_check_waiting_on_a_failing_prefetch_makes_no_second_request(
  monkeypatch, tmp_path, cold,
):
  """The check is already waiting when the admission request fails: it takes
  that failure as its own (one discovery wait, as without the prefetch) and
  records the same fallback, instead of starting a second full request."""
  live = [{"id": "claude-live-no-effort", "effort_levels": []}]
  _expired_claude_catalog(monkeypatch, live)
  if cold:
    providers._model_registry_cache.clear()
  release = asyncio.Event()
  calls = []

  async def failing_claude_models(_data_dir):
    calls.append("claude")
    await release.wait()
    raise RuntimeError("models endpoint timed out")

  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", failing_claude_models)
  data_dir = str(tmp_path)
  providers.prefetch_model_catalog(data_dir, "claude")
  check = asyncio.create_task(
    providers.model_supports_effort(data_dir, "claude-live-no-effort"),
  )
  await asyncio.sleep(0.01)
  assert not check.done()
  release.set()
  answer = await asyncio.wait_for(check, timeout=1)
  assert calls == ["claude"]
  if cold:
    assert answer is True  # unknown to the built-in list, as on base
    assert providers._fresh_model_entries("claude") == providers._fallback_models("claude")
  else:
    assert answer is False
    stamp, entries = providers._model_registry_cache["claude"]
    assert entries == live
    # Kept for the retry interval only, exactly as the check's own failure.
    assert time.monotonic() - stamp > (
      providers._MODEL_CACHE_TTL_SECONDS - providers._MODEL_REFRESH_RETRY_SECONDS - 1
    )


@pytest.mark.asyncio
async def test_check_waiting_on_a_cancelled_prefetch_refreshes_itself(
  monkeypatch, tmp_path,
):
  """A prefetch cancelled while the check waits on it is not an answer: the
  check makes its own request."""
  _expired_claude_catalog(
    monkeypatch, [{"id": "claude-live-no-effort", "effort_levels": ["low"]}],
  )
  calls = []
  started = asyncio.Event()

  async def claude_models(_data_dir):
    calls.append("claude")
    if len(calls) == 1:
      started.set()
      await asyncio.Event().wait()
    return [{"id": "claude-live-no-effort", "effort_levels": []}]

  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", claude_models)
  data_dir = str(tmp_path)
  providers.prefetch_model_catalog(data_dir, "claude")
  await started.wait()
  check = asyncio.create_task(
    providers.model_supports_effort(data_dir, "claude-live-no-effort"),
  )
  await asyncio.sleep(0.01)
  providers._model_refresh_tasks["claude"].cancel()
  assert await asyncio.wait_for(check, timeout=1) is False
  assert calls == ["claude", "claude"]


@pytest.mark.asyncio
async def test_check_waiting_on_a_failing_prefetch_asks_again_after_sign_in_change(
  monkeypatch, tmp_path,
):
  """A sign-in change dropped the catalog while the check waited: the old
  sign-in's failure is not recorded; the check asks under the new one."""
  _expired_claude_catalog(
    monkeypatch, [{"id": "claude-live-no-effort", "effort_levels": ["low"]}],
  )
  release = asyncio.Event()
  calls = []

  async def claude_models(_data_dir):
    calls.append("claude")
    if len(calls) == 1:
      await release.wait()
      raise RuntimeError("signed out")
    return [{"id": "claude-live-no-effort", "effort_levels": []}]

  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", claude_models)
  data_dir = str(tmp_path)
  providers.prefetch_model_catalog(data_dir, "claude")
  check = asyncio.create_task(
    providers.model_supports_effort(data_dir, "claude-live-no-effort"),
  )
  await asyncio.sleep(0.01)
  forget = asyncio.create_task(providers.forget_provider_models("claude"))
  await asyncio.sleep(0.01)
  release.set()
  await forget
  assert await asyncio.wait_for(check, timeout=1) is False
  assert calls == ["claude", "claude"]


@pytest.mark.asyncio
async def test_mobius_discovery_runs_broker_work_off_the_event_loop(tmp_path, monkeypatch):
  import threading
  provider = providers.PROVIDERS["mobius"]
  event_thread = threading.get_ident()
  calls = []
  def refresh(data_dir):
    assert threading.get_ident() != event_thread
    calls.append(data_dir)
    return provider.declaration["models"]
  monkeypatch.setattr(provider, "_refresh_catalogue", refresh)
  assert await provider.fetch_models(str(tmp_path)) == provider.declaration["models"]
  assert calls == [str(tmp_path)]


# --- Expired-token refresh (the 401 root cause) -----------------------


def _write_creds(tmp_path, *, access, refresh, expires_at):
  cli = tmp_path / "cli-auth" / "claude"
  cli.mkdir(parents=True, exist_ok=True)
  (cli / ".credentials.json").write_text(json.dumps({
    "claudeAiOauth": {
      "accessToken": access,
      "refreshToken": refresh,
      "expiresAt": expires_at,
      "scopes": ["user:inference"],
      "email": "owner@example.test",
    }
  }))
  return cli / ".credentials.json"


def _install_mock_transport(monkeypatch, handler):
  """Patch providers' httpx.AsyncClient so every request in this module is
  served by `handler` (an httpx.MockTransport route) — no network, no
  respx dependency."""
  real_async_client = httpx.AsyncClient

  def factory(*args, **kwargs):
    kwargs["transport"] = httpx.MockTransport(handler)
    return real_async_client(*args, **kwargs)

  monkeypatch.setattr(httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_access_token_returned_verbatim_when_fresh(tmp_path):
  """A token with comfortable life left is used as-is — no refresh call."""
  future = int(time.time() * 1000) + 60 * 60 * 1000  # +1h
  _write_creds(tmp_path, access="fresh-tok", refresh="r", expires_at=future)
  token = await providers.claude_access_token(str(tmp_path))
  assert token == "fresh-tok"


@pytest.mark.asyncio
async def test_expired_token_is_refreshed_and_persisted(tmp_path, monkeypatch):
  """An expired access token triggers a refresh-token grant; the new token
  is returned AND written back so the chat path / next call reuse it."""
  past = int(time.time() * 1000) - 1000  # already expired
  creds_path = _write_creds(
    tmp_path, access="stale-tok", refresh="refresh-tok-A", expires_at=past,
  )

  captured = {}

  def handler(request: httpx.Request) -> httpx.Response:
    captured["url"] = str(request.url)
    captured["body"] = json.loads(request.content)
    return httpx.Response(200, json={
      "access_token": "new-access-tok",
      "refresh_token": "refresh-tok-B",  # endpoint rotates it
      "expires_in": 3600,
      "scope": "user:inference user:profile",
    })

  _install_mock_transport(monkeypatch, handler)

  token = await providers.claude_access_token(str(tmp_path))
  assert token == "new-access-tok"
  # Correct refresh-grant shape sent upstream.
  assert captured["url"] == providers._CLAUDE_OAUTH_TOKEN_URL
  assert captured["body"]["grant_type"] == "refresh_token"
  assert captured["body"]["refresh_token"] == "refresh-tok-A"
  assert captured["body"]["client_id"] == providers._CLAUDE_OAUTH_CLIENT_ID
  # Persisted back in CLI shape, including the rotated refresh token.
  saved = json.loads(creds_path.read_text())["claudeAiOauth"]
  assert saved["accessToken"] == "new-access-tok"
  assert saved["refreshToken"] == "refresh-tok-B"
  assert saved["expiresAt"] > int(time.time() * 1000)


@pytest.mark.asyncio
async def test_a_refresh_refused_because_a_cli_renewed_first_uses_its_token(tmp_path, monkeypatch):
  """A chat's CLI spends the single-use refresh token outside our lock."""
  hour = 60 * 60 * 1000
  now = int(time.time() * 1000)
  _write_creds(tmp_path, access="stale-tok", refresh="spent", expires_at=now - 1000)

  def refuse(request: httpx.Request) -> httpx.Response:
    if json.loads(request.content)["refresh_token"] == "spent":
      _write_creds(tmp_path, access="cli-tok", refresh="next", expires_at=now + hour)
    return httpx.Response(400, json={"error": "invalid_grant"})

  _install_mock_transport(monkeypatch, refuse)
  assert await providers.claude_access_token(str(tmp_path)) == "cli-tok"

  # Nobody renewed it: the refusal stands.
  _write_creds(tmp_path, access="stale-tok", refresh="ended", expires_at=now - 1000)
  with pytest.raises(httpx.HTTPStatusError):
    await providers.claude_access_token(str(tmp_path))


@pytest.mark.asyncio
async def test_refresh_preserves_sibling_credential_keys(tmp_path, monkeypatch):
  """A registry-path refresh must NOT drop other top-level keys in the
  credentials file. The host CLI's .credentials.json — shipped into the
  container via `docker cp ~/.claude/.credentials.json` — carries mcpOAuth
  (MCP server OAuth) and organizationUuid alongside claudeAiOauth. The write
  is read-modify-write, replacing only claudeAiOauth, so those survive."""
  past = int(time.time() * 1000) - 1000
  cli = tmp_path / "cli-auth" / "claude"
  cli.mkdir(parents=True, exist_ok=True)
  creds_path = cli / ".credentials.json"
  creds_path.write_text(json.dumps({
    "claudeAiOauth": {
      "accessToken": "stale-tok",
      "refreshToken": "refresh-tok-A",
      "expiresAt": past,
      "scopes": ["user:inference"],
    },
    "mcpOAuth": {"some-server": {"accessToken": "mcp-tok", "expiresAt": 123}},
    "organizationUuid": "org-1234-abcd",
  }))
  creds_path.chmod(0o600)

  def handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={
      "access_token": "new-access-tok",
      "refresh_token": "refresh-tok-B",
      "expires_in": 3600,
    })

  _install_mock_transport(monkeypatch, handler)

  token = await providers.claude_access_token(str(tmp_path))
  assert token == "new-access-tok"

  saved = json.loads(creds_path.read_text())
  # The refreshed block landed.
  assert saved["claudeAiOauth"]["accessToken"] == "new-access-tok"
  assert saved["claudeAiOauth"]["refreshToken"] == "refresh-tok-B"
  # The sibling keys survived the refresh+persist round-trip.
  assert saved["mcpOAuth"] == {
    "some-server": {"accessToken": "mcp-tok", "expiresAt": 123}
  }
  assert saved["organizationUuid"] == "org-1234-abcd"
  # The 0600 file mode is preserved across the atomic rewrite.
  assert stat.S_IMODE(creds_path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_fetch_claude_models_uses_refreshed_token(tmp_path, monkeypatch):
  """End-to-end: an expired token does NOT 401 the models fetch — it
  refreshes first, then the /v1/models GET carries the new token and the
  live model metadata comes back (not the static fallback)."""
  past = int(time.time() * 1000) - 1000
  _write_creds(
    tmp_path, access="stale", refresh="refresh-tok", expires_at=past,
  )

  def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/oauth/token"):
      return httpx.Response(200, json={
        "access_token": "live-tok",
        "refresh_token": "refresh-tok-2",
        "expires_in": 3600,
      })
    # /v1/models — must carry the refreshed token, else 401.
    assert request.headers["authorization"] == "Bearer live-tok"
    return httpx.Response(200, json={"data": [
      {"id": "claude-opus-4-8", "display_name": "Claude Opus 4.8"},
      {
        "id": "claude-some-future-model",
        "display_name": "Claude Future Model",
      },
    ]})

  _install_mock_transport(monkeypatch, handler)

  live_models = await providers._fetch_claude_models(str(tmp_path))
  assert live_models == [
    {"id": "claude-opus-4-8", "label": "Claude Opus 4.8"},
    {"id": "claude-some-future-model", "label": "Claude Future Model"},
  ]


@pytest.mark.asyncio
async def test_new_claude_model_takes_its_context_size_from_the_provider(
  tmp_path, monkeypatch,
):
  """A model newer than MODEL_CONTEXT_WINDOWS still gets a context ceiling,
  so the composer can show "0 of 1M" before its first turn."""
  future = int(time.time() * 1000) + 3_600_000
  _write_creds(tmp_path, access="tok", refresh="r", expires_at=future)

  def handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"data": [{
      "id": "claude-some-future-model",
      "display_name": "Claude Future Model",
      "max_input_tokens": 1_000_000,
    }]})

  _install_mock_transport(monkeypatch, handler)

  live_models = await providers._fetch_claude_models(str(tmp_path))
  entries = providers._live_model_entries("claude", live_models)

  assert "claude-some-future-model" not in providers.MODEL_CONTEXT_WINDOWS
  assert entries[0]["context_window"] == 1_000_000


@pytest.mark.asyncio
async def test_fetch_claude_models_raises_when_refresh_fails(
  tmp_path, monkeypatch
):
  """When the refresh itself fails (e.g. revoked refresh token → 400), the
  fetch raises so list_models serves the KNOWN_MODELS fallback rather than
  propagating the error — the picker stays usable."""
  past = int(time.time() * 1000) - 1000
  _write_creds(tmp_path, access="stale", refresh="dead", expires_at=past)

  def handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(400, json={"error": "invalid_grant"})

  _install_mock_transport(monkeypatch, handler)

  with pytest.raises(httpx.HTTPStatusError):
    await providers._fetch_claude_models(str(tmp_path))

  # The fallback path still yields the current KNOWN_MODELS list.
  fallback = providers._fallback_models("claude")
  assert any(e["id"] == "claude-opus-4-8" for e in fallback)


def test_codex_model_entries_preserve_live_catalog_metadata():
  """The loose CLI parser carries provider labels and effort values.

  The generated SDK enum may still reject max/ultra, so model discovery must
  not discard those strings while extracting the catalog IDs.
  """
  payload = {
    "models": [
      {
        "slug": "gpt-5.6-sol",
        "display_name": "GPT-5.6-Sol",
        "context_window": 272_000,
        "effective_context_window_percent": 95,
        "supported_reasoning_levels": [
          {"effort": "medium"},
          {"effort": "max"},
          {"effort": "ultra"},
        ],
      },
      {"id": "gpt-future"},
      {"slug": "codex-auto-review", "visibility": "hide"},
      "gpt-string-shape",
    ],
  }
  assert providers._codex_model_entries_from_payload(payload) == [
    {
      "id": "gpt-5.6-sol",
      "label": "GPT-5.6-Sol",
      "effort_levels": ["medium", "max", "ultra"],
      "context_window": 258_400,
    },
    {"id": "gpt-future"},
    {"id": "gpt-string-shape"},
  ]


def test_codex_fallback_efforts_match_current_catalog():
  by_id = {
    entry["id"]: entry
    for entry in providers._fallback_models("codex")
  }
  assert by_id["gpt-5.6-sol"]["effort_levels"][-2:] == ["max", "ultra"]
  assert by_id["gpt-5.6-terra"]["effort_levels"][-2:] == ["max", "ultra"]
  assert by_id["gpt-5.6-luna"]["effort_levels"][-1] == "max"
  assert by_id["gpt-5.6-sol"]["context_window"] == 258_400


def test_claude_fallback_context_matches_documented_model_limit():
  by_id = {
    entry["id"]: entry
    for entry in providers._fallback_models("claude")
  }
  assert by_id["claude-fable-5-1"]["context_window"] == 1_000_000
  assert by_id["claude-opus-4-8"]["context_window"] == 1_000_000
  assert by_id["claude-haiku-4-5-20251001"]["context_window"] == 200_000


def test_live_context_uses_provider_catalog_without_product_specific_cap():
  entries = providers._live_model_entries("mobius", [
    {
      "id": "flow",
      "label": "Flow",
      "context_window": 1_048_576,
    },
    {"id": "mystery-model", "context_window": 50_000},
  ])
  by_id = {entry["id"]: entry for entry in entries}
  assert by_id["flow"]["context_window"] == 1_048_576
  # A model without a known cap keeps its catalog value.
  assert by_id["mystery-model"]["context_window"] == 50_000


@pytest.mark.asyncio
async def test_forgetting_a_provider_catalog_waits_out_an_inflight_fetch(
  tmp_path, monkeypatch,
):
  """A fetch that read the pre-sign-in credentials must not repopulate the
  cache after sign-in forgot it, or pickers keep the offline fallback."""
  started, finish = asyncio.Event(), asyncio.Event()

  async def slow_signed_out_fetch(data_dir):
    started.set()
    await finish.wait()
    raise RuntimeError("claude credentials missing")

  monkeypatch.setattr(providers, "sync_app_model_providers", lambda *_a, **_kw: None)
  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", slow_signed_out_fetch)
  monkeypatch.setitem(providers._model_registry_locks, "claude", asyncio.Lock())
  providers.invalidate_model_cache()
  try:
    listing = asyncio.create_task(providers.list_models(str(tmp_path)))
    await started.wait()
    forgetting = asyncio.create_task(providers.forget_provider_models("claude"))
    await asyncio.sleep(0)
    assert not forgetting.done()
    finish.set()
    listed, _ = await asyncio.gather(listing, forgetting)
    assert listed["claude"] == providers._with_compact_windows(
      str(tmp_path), providers._fallback_models("claude"),
    )
    assert "claude" not in providers._model_registry_cache
  finally:
    providers.invalidate_model_cache()


@pytest.mark.asyncio
async def test_live_claude_models_without_effort_capability_hide_effort(
  tmp_path, monkeypatch,
):
  """The Models API states effort support per model; a model without it gets
  an empty scale, while other models keep the provider default."""
  future = int(time.time() * 1000) + 3_600_000
  _write_creds(tmp_path, access="tok", refresh="r", expires_at=future)

  def handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"data": [
      {
        "id": "claude-future-haiku",
        "display_name": "Claude Future Haiku",
        "capabilities": {"effort": {"supported": False}},
      },
      {
        "id": "claude-future-opus",
        "display_name": "Claude Future Opus",
        "capabilities": {"effort": {"supported": True}},
      },
    ]})

  _install_mock_transport(monkeypatch, handler)

  live_models = await providers._fetch_claude_models(str(tmp_path))
  entries = {
    row["id"]: row for row in providers._live_model_entries("claude", live_models)
  }

  assert entries["claude-future-haiku"]["effort_levels"] == []
  assert "effort_levels" not in entries["claude-future-opus"]


@pytest.mark.parametrize("chosen, reported, expected", [
  (None, None, {"big": 400_000, "small": 200_000}),
  (None, 500_000, {"big": 500_000, "small": 200_000}),
  (1_000_000, 500_000, {"big": 1_000_000, "small": 200_000}),
])
def test_claude_models_state_where_their_chats_compact(
  tmp_path, monkeypatch, chosen, reported, expected,
):
  """The owner's limit, else the default Claude Code last reported, else the
  known default; never more than the model holds."""
  (tmp_path / "shared").mkdir()
  providers.write_agent_settings(str(tmp_path), {"claude_compact_window": chosen})
  monkeypatch.setattr(providers, "_reported_compact_windows", {})
  if reported:
    providers.remember_default_compact_window("big", reported)
  entries = [
    {"id": "big", "context_window": 1_000_000},
    {"id": "small", "context_window": 200_000},
    {"id": "unknown"},
  ]
  rows = providers._with_compact_windows(str(tmp_path), entries)
  assert {row["id"]: row["compact_window"] for row in rows[:2]} == expected
  assert rows[2] == {"id": "unknown"}
  assert "compact_window" not in entries[0]
