"""Focused helpers for tests whose subject is not app source application."""

import json
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

from app import app_git, compiler
from app.config import get_settings


DEFAULT_JSX = "export default function App() { return <div>test</div> }\n"

_PUBLIC_HOST_SLOT = re.compile(
  r'<script type="application/json" id="mobius-public-host">(.*?)</script>',
  re.S,
)


def public_host_config(html: str) -> dict:
  """The configuration an anonymous host page hands its static script."""
  match = _PUBLIC_HOST_SLOT.search(html)
  assert match, html[:1000]
  return json.loads(match.group(1))


def write_local_source(
  root: str | Path,
  *,
  name: str,
  description: str = "Test app",
  jsx_source: str = DEFAULT_JSX,
  offline_capable: bool = False,
  capabilities: dict | None = None,
  manifest_extra: dict | None = None,
) -> Path:
  """Write the minimum complete local app contract without applying it."""
  root = Path(root)
  root.mkdir(parents=True, exist_ok=True)
  (root / "index.jsx").write_text(jsx_source, encoding="utf-8")
  manifest_id = re.sub(r"[^a-z0-9_-]+", "-", root.name.lower()).strip("-") or "app"
  manifest = {
    "id": manifest_id,
    "name": name,
    "version": "0.1.0",
    "description": description or "Test app",
    "entry": "index.jsx",
    "offline_capable": offline_capable,
    "permissions": {},
    "capabilities": capabilities or {},
    "source_files": [],
  }
  manifest.update(manifest_extra or {})
  (root / "mobius.json").write_text(json.dumps(manifest), encoding="utf-8")
  return root


def write_git_package(root: str | Path, files: dict[str, str | bytes]) -> Path:
  """Write and publish one deterministic local Git package for route tests."""
  root = Path(root)
  work = root / "work"
  bare = root / "origin.git"
  if not (work / ".git").is_dir():
    work.mkdir(parents=True, exist_ok=True)
    subprocess.run(
      ["git", "init", "-q", "-b", "main", str(work)], check=True,
      env=app_git._git_env(work),
    )
  tracked = subprocess.run(
    ["git", "-C", str(work), "ls-files"], capture_output=True, text=True,
    check=True, env=app_git._git_env(work),
  ).stdout.splitlines()
  for relative in set(tracked) - set(files):
    (work / relative).unlink(missing_ok=True)
  for relative, body in files.items():
    path = work / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body if isinstance(body, bytes) else body.encode())
  subprocess.run(
    ["git", "-C", str(work), "add", "-A", "."], check=True,
    env=app_git._git_env(work),
  )
  changed = subprocess.run(
    ["git", "-C", str(work), "diff", "--cached", "--quiet"],
    env=app_git._git_env(work),
  ).returncode != 0
  if changed:
    subprocess.run(
      [
        "git", "-c", "user.name=Test", "-c",
        "user.email=test@example.invalid", "-C", str(work),
        "commit", "-q", "-m", "package",
      ],
      check=True, env=app_git._git_env(work),
    )
  if not bare.exists():
    subprocess.run(
      ["git", "clone", "-q", "--bare", str(work), str(bare)],
      check=True, env=app_git._git_env(work),
    )
  elif changed:
    subprocess.run(
      ["git", "-C", str(work), "push", "-q", str(bare), "main"],
      check=True, env=app_git._git_env(work),
    )
  return bare


def accept_app_consent(client, headers, app_id):
  """Accept what a Store-installed app asks for, as the owner would at first open.

  A Store app is dormant (no session, prompt fragment, tools or service) until
  accepted; tests that install one and then use it do this first.
  """
  consent = client.get(f"/api/apps/{app_id}/consent", headers=headers).json()
  if consent["status"] == "required":
    accepted = client.post(
      f"/api/apps/{app_id}/consent", json={"digest": consent["digest"]}, headers=headers,
    )
    assert accepted.status_code == 200, accepted.text


