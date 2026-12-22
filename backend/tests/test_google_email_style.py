"""Settings › Google: a private email writing style learned from sent Gmail on the owner's click.

The style keeps only fixed sentences picked by measurements, never mail text;
the sample is bounded and read through the Gmail MCP server with the owner's
own grant, and a skill Möbius did not write is never replaced.
"""

import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from tests.test_google_connection import _REAL_ASYNC_CLIENT, AUTH, GMAIL, FakeGoogle, _connect, _consent, vault  # noqa: F401

from app import connectors as core
from app import models, skills
from app.routes import google_email_style as style

STYLE = "/api/google-connection/email-style"


def sent(body, **fields):
  return {"labelIds": ["SENT"], "plaintextBody": body, **fields}


def test_the_style_holds_no_mail_text_or_correspondents():
  messages = [sent(f"Hi Recipient{i},\n\nThe sample project detail follows tomorrow.\n\nThanks\n\n"
                   f"On Monday Someone <someone@example.org> wrote:\n> quoted sample text {i}") for i in range(5)]
  generated = style._infer(messages)
  assert generated.startswith(style.HEADER)
  for private in ("someone@example.org", "sample project detail", "quoted sample text", "Recipient"):
    assert private not in generated
  assert "A simple greeting is common" in generated
  assert "A brief sign-off is common" in generated


def test_a_sign_off_followed_by_a_name_still_counts():
  messages = [sent(f"Hello,\n\nThe sample notes for item {i} are attached.\n\nBest regards,\nSample Name") for i in range(4)]
  assert "A brief sign-off is common" in style._infer(messages)
  assert "Do not add contractions" in style._infer([sent("Hello,\n\nThe team's sample notes are attached.")] * 4)


def test_only_the_owners_own_words_are_measured():
  assert style._own_text(sent("Hello there,\n\nA complete original sentence.\n-- \nSignature line")) == (
    "Hello there,\n\nA complete original sentence.")
  wrapped = "Thanks for the note.\n\nThanks\n\nOn Mon, Dec 1, 2026 at 10:00 Sample Sender <\nsender@example.org> wrote:\n> quoted"
  assert style._own_text(sent(wrapped)) == "Thanks for the note.\n\nThanks"
  assert style._own_text(sent("Hi,\n\nA complete original sentence.", originalMessageId="forwarded")) == ""
  assert style._own_text({"labelIds": ["INBOX"], "plaintextBody": "Hi,\n\nA complete original sentence."}) == ""


def test_too_few_usable_messages_make_no_generic_skill():
  with pytest.raises(HTTPException) as error:
    style._infer([sent("A complete sentence in sent mail.")] * 3)
  assert error.value.status_code == 422


@pytest.mark.parametrize("value", [3, 201, True, 4.5, "100"])
def test_the_sample_size_is_a_whole_number_in_range(value):
  with pytest.raises(ValidationError):
    style.StyleRequest(sample_size=value)


@pytest.mark.asyncio
async def test_sampling_reads_at_most_the_chosen_count_a_few_at_a_time():
  searches, reads = [], []
  in_flight = peak = 0

  async def call(name, arguments):
    nonlocal in_flight, peak
    if name == "search_threads":
      assert arguments["query"] == "in:sent" and arguments["view"] == "THREAD_VIEW_METADATA_ONLY"
      page = len(searches)
      assert arguments.get("pageToken") == (str(page) if page else None)
      searches.append(page)
      messages = [{"id": str(n), "labelIds": ["SENT"]} for n in range(24 * page, 24 * page + 25)]
      return {"structuredContent": {"threads": [{"messages": [{"id": "inbox", "labelIds": ["INBOX"]}, *messages]}],
                                    "nextPageToken": str(page + 1)}}
    assert name == "get_message" and arguments["messageFormat"] == "PLAIN_TEXT"
    reads.append(arguments["messageId"])
    in_flight += 1
    peak = max(peak, in_flight)
    await asyncio.sleep(0)
    in_flight -= 1
    return {"content": [{"type": "text", "text": json.dumps({"id": arguments["messageId"], **sent("A sentence.")})}]}

  result = await style._sample_messages(call, 100)
  assert len(searches) == 5  # 24 new ids a page, one repeated across pages
  assert reads == [str(n) for n in range(100)]
  assert [message["id"] for message in result] == reads
  assert 1 < peak <= style.FETCH_BATCH_SIZE


@pytest.mark.asyncio
async def test_one_failed_read_cancels_the_rest_of_its_batch():
  cancelled = []

  async def call(name, arguments):
    if name == "search_threads":
      return {"structuredContent": {"threads": [{"messages": [{"id": str(n), "labelIds": ["SENT"]} for n in range(6)]}]}}
    if arguments["messageId"] == "0":
      raise core.ConnectorError("Gmail failed.")
    try:
      await asyncio.sleep(10)
    except asyncio.CancelledError:
      cancelled.append(arguments["messageId"])
      raise

  with pytest.raises(ExceptionGroup):
    await style._sample_messages(call, 6)
  assert sorted(cancelled) == ["1", "2", "3", "4", "5"]


def test_a_skill_mobius_did_not_write_is_never_claimed(monkeypatch, tmp_path):
  path = tmp_path / "email-writing-style.md"
  monkeypatch.setattr(style, "_skill_path", lambda: path)
  assert style._existing() == {"status": "none"}
  path.write_text("# A style written by hand\n")
  assert style._existing()["status"] == "blocked"
  path.unlink()
  path.symlink_to(tmp_path / "elsewhere")
  assert style._existing()["status"] == "blocked"
  path.unlink()
  (tmp_path / "email-writing-style").mkdir()
  assert style._existing()["status"] == "blocked"
  (tmp_path / "email-writing-style").rmdir()
  path.write_bytes(b"\xff\xfe not text")
  assert style._existing()["status"] == "blocked"
  path.write_text(style.HEADER + "\n# Generated")
  assert style._existing()["status"] == "ready"
  listed = [item for item in skills.enumerate_skills(tmp_path) if item.name == style.SKILL_NAME]
  assert [item.description for item in listed] == [style.DESCRIPTION]


