"""Local sign-out preserves unrelated data and cannot lose a race to sign-in."""
import asyncio
import json
import time

import pytest

from app import providers
from app.routes import auth as routes


@pytest.fixture
def provider_home(tmp_path, monkeypatch):
  monkeypatch.setattr(routes, 'get_settings', lambda: type('Settings', (), {'data_dir': str(tmp_path)})())
  monkeypatch.setattr(routes, '_provider_login_locks', {'claude': asyncio.Lock(), 'codex': asyncio.Lock()})
  monkeypatch.setattr(providers, '_claude_refresh_lock', asyncio.Lock())
  monkeypatch.setattr(routes, '_active_pkce', {'state': 'test', 'ts': 0})
  monkeypatch.setattr(routes, '_codex_login_procs', {})
  monkeypatch.setattr(routes, '_codex_login_status', {})
  for provider in ('claude', 'codex'):
    home = tmp_path / 'cli-auth' / provider
    home.mkdir(parents=True)
    (home / 'config.toml').write_text('keep configuration')
  (tmp_path / 'cli-auth/claude/.credentials.json').write_text(json.dumps({
    **{key: {'synthetic': 'account'} for key in providers._CLAUDE_ACCOUNT_KEYS},
    'claudeAiOauth': {'accessToken': 'synthetic-token'},
    'mcpOAuth': {'server': 'synthetic-mcp'},
  }))
  (tmp_path / 'cli-auth/codex/auth.json').write_text('{"tokens": "synthetic"}')
  (tmp_path / 'chat.txt').write_text('keep chat')
  return tmp_path


@pytest.mark.parametrize('provider', ['claude', 'codex'])
def test_disconnect_removes_only_selected_signin_and_is_idempotent(client, auth, provider_home, provider):
  for _ in range(2):
    response = client.post(f'/api/auth/provider/{provider}/disconnect', headers=auth)
    assert response.status_code == 200, response.text
  claude = json.loads((provider_home / 'cli-auth/claude/.credentials.json').read_text())
  # Every account-bound key goes, so no trusted-device token or account id
  # stays on disk; MCP access and other keys stay. (The CLI's own logout
  # deletes the whole file.)
  if provider == 'claude':
    assert claude == {'mcpOAuth': {'server': 'synthetic-mcp'}}
  else:
    assert set(claude) == {*providers._CLAUDE_ACCOUNT_KEYS, 'mcpOAuth'}
  assert (provider_home / 'cli-auth/codex/auth.json').exists() == (provider != 'codex')
  for pid in ('claude', 'codex'):
    assert (provider_home / f'cli-auth/{pid}/config.toml').read_text() == 'keep configuration'
  assert (provider_home / 'chat.txt').read_text() == 'keep chat'
  assert providers.get_provider(provider).check_auth(str(provider_home)) is not None


@pytest.mark.parametrize('provider', ['claude', 'codex'])
def test_disconnect_requires_owner_and_same_origin(client, auth, provider_home, provider):
  url = f'/api/auth/provider/{provider}/disconnect'
  assert client.post(url).status_code in (401, 403)
  assert client.post(url, headers={**auth, 'Sec-Fetch-Site': 'cross-site'}).status_code == 403
  assert (provider_home / 'cli-auth/codex/auth.json').exists()
  assert 'claudeAiOauth' in (provider_home / 'cli-auth/claude/.credentials.json').read_text()


@pytest.mark.parametrize('provider', ['mobius', 'unknown'])
def test_disconnect_does_not_take_over_app_owned_or_unknown_connections(client, auth, provider_home, provider):
  assert client.post(f'/api/auth/provider/{provider}/disconnect', headers=auth).status_code == 400
  assert (provider_home / 'cli-auth/codex/auth.json').exists()


def test_disconnect_claude_invalidates_pending_code(client, auth, provider_home):
  assert client.post('/api/auth/provider/claude/disconnect', headers=auth).status_code == 200
  assert routes._active_pkce is None
  assert client.post('/api/auth/provider/code', headers=auth, json={'code': 'test'}).status_code == 400


