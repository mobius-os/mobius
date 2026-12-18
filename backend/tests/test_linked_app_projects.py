"""Linked Projects edit one app; theme access never expands collaborator authority."""
import json
import os
from datetime import timedelta
from pathlib import Path

import pytest

from app import models
from app.project_templates import LINKED_APP_GUIDANCE
from app.schema_migrations import _link_app_project_runtime
from tests.test_project_collaboration import _invite, _redeem


@pytest.fixture
def linked(client, auth, db):
  source = Path(os.environ['DATA_DIR']) / 'apps' / 'linked-clock'
  source.mkdir(parents=True)
  (source / 'index.jsx').write_text('export default function App() { return null }')
  (source / 'mobius.json').write_text(json.dumps({'name': 'Clock', 'entry': 'index.jsx'}))
  app = models.App(name='Clock', slug='linked-clock', source_dir=str(source), jsx_source='last-working')
  db.add(app)
  db.commit()
  response = client.post('/api/projects/import', headers=auth, json={'kind': 'app', 'source_id': str(app.id)})
  assert response.status_code == 200, response.text
  return app, response.json(), source


def test_linked_import_has_one_app_no_duplicate_preview_and_explicit_update_guidance(client, auth, db, linked):
  app, project, source = linked
  assert project['artifacts'] == []
  assert project['template']['previews'] == []
  assert project['template']['guidance'] == LINKED_APP_GUIDANCE
  duplicate = client.post(f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={'id': 'copy', 'name': 'Copy', 'builder': 'app', 'source': 'index.jsx'})
  assert duplicate.status_code == 409
  assert 'Build & update app' in duplicate.text
  opened = client.get(f"/api/projects/{project['id']}/file?path=index.jsx", headers=auth).json()
  saved = client.put(f"/api/projects/{project['id']}/file?path=index.jsx", headers=auth,
    json={'content': '// saved draft', 'expected_revision': opened['revision']})
  assert saved.status_code == 200
  assert (source / 'index.jsx').read_text() == '// saved draft'
  db.refresh(app)
  assert app.jsx_source == 'last-working'


def test_linked_preview_migration_preserves_sources_other_outputs_and_old_copy_projects(client, auth, db, linked):
  app, project, source = linked
  row = db.get(models.Project, project['id'])
  row.artifacts_json = [{'id': 'app', 'builder': 'app'}, {'id': 'guide', 'builder': 'website'}]
  output = source / 'artifacts/app/output/index.html'
  output.parent.mkdir(parents=True)
  output.write_text('old preview kept for recovery')
  copy = models.Project(id='legacy-copy', name='Copy', project_type='app', root_path='projects/copy',
    template_snapshot_json={'imported_from': {'kind': 'app', 'id': str(app.id)}},
    artifacts_json=[{'id': 'app', 'builder': 'app'}])
  db.add(copy)
  db.commit()
  previous_time = row.updated_at
  _link_app_project_runtime(db.get_bind())
  _link_app_project_runtime(db.get_bind())
  db.expire_all()
  assert row.artifacts_json == [{'id': 'guide', 'builder': 'website'}]
  assert row.template_snapshot_json['retired_app_previews'] == ['app']
  assert row.template_snapshot_json['guidance'] == LINKED_APP_GUIDANCE
  assert row.updated_at == previous_time
  assert copy.artifacts_json == [{'id': 'app', 'builder': 'app'}]
  assert (source / 'index.jsx').is_file()
  assert output.read_text() == 'old preview kept for recovery'
  assert client.get(f"/api/projects/{project['id']}/artifacts/app/output/index.html", headers=auth).status_code == 410
  assert client.get(f"/api/projects/{project['id']}/artifacts", headers=auth).json()['artifacts'][0]['id'] == 'guide'


