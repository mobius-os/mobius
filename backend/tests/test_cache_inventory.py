import importlib
import sys
from collections import OrderedDict

import pytest

from app import cache_inventory
from app.cache_inventory import KNOWN_CACHES, KnownCache, cache_inventory as inventory


@pytest.mark.parametrize("cache", KNOWN_CACHES, ids=lambda cache: cache.name)
def test_every_known_cache_location_still_resolves_to_a_live_container(cache):
  """A renamed or removed cache must fail here, not silently vanish from the readout."""
  importlib.import_module(cache.location.partition(":")[0])

  measured = cache_inventory._measure(cache)

  assert "entries" in measured, f"{cache.location} no longer names a sized cache"


def test_cache_names_are_unique_so_no_reading_hides_another():
  names = [cache.name for cache in KNOWN_CACHES]

  assert len(names) == len(set(names))


def test_blob_caches_report_payload_bytes_and_plain_caches_report_entries_only(monkeypatch):
  from app import icon_cache, activity

  monkeypatch.setattr(icon_cache, "_lru", OrderedDict(a=b"x" * 100, b=b"y" * 50))
  monkeypatch.setattr(activity, "_debounce", {("app", "key"): "when"})

  caches = inventory()["caches"]

  assert caches["icons"]["entries"] == 2
  assert caches["icons"]["payload_bytes"] >= 150
  assert caches["activity_debounce"] == {"entries": 1}


def test_functools_caches_report_their_hit_rate(monkeypatch):
  from app import config

  config.get_settings()
  config.get_settings()

  settings = inventory()["caches"]["settings"]

  assert settings["entries"] >= 1
  assert settings["hits"] >= 1 and set(settings) == {"entries", "max", "hits", "misses"}


def test_a_cache_in_a_module_nothing_has_imported_is_reported_not_imported(monkeypatch):
  monkeypatch.setattr(
    cache_inventory, "KNOWN_CACHES", (KnownCache("elsewhere", "app.never_imported_module:_x"),),
  )

  report = inventory()

  assert report["caches"] == {"elsewhere": {"loaded": False}}
  assert "app.never_imported_module" not in sys.modules
  assert report["loaded_modules"] == len(sys.modules)


def test_the_owner_only_memory_report_carries_the_retained_readout(client, auth):
  assert client.get("/api/debug/memory").status_code == 401

  response = client.get("/api/debug/memory?allocation_limit=0&process_limit=1", headers=auth)

  retained = response.json()["retained"]
  assert retained["loaded_modules"] > 0
  assert retained["python_allocated_blocks"] > 0 and retained["threads"] >= 1
  assert "icons" in retained["caches"]