@pytest.mark.parametrize('contents', ['not json', '[]'])
def test_disconnect_does_not_destroy_unreadable_sibling_credentials(client, auth, provider_home, contents):
  path = provider_home / 'cli-auth/claude/.credentials.json'
  path.write_text(contents)
  assert client.post('/api/auth/provider/claude/disconnect', headers=auth).status_code == 500
  assert path.read_text() == contents


def test_codex_disconnect_stops_login_before_removing_signin(client, auth, provider_home):
  path = provider_home / 'cli-auth/codex/auth.json'
  class Login:
    returncode = None
    def kill(self):
      assert path.exists()
      self.returncode = -9
    async def wait(self):
      assert path.exists()
  routes._codex_login_procs['active'] = Login()
  routes._codex_login_status['result'] = 'complete'
  assert client.post('/api/auth/provider/codex/disconnect', headers=auth).status_code == 200
  assert not path.exists()
  assert not routes._codex_login_procs
  assert not routes._codex_login_status


def test_codex_disconnect_failure_does_not_claim_success_or_delete_credentials(client, auth, provider_home):
  class Login:
    returncode = None
    def kill(self):
      pass
    async def wait(self):
      raise asyncio.TimeoutError
  routes._codex_login_procs['active'] = Login()
  assert client.post('/api/auth/provider/codex/disconnect', headers=auth).status_code == 409
  assert (provider_home / 'cli-auth/codex/auth.json').exists()
  assert 'active' in routes._codex_login_procs


def test_disconnect_waits_for_claude_refresh_so_it_cannot_restore_tokens(provider_home, monkeypatch):
  path = provider_home / 'cli-auth/claude/.credentials.json'
  async def scenario():
    started, finish = asyncio.Event(), asyncio.Event()
    async def refresh(oauth):
      started.set()
      await finish.wait()
      return {'accessToken': 'refreshed', 'expiresAt': 9999999999999}
    monkeypatch.setattr(providers, '_refresh_claude_access_token', refresh)
    refreshing = asyncio.create_task(providers.claude_access_token(str(provider_home)))
    await started.wait()
    disconnecting = asyncio.create_task(routes.provider_disconnect('claude'))
    await asyncio.sleep(0)
    assert not disconnecting.done()
    finish.set()
    await asyncio.gather(refreshing, disconnecting)
    assert 'claudeAiOauth' not in json.loads(path.read_text())
  asyncio.run(scenario())


@pytest.mark.parametrize('provider', ['claude', 'codex'])
def test_disconnect_waits_for_inflight_login_before_removal(provider_home, monkeypatch, provider):
  async def scenario():
    started, finish = asyncio.Event(), asyncio.Event()
    async def sign_in(*args):
      started.set()
      await finish.wait()
      return {'ok': True}
    if provider == 'claude':
      monkeypatch.setattr(routes, '_exchange_claude_code', sign_in)
      login = routes.provider_code.__wrapped__(None, routes.schemas.ProviderCodeRequest(code='test'))
    else:
      monkeypatch.setattr(routes, '_start_codex_login', sign_in)
      login = routes.codex_login_start()
    logging_in = asyncio.create_task(login)
    await started.wait()
    disconnecting = asyncio.create_task(routes.provider_disconnect(provider))
    await asyncio.sleep(0)
    assert not disconnecting.done()
    finish.set()
    await asyncio.gather(logging_in, disconnecting)
    assert providers.get_provider(provider).check_auth(str(provider_home)) is not None
  asyncio.run(scenario())


def test_an_app_cannot_disconnect_owner_providers(client, owner_token, provider_home):
  from test_app_fixtures import create_local_app, mint_app_token
  app = create_local_app(client, {'Authorization': f'Bearer {owner_token}'}, name='disconnect-app')
  headers = {'Authorization': f'Bearer {mint_app_token(app["id"])}'}
  # The app itself is signed in; only this owner action is refused.
  assert client.get(f'/api/storage/apps/{app["id"]}/missing.json', headers=headers).status_code == 404
  response = client.post('/api/auth/provider/codex/disconnect', headers=headers)
  assert response.status_code == 403
  assert (provider_home / 'cli-auth/codex/auth.json').exists()


