"""The mini-app UI check warns about drift from the Möbius look and never fails."""

from app.app_ui_check import check_ui


def _messages(tree):
  return [finding.message for finding in check_ui(tree)]


def test_a_kit_app_with_theme_variables_has_no_warnings():
  tree = {"index.jsx": """import { AppShell, AppHeader, SearchField } from '@mobius/ui'
const CSS = `.my-board { background: var(--surface, #171717); color: var(--text); font-size: 13px; }`
export default function App() {
  const toast = null
  return <AppShell header={<AppHeader title="Board" />}><SearchField placeholder="Search cards" /></AppShell>
}
"""}
  assert _messages(tree) == []


def test_raw_colours_small_text_and_hand_built_parts_are_named_with_their_kit_part():
  tree = {"index.jsx": """import { Sparkle } from '@openai/apps-sdk-ui/components/Icon'
const CSS = `.x { color: #ff0000; font-size: 10px; }`
export default function App() {
  return <div><input type="search" /><div role="tablist" /><dialog open /><Sparkle /></div>
}
"""}
  text = "\n".join(_messages(tree))
  assert "does not use @mobius/ui" in text
  assert "raw colour `#ff0000`" in text
  assert "10px text" in text
  assert "`SearchField`" in text and "`Tabs`" in text and "Modal / BottomSheet" in text
  assert "Sparkle mark means the agent is thinking" in text


def test_marked_domain_colours_comments_and_tests_are_left_alone():
  tree = {
    "index.jsx": """import { Card } from '@mobius/ui'
// #123456 in a comment is not a colour on screen
const TEAM = '#e11d48' // mobius-ui: allow (club colour)
export default function App() { return <Card title="x" /> }
""",
    "tests/app.test.mjs": "const bad = '#000'; '<dialog>'",
  }
  assert _messages(tree) == []


def test_repeated_findings_are_capped_with_a_count():
  tree = {"index.jsx": "import { Card } from '@mobius/ui'\n" + "\n".join(f"const c{i} = '#00000{i}'" for i in range(6))}
  messages = _messages(tree)
  assert sum("raw colour" in m for m in messages) == 3
  assert any("3 more `colour` warning(s)" in m for m in messages)


def test_links_entities_and_numbers_are_not_colours():
  tree = {"index.jsx": """import { Card } from '@mobius/ui'
const CSS = `.x { border: 1px solid #333; }`
export default function App() { return <Card title="Order #123"><a href="#add">It&#039;s</a></Card> }
"""}
  messages = _messages(tree)
  assert len(messages) == 1 and "raw colour `#333`" in messages[0]


def test_vendored_files_are_skipped_and_a_canvas_app_can_opt_out():
  tree = {
    "index.jsx": "// mobius-ui: allow (the game draws its own board)\nexport default function App() { return <canvas /> }\n",
    "lib/three.min.js": "const c = '#ff0000'",
    "public/sprite.js": "const c = '#ff0000'",
  }
  assert _messages(tree) == []