class SentMailGoogle(FakeGoogle):
  """Google whose Gmail server answers the two reads the style needs."""

  def __init__(self, count=6):
    super().__init__()
    self.count = count
    self.failure = None  # an httpx.Response Gmail answers every tool call with

  def handler(self, request):
    gmail = request.url.host == "gmailmcp.googleapis.com" and request.method == "POST"
    body = json.loads(request.content or b"{}") if gmail else {}
    if body.get("method") == "tools/call":
      name, arguments = body["params"]["name"], body["params"]["arguments"]
      self.tool_calls.append((name, request.headers.get("authorization")))
      if self.failure is not None:
        return self.failure
      if name == "search_threads":
        result = {"threads": [{"messages": [{"id": f"m{n}", "labelIds": ["SENT"]} for n in range(self.count)]}]}
      else:
        result = {"id": arguments["messageId"], **sent("Hi there,\n\nA complete original sentence.\n\nThanks")}
      return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": result}})
    return super().handler(request)


@pytest.fixture
def google(monkeypatch, vault):  # noqa: F811
  fake = SentMailGoogle()
  monkeypatch.setattr(core, "_safe_endpoint", lambda url: (url, httpx.URL(url).host, httpx.URL(url).host))
  monkeypatch.setattr(core.httpx, "AsyncClient", lambda **kwargs: _REAL_ASYNC_CLIENT(
    transport=httpx.MockTransport(fake.handler), timeout=kwargs.get("timeout"), follow_redirects=False,
  ))
  return fake


def _signed_in(client, auth, google, granted):
  started = _connect(client, auth).json()
  assert _consent(client, google, started["authorize_url"], "code-1", granted=granted).status_code == 200


def test_learning_reads_sent_gmail_once_and_saves_only_the_style(client, auth, google):
  assert client.post(STYLE, headers=auth, json={"sample_size": 4}).status_code == 409  # not connected
  _signed_in(client, auth, google, f"openid email {AUTH}gmail.readonly")
  offered = client.get(STYLE, headers=auth).json()
  assert offered == {"status": "none", "sample": {"default": 100, "min": 4, "max": 200}}

  learned = client.post(STYLE, headers=auth, json={"sample_size": 5})
  assert learned.status_code == 200, learned.text
  assert learned.json()["status"] == "ready"
  calls = [name for name, _token in google.tool_calls]
  assert calls == ["search_threads", *["get_message"] * 5]
  assert all(token == "Bearer access-1" for _name, token in google.tool_calls)
  saved = style._skill_path().read_text()
  assert style._skill_path().stat().st_mode & 0o777 == 0o664  # editable like every shared skill
  assert saved == learned.json()["content"] and "complete original sentence" not in saved
  assert style.SKILL_NAME in (style._skill_path().parent / skills.INDEX_FILENAME).read_text()

  # Ready: a second click returns the saved skill without reading Gmail again.
  assert client.post(STYLE, headers=auth, json={"sample_size": 5}).json()["status"] == "ready"
  assert len(google.tool_calls) == 6


@pytest.mark.parametrize("failure", [
  httpx.Response(200, json={"jsonrpc": "2.0", "id": 2, "result": {
    "isError": True, "content": [{"type": "text", "text": "Subject: mail-marker"}]}}),
  httpx.Response(500, text="mail-marker"),
])
def test_gmail_error_text_never_reaches_the_owner_or_the_skill(client, auth, google, failure):
  _signed_in(client, auth, google, f"openid email {AUTH}gmail.readonly")
  google.failure = failure
  refused = client.post(STYLE, headers=auth, json={"sample_size": 4})
  assert refused.status_code == 502 and "mail-marker" not in refused.text
  assert not style._skill_path().exists()


def test_nothing_is_saved_when_google_signs_out_during_the_read(client, auth, google, monkeypatch):
  from app.database import SessionLocal

  _signed_in(client, auth, google, f"openid email {AUTH}gmail.readonly")

  async def read_then_sign_out(_token, _limit):
    with SessionLocal() as session:
      session.query(models.Connector).filter_by(url=GMAIL).one().capability_id = "signed-out"
      session.commit()
    return [sent("Hi there,\n\nA complete original sentence.\n\nThanks")] * 5

  monkeypatch.setattr(style, "_sent_messages", read_then_sign_out)
  refused = client.post(STYLE, headers=auth, json={"sample_size": 5})
  assert refused.status_code == 409, refused.text
  assert not style._skill_path().exists()


def test_learning_needs_a_gmail_permission_that_reads_mail(client, auth, google):
  _signed_in(client, auth, google, f"openid email {AUTH}gmail.compose")
  refused = client.post(STYLE, headers=auth, json={"sample_size": 4})
  assert refused.status_code == 409 and "Read permission" in refused.json()["detail"]
  assert google.tool_calls == []


def test_only_the_owner_in_person_can_start_learning(client, auth, owner_token, google, db):
  from tests.test_external_owner_controls import _external_control_auth

  _signed_in(client, auth, google, f"openid email {AUTH}gmail.readonly")
  auths, _app_id = _external_control_auth(client, owner_token, db)
  for caller in ("top_level", "delegated", "app"):
    refused = client.post(STYLE, headers=auths[caller], json={"sample_size": 4})
    assert refused.status_code == 403, (caller, refused.text)
  assert google.tool_calls == []
