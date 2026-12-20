"""visual-testing: its network recipe never prints a credential, and the split
between the core file and visual-testing-advanced.md stays lossless and small."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

SKILL = (
  Path(__file__).resolve().parents[2]
  / "backend" / "scripts" / "seed-skills" / "visual-testing-advanced.md"
)


def _safe_har_recipe() -> str:
  text = SKILL.read_text(encoding="utf-8")
  warning = text.index("**Network output contains credentials.**")
  match = re.compile(r"```bash\n(.*?)```", re.S).search(text, warning)
  assert match, "the credentials warning must be followed by its safe recipe"
  return match.group(1)


def test_har_summary_recipe_shows_requests_without_printing_credentials(tmp_path):
  secrets = ["FAKE-HEADER-SECRET", "FAKE-COOKIE-SECRET", "FAKE-QUERY-SECRET",
             "FAKE-SETCOOKIE-SECRET", "FAKE-REQUEST-BODY-SECRET",
             "FAKE-RESPONSE-BODY-SECRET"]
  har = {"log": {"entries": [{
    "startedDateTime": "2026-12-08T00:00:00Z",
    "time": 42.6,
    "request": {
      "method": "GET",
      "url": f"https://mobius.example/api/apps/7/frame?token={secrets[2]}",
      "headers": [
        {"name": "Authorization", "value": f"Bearer {secrets[0]}"},
        {"name": "Cookie", "value": f"session={secrets[1]}"},
      ],
      "postData": {"mimeType": "application/json",
                   "text": json.dumps({"password": secrets[4]})},
    },
    "response": {
      "status": 200,
      "headers": [{"name": "Set-Cookie", "value": f"s={secrets[3]}"}],
      "content": {"mimeType": "application/json",
                  "text": json.dumps({"token": secrets[5]})},
    },
  }]}}
  (tmp_path / "app.har").write_text(json.dumps(har), encoding="utf-8")

  result = subprocess.run(
    ["bash", "-c", _safe_har_recipe()],
    env={**os.environ, "TMPDIR": str(tmp_path)},
    capture_output=True, text=True, check=True,
  )

  assert "GET 200 43 ms /api/apps/7/frame" in result.stdout
  assert "authorization" in result.stdout  # the header's presence, not its value
  for secret in secrets:
    assert secret not in result.stdout + result.stderr


SEEDS = SKILL.parent
CORE = SEEDS / "visual-testing.md"
# Every visual check and every mini-app build reads the core file in full, and
# it then stays in context for the rest of the chat. Rarely needed recipes
# belong in visual-testing-advanced.md behind a named trigger, not here.
CORE_MAX_BYTES = 19_500


def _paragraphs(text: str) -> list[str]:
  return [part.strip() for part in text.split("\n\n") if part.strip()]


def test_split_keeps_every_original_visual_testing_paragraph_exactly_once():
  """The split moved paragraphs verbatim; none was dropped, edited or doubled.

  A deliberate wording change to one of these paragraphs replaces its hash in
  the fixture; moving a paragraph between the two files needs no change.
  """
  fixture = Path(__file__).parent / "fixtures" / "visual_testing_paragraphs.json"
  expected = json.loads(fixture.read_text(encoding="utf-8"))["paragraph_sha256"]
  found: dict[str, int] = {}
  for path in (CORE, SKILL):
    for paragraph in _paragraphs(path.read_text(encoding="utf-8")):
      digest = hashlib.sha256(paragraph.encode("utf-8")).hexdigest()
      found[digest] = found.get(digest, 0) + 1

  missing = [index for index, digest in enumerate(expected) if digest not in found]
  doubled = [index for index, digest in enumerate(expected) if found.get(digest, 0) > 1]
  assert not missing, f"original paragraphs missing or reworded: {missing}"
  assert not doubled, f"original paragraphs present more than once: {doubled}"


def test_visual_testing_core_stays_within_its_byte_budget():
  size = len(CORE.read_bytes())
  assert size <= CORE_MAX_BYTES, (
    f"visual-testing.md is {size} bytes (budget {CORE_MAX_BYTES}); move rarely "
    "needed recipes to visual-testing-advanced.md behind a named trigger"
  )


def test_visual_testing_core_names_when_to_read_the_advanced_recipes():
  core = CORE.read_text(encoding="utf-8")
  advanced = SKILL.read_text(encoding="utf-8")

  assert "Read `visual-testing-advanced.md` too, in full, before any of these:" in core
  for trigger in ("`mouse`", "press-and-hold", "`mouse wheel`", "older messages",
                  "`agent-browser network`", "HAR", "hidden page", "fonts",
                  "full\n  Chrome"):
    assert trigger in core, trigger
  summary = next(p for p in _paragraphs(advanced) if not p.startswith("#"))
  assert len(summary.replace("\n", " ")) <= 300
  assert "visual-testing.md" in summary
