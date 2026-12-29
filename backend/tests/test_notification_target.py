"""Notification deep-link target round-trip (feature 094).

A push notification's target must use the in-scope `/shell/?app=<id>`
form so a COLD tap reopens the installed standalone PWA instead of a
browser tab (the PWA manifest scope is `/shell/`). The backend treats
`target` as opaque — it forwards whatever the sender supplies verbatim —
so the contract this file locks in is that the new form survives the
send → persist → history read path unchanged, alongside the legacy form.
"""

import pytest


@pytest.mark.parametrize(
  "target",
  [
    "/shell/?app=42",
    "/shell/?chat=abc-123",
    "/shell/?settings=ai-providers",
    "/shell/?drawer=shared",
  ],
)
def test_notification_target_round_trips(client, auth, target):
  """A send with a deep-link target persists it verbatim and returns it
  unchanged in the notification history."""
  r = client.post(
    "/api/notifications/send",
    headers=auth,
    json={
      "title": "Task complete",
      "body": "Your app is ready.",
      "target": target,
    },
  )
  assert r.status_code == 200, r.text
  notif_id = r.json()["id"]

  hist = client.get("/api/notifications", headers=auth)
  assert hist.status_code == 200, hist.text
  row = next((n for n in hist.json() if n["id"] == notif_id), None)
  assert row is not None, "sent notification missing from history"
  assert row["target"] == target


@pytest.mark.parametrize("target", ["/app/42", "/chat/abc-123", "/shell/?app=artifacts"])
def test_notification_target_rejects_retired_aliases(client, auth, target):
  response = client.post(
    "/api/notifications/send",
    headers=auth,
    json={"title": "Old link", "target": target},
  )
  assert response.status_code == 422


def test_notification_action_targets_round_trip(client, auth):
  """Per-action deep-link targets (open_app / open_chat) round-trip too —
  the new in-scope form is used in both the top-level target and actions."""
  r = client.post(
    "/api/notifications/send",
    headers=auth,
    json={
      "title": "Task complete",
      "body": "Your app is ready.",
      "target": "/shell/?app=7",
      "actions": [
        {"action": "open_app", "title": "Open App",
         "target": "/shell/?app=7"},
        {"action": "open_chat", "title": "View Chat",
         "target": "/shell/?chat=c-7"},
      ],
    },
  )
  assert r.status_code == 200, r.text
  notif_id = r.json()["id"]

  hist = client.get("/api/notifications", headers=auth)
  row = next((n for n in hist.json() if n["id"] == notif_id), None)
  assert row is not None
  assert row["target"] == "/shell/?app=7"
  actions = {a["action"]: a["target"] for a in (row["actions"] or [])}
  assert actions["open_app"] == "/shell/?app=7"
  assert actions["open_chat"] == "/shell/?chat=c-7"


def test_recovery_actions_are_owned_by_resource_deletion_endpoints(client, auth):
  sent = client.post(
    "/api/notifications/send",
    headers=auth,
    json={
      "title": "Chat deleted",
      "source_type": "shell",
      "actions": [{
        "action": "recover_chat",
        "title": "Undo",
        "resource_type": "chat",
        "resource_id": "chat-123",
        "resource_generation": "a" * 64,
        "deleted_at": "2026-01-01T00:00:00Z",
        "expires_at": "2026-01-08T00:00:00Z",
      }],
    },
  )
  assert sent.status_code == 403, sent.text
  assert sent.json()["detail"] == (
    "Recovery actions are created by resource deletion endpoints."
  )


@pytest.mark.parametrize(
  "action",
  [
    {"action": "recover_chat", "title": "Undo", "resource_type": "app", "resource_id": "1"},
    {"action": "recover_app", "title": "Undo", "resource_type": "app", "resource_id": "../1"},
    {"action": "open_chat", "title": "Open", "resource_type": "chat", "resource_id": "c-1"},
  ],
)
def test_recovery_action_rejects_mismatched_or_unsafe_payload(client, auth, action):
  response = client.post(
    "/api/notifications/send",
    headers=auth,
    json={"title": "Unsafe", "actions": [action]},
  )
  assert response.status_code == 422


def test_clear_notifications_deletes_ordinary_owner_history(client, auth):
  for title in ["One", "Two"]:
    r = client.post(
      "/api/notifications/send",
      headers=auth,
      json={"title": title, "body": "Body"},
    )
    assert r.status_code == 200, r.text

  assert len(client.get("/api/notifications", headers=auth).json()) == 2

  cleared = client.delete("/api/notifications", headers=auth)
  assert cleared.status_code == 200, cleared.text
  assert cleared.json()["deleted"] == 2
  assert client.get("/api/notifications", headers=auth).json() == []
  assert client.get("/api/notifications/unread-count", headers=auth).json() == {"count": 0}

  # Idempotent: a second clear is safe when the preview is already empty.
  cleared_again = client.delete("/api/notifications", headers=auth)
  assert cleared_again.status_code == 200, cleared_again.text
  assert cleared_again.json()["deleted"] == 0