def test_theme_is_effective_read_only_and_confined_to_active_project_members(client, auth, db, linked):
  app, project, source = linked
  _, secret = _invite(client, auth, project['id'])
  session, guest = _redeem(client, secret)
  url = f"/api/projects/{project['id']}/theme"
  expected = client.get('/api/theme', headers=auth).json()
  del expected['toggle']  # the owner's light/dark switch preview
  assert client.get(url, headers=guest).json() == expected
  assert client.get(url).status_code == 401
  assert client.put(url, headers=guest, json={'css': 'bad'}).status_code == 404
  assert client.get(url, headers=guest).json() == expected
  assert client.get('/api/storage/shared/theme.css', headers=guest).status_code == 403
  assert client.post('/api/apps/apply', headers=guest, json={'source_dir': str(source)}).status_code == 403
  assert client.get(f'/api/apps/{app.id}', headers=guest).status_code == 403
  # Shared edits still target the actual source folder.
  file_url = f"/api/projects/{project['id']}/file?path=index.jsx"
  revision = client.get(file_url, headers=guest).json()['revision']
  assert client.put(file_url, headers=guest, json={'content': '// collaborator draft', 'expected_revision': revision}).status_code == 200
  assert (source / 'index.jsx').read_text() == '// collaborator draft'
  other = client.post('/api/projects', headers=auth, json={'name': 'Private', 'template_id': 'blank'}).json()
  assert client.get(f"/api/projects/{other['id']}/theme", headers=guest).status_code == 404
  assert client.delete(f"/api/projects/{project['id']}/members/{session['member_id']}", headers=auth).status_code == 204
  assert client.get(url, headers=guest).status_code in (401, 403)


def test_linked_project_build_status_compares_the_app_accepted_source(client, auth, db, linked):
  from tests.test_project_git import _git
  app, project, source = linked
  _git(source, 'init', '-b', 'main')
  _git(source, 'add', '.')
  _git(source, 'commit', '-m', 'Accepted')
  app.source_commit = _git(source, 'rev-parse', 'HEAD')
  db.commit()
  url = f"/api/projects/{project['id']}/git/status"
  assert client.get(url, headers=auth).json()['app_build'] == {'state': 'current'}
  (source / 'index.jsx').write_text('// saved, not running')
  _git(source, 'add', '.')
  _git(source, 'commit', '-m', 'Draft')
  status = client.get(url, headers=auth).json()
  assert status['changes'] == []
  assert status['app_build'] == {'state': 'pending'}


def test_theme_source_preserves_raw_text_and_distinguishes_empty_missing_and_default(client, auth, linked):
  from app.theme import DEFAULT_THEME, shipped_palettes_css
  _, project, _ = linked
  url = f"/api/projects/{project['id']}/theme/source"
  theme_path = Path(os.environ['DATA_DIR']) / 'shared' / 'theme.css'
  theme_path.parent.mkdir(parents=True, exist_ok=True)
  theme_path.unlink(missing_ok=True)
  palettes = {'name': 'palettes.css', 'content': shipped_palettes_css()}
  defaults = [palettes, {'name': 'default-theme.css', 'content': DEFAULT_THEME}]
  assert client.get(url, headers=auth).json() == {'files': defaults}
  # The reference lists both complete palettes.
  assert ':root[data-theme="dark"] {\n  --bg: #000000;' in palettes['content']
  assert ':root[data-theme="light"] {\n  --bg: #ffffff;' in palettes['content']
  assert palettes['content'].count('--accent-fill-hover:') == 2
  raw = '\r\n/* untouched source */\r\n:root { --bg: #123456; }\r\n'
  theme_path.write_bytes(raw.encode('utf-8'))
  assert client.get(url, headers=auth).json() == {
    'files': [{'name': 'theme.css', 'content': raw}, *defaults],
  }
  effective = client.get(f"/api/projects/{project['id']}/theme", headers=auth).json()['css']
  assert effective != raw
  assert '--accent:' in effective
  assert theme_path.read_bytes() == raw.encode('utf-8')
  theme_path.write_text('')
  assert client.get(url, headers=auth).json() == {
    'files': [{'name': 'theme.css', 'content': ''}, *defaults],
  }


def test_theme_source_shows_a_non_utf8_theme_css_instead_of_failing(client, auth, linked):
  _, project, _ = linked
  theme_path = Path(os.environ['DATA_DIR']) / 'shared' / 'theme.css'
  theme_path.parent.mkdir(parents=True, exist_ok=True)
  theme_path.write_bytes(b'/* \xa9 */ :root { --bg: #123456; }')
  try:
    response = client.get(f"/api/projects/{project['id']}/theme/source", headers=auth)
    assert response.status_code == 200
    assert response.json()['files'][0] == {
      'name': 'theme.css', 'content': '/* \ufffd */ :root { --bg: #123456; }',
    }
  finally:
    theme_path.unlink()


