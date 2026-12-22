"""Settings › Google shows the email writing style skill, whoever wrote it."""

from pathlib import Path

import pytest

from app.config import get_settings

STYLE = "/api/google-connection/email-style"
# The file name identifies the skill: an agent may word the frontmatter its own way.
GUIDE = "---\nname: Email style\ndescription: How the owner writes email.\n---\n\n# Email writing style\n\n- \"A sample sentence.\"\n"


@pytest.fixture
def skills_dir():
  root = Path(get_settings().data_dir) / "shared" / "skills"
  root.mkdir(parents=True, exist_ok=True)
  return root


def test_no_saved_style_is_offered_as_none(client, auth):
  assert client.get(STYLE, headers=auth).json() == {"status": "none"}


@pytest.mark.parametrize("saved_as", ["email-writing-style.md", "email-writing-style/SKILL.md"])
def test_a_saved_style_is_shown_in_either_skill_shape(client, auth, skills_dir, saved_as):
  path = skills_dir / saved_as
  path.parent.mkdir(exist_ok=True)
  path.write_text(GUIDE)
  assert client.get(STYLE, headers=auth).json() == {"status": "ready", "content": GUIDE}


def test_a_style_that_cannot_be_read_is_said_plainly(client, auth, skills_dir):
  (skills_dir / "email-writing-style.md").mkdir()
  refused = client.get(STYLE, headers=auth)
  assert refused.status_code == 500 and refused.json()["detail"] == "Could not read your email writing style."


def test_the_style_needs_a_signed_in_owner(client):
  assert client.get(STYLE).status_code == 401
