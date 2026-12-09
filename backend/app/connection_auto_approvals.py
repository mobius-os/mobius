"""Owner rules that answer a managed connection's held actions for one app.

Google's Workspace servers hold some actions (sending mail, changing a meeting)
until a person confirms them, and ``connector_confirmations`` asks the owner on
a card in the agent's chat. An owner who wants an app's agents (a chat bridge,
say) to act without that card sets a rule here: for one app, one service
(``google/gmail``) and one tool the service holds (``send_message``).

- **Only the owner sets one.** The route takes direct owner input only; an
  agent, an app or a helper can read the rules but never add one, so no agent
  can approve its own action.
- **Only that app's chats.** A rule covers a chat the app created, while the
  app is installed and still allowed that connection (``agent_roles``); every
  other chat, and every tool without a rule, still shows the card.
- **Allow once, each time.** The rule answers with the service's explicit
  one-time allow (``ALLOW_ONCE``), never an "always" or any broader choice, so
  switching the rule off brings the card back at once. A service that offers
  no one-time allow is still asked.
- **Kept with the installation.** A rule names the app's ``install_id``. It
  stays while the app cannot use it (deleted but still recoverable, an update
  waiting for the owner's OK, or one that dropped the connection), covers
  nothing meanwhile, and applies again when the same installation gets the
  connection back: a restore, or an update that re-adds it and the owner
  accepts. Deleting the app for good (``routes.apps._hard_delete_app``)
  removes its rules.
- **Seen in the chat.** The chat records the card already answered, so the
  owner, and apps reading the transcript, see what went through.
"""

from __future__ import annotations

from app import connection_managers, models


def service_name(manager, service) -> str:
  return f"{manager.key}/{service.key}"


def held_tools(name: str) -> tuple[str, ...]:
  """The tools a service holds, which a rule may name; () when unknown."""
  service = connection_managers.service_named(name)
  return service.holds if service is not None else ()


def eligible_apps(db) -> list[models.App]:
  """Installed apps whose chats may use at least one held-action service."""
  from app import agent_roles, app_consent

  apps = []
  for app in db.query(models.App).filter(models.App.deleted_at.is_(None)).order_by(models.App.name):
    if not app.install_id or app_consent.dormant(app):
      continue
    role = agent_roles.role_from_contract(getattr(app, "capability_contract", None))
    if role is None or role.confined:
      continue
    if any(held_tools(name) for name in role.connections):
      apps.append(app)
  return apps


def app_services(app: models.App) -> list[str]:
  """The held-action services ``app``'s chats may use, by name."""
  from app import agent_roles

  role = agent_roles.role_from_contract(getattr(app, "capability_contract", None))
  if role is None or role.confined:
    return []
  return [name for name in role.connections if held_tools(name)]


def rule_covers(db, chat_id: str | None, name: str, tool: str) -> bool:
  """Whether an owner rule answers ``tool`` on service ``name`` in this chat.

  The chat must be one its app created (not a helper's chat), the app must be
  installed and the chat allowed this connection, exactly as when the broker
  gave the chat the connection.
  """
  from app import agent_roles

  if not chat_id or tool not in held_tools(name):
    return False
  chat = db.get(models.Chat, chat_id)
  if chat is None or chat.created_by_app_id is None:
    return False
  app = db.get(models.App, chat.created_by_app_id)
  if app is None or not app.install_id or name not in agent_roles.connections_for_chat(app, chat):
    return False
  return db.query(models.ConnectionAutoApproval).filter_by(
    app_install_id=app.install_id, service=name, tool=tool,
  ).first() is not None


def set_rules(db, app: models.App, rules: list[tuple[str, str]], enabled: bool) -> None:
  """Turn each ``(service, tool)`` rule on or off together; idempotent.

  Every rule is checked before any is saved, so one not allowed (ValueError)
  leaves all of them as they were.
  """
  if not app.install_id or app.deleted_at is not None:
    raise ValueError("That app is not installed.")
  services = app_services(app)
  for name, tool in rules:
    if name not in services:
      raise ValueError(f"{app.name} cannot use this connection.")
    if tool not in held_tools(name):
      raise ValueError("That tool is never held for your OK.")
  for name, tool in dict.fromkeys(rules):
    row = db.query(models.ConnectionAutoApproval).filter_by(
      app_install_id=app.install_id, service=name, tool=tool,
    ).first()
    if enabled and row is None:
      db.add(models.ConnectionAutoApproval(app_install_id=app.install_id, service=name, tool=tool))
    elif not enabled and row is not None:
      db.delete(row)
  db.commit()


def overview(db) -> dict:
  """Every app a rule could cover, its services' held tools, and which are on."""
  rules = {
    (r.app_install_id, r.service, r.tool)
    for r in db.query(models.ConnectionAutoApproval).all()
  }
  apps = []
  for app in eligible_apps(db):
    services = []
    for name in app_services(app):
      service = connection_managers.service_named(name)
      services.append({
        "service": name,
        "name": service.name,
        "tools": [
          {"tool": tool, "enabled": (app.install_id, name, tool) in rules}
          for tool in held_tools(name)
        ],
      })
    apps.append({"id": app.id, "name": app.name, "services": services})
  return {"apps": apps}