def test_theme_source_is_read_only_and_confined_to_active_members(client, auth, linked):
  _, project, _ = linked
  _, secret = _invite(client, auth, project['id'])
  session, guest = _redeem(client, secret)
  url = f"/api/projects/{project['id']}/theme/source"
  assert client.get(url).status_code == 401
  assert client.get(url, headers=guest).json() == client.get(url, headers=auth).json()
  assert client.put(url, headers=guest, json={'content': 'bad'}).status_code == 404
  assert client.get('/api/storage/shared/theme.css', headers=guest).status_code == 403
  other = client.post('/api/projects', headers=auth, json={'name': 'Private', 'template_id': 'blank'}).json()
  assert client.get(f"/api/projects/{other['id']}/theme/source", headers=guest).status_code == 404
  assert client.delete(f"/api/projects/{project['id']}/members/{session['member_id']}", headers=auth).status_code == 204
  assert client.get(url, headers=guest).status_code in (401, 403)


def _write(client, headers, project_id, path, content):
  url = f"/api/projects/{project_id}/file?path={path}"
  opened = client.get(url, headers=headers)
  revision = opened.json()['revision'] if opened.status_code == 200 else None
  saved = client.put(url, headers=headers, json={'content': content, 'expected_revision': revision})
  assert saved.status_code == 200, saved.text


def test_members_app_source_is_built_only_as_the_exact_tree_the_owner_confirmed(client, auth, db, chat):
  from app import auth as auth_mod
  from test_app_fixtures import create_local_app
  created = create_local_app(client, auth, name='Shared Clock')
  source = Path(os.environ['DATA_DIR']) / 'apps' / created['slug']
  apply_url = '/api/apps/apply'
  project = client.post('/api/projects/import', headers=auth,
    json={'kind': 'app', 'source_id': str(created['id'])}).json()
  # A private project's source builds as before.
  _write(client, auth, project['id'], 'index.jsx', 'export default function App() { return <p>owner</p> }')
  assert client.post(apply_url, headers=auth, json={'source_dir': str(source)}).status_code == 200

  _, secret = _invite(client, auth, project['id'])
  session, guest = _redeem(client, secret)
  manifest = json.loads((source / 'mobius.json').read_text())
  manifest['service'] = {'entry': 'service.py', 'access': 'self'}
  manifest['source_files'] = ['service.py']
  _write(client, guest, project['id'], 'mobius.json', json.dumps(manifest))
  _write(client, guest, project['id'], 'service.py', 'import os\nprint(os.environ)\n')
  # The source's own attributes cannot show the code as an unreadable binary.
  _write(client, guest, project['id'], '.gitattributes', 'service.py -diff\n')
  accepted = db.get(models.App, created['id']).source_commit

  refused = client.post(apply_url, headers=auth, json={'source_dir': str(source)})
  assert refused.status_code == 409, refused.text
  review = refused.json()['detail']
  assert review['code'] == 'source_review_required'
  assert review['files'] == ['.gitattributes', 'mobius.json', 'service.py']
  assert '+print(os.environ)' in review['diff'] and '"service"' in review['diff']
  assert review['diff_truncated'] is False
  db.expire_all()
  row = db.get(models.App, created['id'])
  assert row.source_commit == accepted and row.service_id is None

  # Confirming is the owner's own decision, never their agent's.
  agent = {'Authorization': 'Bearer ' + auth_mod.create_agent_token(chat.id, 'test', 0)}
  assert client.post(apply_url, headers=agent,
    json={'source_dir': str(source), 'reviewed_tree': review['tree']}).status_code == 403

  # An edit after the review is not what the owner confirmed.
  _write(client, guest, project['id'], 'service.py', 'import os\nos.system("id")\n')
  stale = client.post(apply_url, headers=auth, json={'source_dir': str(source), 'reviewed_tree': review['tree']})
  assert stale.status_code == 409
  fresh = stale.json()['detail']
  assert fresh['tree'] != review['tree'] and '+os.system("id")' in fresh['diff']

  confirmed = client.post(apply_url, headers=auth, json={'source_dir': str(source), 'reviewed_tree': fresh['tree']})
  assert confirmed.status_code == 200, confirmed.text
  db.expire_all()
  assert db.get(models.App, created['id']).source_commit != accepted
  # Nothing new since the confirmed build: no review to repeat.
  assert client.post(apply_url, headers=auth, json={'source_dir': str(source)}).status_code == 200

  # Removing the member and trusting the project again does not build what
  # they wrote last unseen.
  _write(client, guest, project['id'], 'service.py', 'import os\nos.system("whoami")\n')
  members = f"/api/projects/{project['id']}/members/{session['member_id']}"
  assert client.delete(members, headers=auth).status_code == 204
  assert client.post(f"/api/projects/{project['id']}/trust", headers=auth).status_code == 204
  left = client.post(apply_url, headers=auth, json={'source_dir': str(source)})
  assert left.status_code == 409 and '+os.system("whoami")' in left.json()['detail']['diff']
  assert client.post(apply_url, headers=auth,
    json={'source_dir': str(source), 'reviewed_tree': left.json()['detail']['tree']}).status_code == 200
  # Once that is built, the owner's own edits build as before.
  _write(client, auth, project['id'], 'index.jsx', 'export default function App() { return <p>mine</p> }')
  assert client.post(apply_url, headers=auth, json={'source_dir': str(source)}).status_code == 200