@pytest.mark.parametrize('scope', ['chat_embed', 'project_collaborator'])
def test_scoped_tokens_cannot_disconnect_owner_providers(client, owner_token, provider_home, scope):
  from app.auth import create_access_token
  token = create_access_token({'sub': 'test', 'scope': scope, 'app_id': 1}, token_epoch=0)
  response = client.post('/api/auth/provider/codex/disconnect', headers={'Authorization': f'Bearer {token}'})
  assert response.status_code in (401, 403)
  assert (provider_home / 'cli-auth/codex/auth.json').exists()


@pytest.fixture
def signin_events(monkeypatch):
  """Seed a stale catalog for each CLI provider and record system events."""
  from types import SimpleNamespace
  events = []
  monkeypatch.setattr(routes, 'get_system_broadcast', lambda: SimpleNamespace(publish=events.append))
  monkeypatch.setattr(providers, '_model_registry_locks', {pid: asyncio.Lock() for pid in providers.PROVIDERS})
  providers.invalidate_model_cache()
  for pid in ('claude', 'codex'):
    providers._model_registry_cache[pid] = (time.monotonic(), providers._fallback_models(pid))
  yield events
  providers.invalidate_model_cache()


def _refreshed(events, provider):
  return (
    provider not in providers._model_registry_cache
    and events == [{'type': 'model_providers_changed', 'provider': provider}]
  )


@pytest.mark.parametrize('provider', ['claude', 'codex'])
def test_signin_change_drops_only_previous_accounts_usage(provider_home, signin_events, provider):
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  for name in ('claude', 'codex'):
    key = provider_usage._cache_key(name, str(provider_home))
    provider_usage._provider_usage_cache[key] = provider_usage._CachedProviderUsage(
      observed_at=time.monotonic(), next_check_at=time.monotonic() + 30,
      snapshot={'state': 'ready', 'windows': [{'used_percent': 100}]},
    )
    path = provider_usage._last_reading_path(str(provider_home), name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('old account reading')

  asyncio.run(routes._provider_signin_changed(provider))

  previous = provider_usage._cache_key(provider, str(provider_home))
  other = provider_usage._cache_key('codex' if provider == 'claude' else 'claude', str(provider_home))
  assert previous not in provider_usage._provider_usage_cache
  assert other in provider_usage._provider_usage_cache
  assert not provider_usage._last_reading_path(str(provider_home), provider).exists()
  assert provider_usage._last_reading_path(str(provider_home), other[1]).exists()
  assert _refreshed(signin_events, provider)
  provider_usage._provider_usage_cache.clear()


def test_claude_signin_refreshes_pickers_instead_of_serving_the_fallback(provider_home, signin_events, monkeypatch):
  class TokenResponse:
    status_code = 200
    def json(self):
      return {'access_token': 'synthetic', 'refresh_token': 'synthetic', 'expires_in': 3600}
  class Client:
    def __init__(self, **_kwargs): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *_exc): return False
    async def post(self, *_args, **_kwargs): return TokenResponse()
  written = []
  monkeypatch.setattr(routes.httpx, 'AsyncClient', Client)
  monkeypatch.setattr(routes, '_write_credentials', written.append)
  monkeypatch.setattr(routes, '_active_pkce', {'verifier': 'v', 'state': 's', 'ts': time.time()})
  result = asyncio.run(routes._exchange_claude_code(routes.schemas.ProviderCodeRequest(code='code')))
  assert result == {'ok': True} and written
  assert _refreshed(signin_events, 'claude')
  assert 'codex' in providers._model_registry_cache


@pytest.mark.parametrize('returncode, status', [(0, 'complete'), (1, 'failed')])
def test_codex_signin_refreshes_pickers_only_when_it_succeeds(provider_home, signin_events, returncode, status):
  class Login:
    async def wait(self): pass
  login = Login()
  login.returncode = returncode
  routes._codex_login_procs['active'] = login
  asyncio.run(routes._watch_codex_login(login))
  assert routes._codex_login_status['result'] == status
  assert _refreshed(signin_events, 'codex') == (returncode == 0)
  assert ('codex' in providers._model_registry_cache) == (returncode != 0)


@pytest.mark.parametrize('provider', ['claude', 'codex'])
def test_disconnect_refreshes_pickers(client, auth, provider_home, signin_events, provider):
  assert client.post(f'/api/auth/provider/{provider}/disconnect', headers=auth).status_code == 200
  assert _refreshed(signin_events, provider)
