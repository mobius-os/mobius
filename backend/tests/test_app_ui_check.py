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


def _kit(body, css=""):
  return {"index.jsx": f"import {{ Popover }} from '@mobius/ui'\nconst CSS = `{css}`\nexport default function App() {{ return <>{body}</> }}\n"}


def test_the_usual_ways_of_writing_a_hand_built_part_are_seen():
  cases = {
    "`SearchField`": '<input value={q} onChange={e => setQ(e.target.value)} placeholder="Search" />',
    "10px text": "<p style={{ fontSize: 10 }}>Late</p>",
    "`Select`": '<select className="x"><option>A</option></select>',
    "`DropdownMenu`": '<div onKeyDown={e => move(e)}\n role="menu" />',
    "`useToast`": "<div className={`toast ${tone}`} />",
    "Modal / BottomSheet": '{/* <dialog> */}<dialog open /> {/* mobius-ui: allow */}\n<dialog open />',
    "raw colour `#ff0000`": '<input type="file" accept="image/*" /><p style={{ color: \'#ff0000\' }} />{/* end */}',
  }
  for expected, body in cases.items():
    messages = _messages(_kit(body))
    assert len(messages) == 1 and expected in messages[0], (body, messages)


def test_correct_code_is_left_alone():
  for body in (
    '<Popover role="dialog" /><Popover role="menu" /><Select options={days} />',
    "<p>Merged (#123)</p><p title=\"#2999\">Orders: #123, #456</p>",
    "<p style={{ color: 'var(--text)' }}>{label}</p>{tag('red', '#123')}",
    "<p className={toast ? 'a' : 'b'} style={{ fontSize: 13 }} />",
    "<p>It's fine</p>{/* don't warn about <dialog> */}",
  ):
    assert _messages(_kit(body)) == [], body
  css = ".s { font-size:0; box-shadow: 0 -8px 32px rgba(0, 0, 0, 0.3); } .s::backdrop { background: rgb(0 0 0 / 50%); }"
  assert _messages(_kit("<p />", css)) == []


def test_short_digit_colours_are_seen_where_a_colour_is_written():
  for css in ("color:#333", "border: 1px solid #333", "background: linear-gradient(#000, #111)", "--line: #333"):
    assert "raw colour" in "".join(_messages(_kit("<p />", f".x {{ {css}; }}"))), css
  for body in ('<path stroke="#333" />', "<p style={{ backgroundColor: '#333' }} />"):
    assert "raw colour `#333`" in "".join(_messages(_kit(body))), body


def test_a_colour_is_told_from_an_id_that_spells_one():
  for code in ("const C = { grid: '#e5e5e5' }", "const C = { solid: '#ff0000', }", "const C = { invalid: '#ff0000' }"):
    assert "raw colour" in "".join(_messages(_kit(f"{{() => {{ {code} }}}}"))), code
  assert "raw colour `#cccccc`" in "".join(_messages(_kit('<Chart grid="#cccccc" />')))
  for css in (".x { color:#fab; }", ".x { background: linear-gradient(#fab 0%, #add) }"):
    assert "raw colour" in "".join(_messages(_kit("<p />", css))), css
  css = "#fab { position: fixed; } #feed .row { gap: 8px; } #fab:hover { opacity: 1; } .x { mask: url(#fade); }"
  assert _messages(_kit("<p />", css)) == []
  for body in (
    "<a href=\"#add\">Add</a><Link to='#feed' />",
    "<p>{location.hash === '#add' ? 1 : 2}{document.querySelector('#fab')?.id}{el.closest('#feed')?.id}</p>",
  ):
    assert _messages(_kit(body)) == [], body


def test_an_app_without_the_kit_is_named_by_its_entry_and_not_told_to_convert():
  finding = check_ui({"api.js": "export const a = 1", "index.jsx": "export default () => null"}, "index.jsx")[0]
  assert finding.path == "index.jsx"
  assert "leave an existing app's look alone" in finding.message