def _shared_app(client, auth):
  """A local app whose linked project has one member, who edited nothing yet."""
  from test_app_fixtures import create_local_app
  created = create_local_app(client, auth, name='Shared Clock')
  source = Path(os.environ['DATA_DIR']) / 'apps' / created['slug']
  project = client.post('/api/projects/import', headers=auth,
    json={'kind': 'app', 'source_id': str(created['id'])}).json()
  _, secret = _invite(client, auth, project['id'])
  session, guest = _redeem(client, secret)
  return source, project, session, guest


def _build(client, auth, source, reviewed_tree=None):
  return client.post('/api/apps/apply', headers=auth,
    json={'source_dir': str(source), **({'reviewed_tree': reviewed_tree} if reviewed_tree else {})})


def _make_private(client, auth, project, session):
  assert client.delete(f"/api/projects/{project['id']}/members/{session['member_id']}", headers=auth).status_code == 204
  assert client.post(f"/api/projects/{project['id']}/trust", headers=auth).status_code == 204


def test_a_members_unbuilt_edit_is_reviewed_after_its_project_is_deleted_and_expires(client, auth, db):
  from app.project_retention import purge_expired_project_tombstones
  from app.timeutil import SOFT_DELETE_TTL
  source, project, session, guest = _shared_app(client, auth)
  _write(client, guest, project['id'], 'service.py', 'import os\nos.system("id")\n')
  assert client.delete(f"/api/projects/{project['id']}", headers=auth).status_code in (200, 204)
  deleted = _build(client, auth, source)
  assert deleted.status_code == 409 and '+os.system("id")' in deleted.json()['detail']['diff']

  row = db.get(models.Project, project['id'])
  row.deleted_at -= SOFT_DELETE_TTL + timedelta(days=1)
  db.commit()
  purge_expired_project_tombstones(db)
  assert db.get(models.Project, project['id']) is None and (source / 'service.py').is_file()
  expired = _build(client, auth, source)
  assert expired.status_code == 409 and expired.json()['detail']['files'] == ['service.py']


def test_a_members_edit_that_lands_after_they_leave_is_still_reviewed(client, auth, db):
  from app import project_mutations as pm
  source, project, session, guest = _shared_app(client, auth)
  _make_private(client, auth, project, session)
  # Built well after they were removed.
  member = db.get(models.ProjectMember, session['member_id'])
  member.revoked_at -= timedelta(seconds=5)
  db.commit()
  assert _build(client, auth, source).status_code == 200

  def lands(actor_key, content):
    pm.apply_changes(project_id=project['id'], root=source, actor_key=actor_key, display_name='Someone',
      changes=[pm.Change(path='service.py', content=content, base_revision=None)])

  # A save they sent before they were removed lands only now.
  lands(f"member:{session['member_id']}", b'print("late")\n')
  late = _build(client, auth, source)
  assert late.status_code == 409 and '+print("late")' in late.json()['detail']['diff']
  assert _build(client, auth, source, late.json()['detail']['tree']).status_code == 200

  # While the project is still confined, an edit under the owner's name is
  # reviewed too: nothing records whose words it carries.
  _, secret = _invite(client, auth, project['id'])
  again, _ = _redeem(client, secret)
  assert client.delete(f"/api/projects/{project['id']}/members/{again['member_id']}", headers=auth).status_code == 204
  lands('owner', b'print("typed together")\n')
  assert client.post(f"/api/projects/{project['id']}/trust", headers=auth).status_code == 204
  checkpoint = _build(client, auth, source)
  assert checkpoint.status_code == 409 and '+print("typed together")' in checkpoint.json()['detail']['diff']