def mint_app_token(app_id: int, **claims) -> str:
  """An app token for ``app_id`` as ``/api/auth/app-token`` mints it: the
  owner's epoch, the app's nonce and its current acceptance."""
  from app import app_consent, auth, models
  from app.database import SessionLocal

  with SessionLocal() as db:
    owner = db.query(models.Owner).one()
    app = db.get(models.App, app_id)
    return auth.create_app_token(
      app_id, owner.username, owner.token_epoch, app.token_nonce,
      consent=app_consent.session_id(app), **claims,
    )


def release_before_asset_sites(monkeypatch):
  """Act as the previous release reading stored contracts: its asset capability
  takes no `origins`, and a local metadata edit rebuilds the runtime grants
  with `runtime_declaration_from_contract` as it was then (frozen here)."""
  from app import app_capabilities

  definitions = {
    key: dict(value) for key, value in app_capabilities.RUNTIME_CAPABILITY_DEFINITIONS.items()
  }
  for key in ("origins", "origins_optional", "origins_key"):
    definitions["device.asset-cache"].pop(key, None)
  monkeypatch.setattr(app_capabilities, "RUNTIME_CAPABILITY_DEFINITIONS", definitions)

  def previous_runtime_declaration(contract):
    runtime = contract.get("runtime", {}) if contract else {}
    declaration = {}
    for capability_id, value in runtime.items():
      declaration[capability_id] = {
        "version": value.get("version"),
        "reason": value.get("reason"),
        "limits": dict(value.get("limits") or {}),
      }
      if isinstance(value.get("origins"), list):
        declaration[capability_id]["origins"] = list(value["origins"])
    return declaration

  monkeypatch.setattr(
    app_capabilities, "runtime_declaration_from_contract", previous_runtime_declaration,
  )
  return previous_runtime_declaration


_compile_for_real = compiler._compile
_compiled_entries: dict[tuple[str, str], bytes] = {}


async def _compile_once(entry, out, *, source_path, page_parts=None, **options):
  """Compile an entry that imports nothing once per run, then reuse its bundle.

  Such a bundle depends on the entry alone. Most tests only need some app to
  exist, and compiling the same few lines again was most of their setup time.
  """
  source = Path(source_path).read_text(encoding="utf-8")
  key = (str(entry), source)
  reusable = page_parts is None and not re.search(r"\b(import|require|from)\b", source)
  if reusable and key in _compiled_entries:
    Path(out).write_bytes(_compiled_entries[key])
    return
  await _compile_for_real(
    entry, out, source_path=source_path, page_parts=page_parts, **options,
  )
  if reusable:
    _compiled_entries[key] = Path(out).read_bytes()


def create_local_app(
  client,
  headers: dict,
  *,
  name: str = "Test App",
  description: str = "Test app",
  jsx_source: str = DEFAULT_JSX,
  source_dir: str | Path | None = None,
  offline_capable: bool = False,
  capabilities: dict | None = None,
  chat_id: str | None = None,
  cross_app_access: str = "none",
  share_with_apps: str = "none",
  manifest_extra: dict | None = None,
) -> dict:
  """Create through the production explicit-apply contract and return AppOut."""
  if source_dir is None:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "app"
    if base.isdigit():
      base = f"app-{base}"
    apps_root = Path(get_settings().data_dir) / "apps"
    slug = base
    suffix = 2
    while (apps_root / slug).exists():
      slug = f"{base}-{suffix}"
      suffix += 1
    root = apps_root / slug
  else:
    root = Path(source_dir)
    slug = root.name
  write_local_source(
    root,
    name=name,
    description=description,
    jsx_source=jsx_source,
    offline_capable=offline_capable,
    capabilities=capabilities,
    manifest_extra=manifest_extra,
  )
  with patch.object(compiler, "_compile", _compile_once):
    response = client.post(
      "/api/apps/apply",
      headers=headers,
      json={"source_dir": str(root), "chat_id": chat_id},
    )
  assert response.status_code == 200, response.text
  app = response.json()["app"]
  metadata = {}
  if not description:
    metadata["description"] = ""
  if cross_app_access != "none":
    metadata["cross_app_access"] = cross_app_access
  if share_with_apps != "none":
    metadata["share_with_apps"] = share_with_apps
  if metadata:
    patched = client.patch(
      f"/api/apps/{app['id']}", headers=headers, json=metadata,
    )
    assert patched.status_code == 200, patched.text
    app = patched.json()
  return app