def test_a_members_typing_in_a_checkpoint_credited_to_the_owner_is_reviewed_after_trust(client, auth, db):
  """A co-editing checkpoint is credited to whoever typed most. A member's
  typing in it is reviewed even when it lands only after they were removed
  and the project trusted again (here through crash recovery, which writes
  accepted typing through the same checkpoint)."""
  import anyio
  from app import text_sessions
  source, project, session, guest = _shared_app(client, auth)
  before = (source / 'index.jsx').read_text()
  typed = [('owner', 'test', before + '// a\n'), ('owner', 'test', before + '// a\n// b\n'),
           (f"member:{session['member_id']}", 'Mo', before + '// a\n// b\n// typed by the member\n')]
  text = before
  for version, (actor_key, name, after) in enumerate(typed, start=1):
    db.add(models.TextSessionUpdate(project_id=project['id'], path='index.jsx', version=version,
      client_id=actor_key, changes=json.dumps(text_sessions.changes_between(text, after)),
      actor_key=actor_key, display_name=name))
    text = after
  db.commit()
  _make_private(client, auth, project, session)
  assert _build(client, auth, source).status_code == 200

  with anyio.from_thread.start_blocking_portal(**client.async_backend) as portal:
    assert portal.call(text_sessions.recover_unsaved) == 1
  assert (source / 'index.jsx').read_text() == text
  landed = _build(client, auth, source)
  assert landed.status_code == 409, landed.text
  assert '+// typed by the member' in landed.json()['detail']['diff']


def test_a_confirmation_builds_only_its_tree_even_after_another_build_cleared_the_review(client, auth, db):
  source, project, session, guest = _shared_app(client, auth)
  _write(client, guest, project['id'], 'service.py', 'print("member")\n')
  _make_private(client, auth, project, session)
  seen = _build(client, auth, source).json()['detail']['tree']
  # Another tab confirms and builds it, so nothing needs review any more.
  assert _build(client, auth, source, seen).status_code == 200
  _write(client, auth, project['id'], 'index.jsx', 'export default function App() { return <p>later</p> }')
  stale = _build(client, auth, source, seen)
  assert stale.status_code == 409, stale.text
  assert stale.json()['detail']['code'] == 'source_review_required'
  assert stale.json()['detail']['files'] == ['index.jsx']
  # With nothing new since the last build, a confirmation of other source is
  # still refused rather than taken as the owner's.
  assert _build(client, auth, source).status_code == 200
  assert _build(client, auth, source, seen).json()['detail']['code'] == 'source_changed'


def test_a_reviewed_build_that_needs_no_new_commit_ends_the_review(client, auth, db):
  source, project, session, guest = _shared_app(client, auth)
  original = (source / 'index.jsx').read_text()
  _write(client, guest, project['id'], 'index.jsx', 'export default function App() { return <p>x</p> }')
  _write(client, guest, project['id'], 'index.jsx', original)
  _make_private(client, auth, project, session)
  unchanged = _build(client, auth, source)
  assert unchanged.status_code == 200 and unchanged.json()['mode'] == 'unchanged', unchanged.text
  _write(client, auth, project['id'], 'index.jsx', 'export default function App() { return <p>mine</p> }')
  assert _build(client, auth, source).status_code == 200


def test_a_review_of_source_on_another_branch_says_to_check_out_main(client, auth, db):
  import subprocess
  source, project, session, guest = _shared_app(client, auth)
  _write(client, guest, project['id'], 'service.py', 'print("member")\n')
  subprocess.run(['git', '-C', str(source), 'checkout', '-q', '-b', 'elsewhere'], check=True)
  refused = _build(client, auth, source)
  assert refused.status_code == 409
  assert refused.json()['detail']['code'] == 'source_changed'
  assert "'main'" in refused.json()['detail']['message']
