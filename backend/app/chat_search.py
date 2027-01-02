"""Search chat titles and conversation prose through derived entries.

``chat_search_entries`` holds one row per non-empty title (seq -1) and one
per prose transcript row, with an external-content FTS5 index. Schema
triggers keep it current for every writer in the same transaction as the
change (schema_baseline); search itself never writes.
Which rows are prose is decided by transcript_rows.attributes. Drawer
visibility is applied here, at query time, from the chat's current columns.
"""

import json
import re
import unicodedata
from itertools import islice
from types import SimpleNamespace

from sqlalchemy import text as sql
from sqlalchemy.orm import Session

from app import chat_authors, chat_visibility
from app.chat_message_content import strip_upload_augmentation

# Private-use sentinels around snippet matches. The API converts them to a
# JSON-friendly form; they can never collide with real transcript text.
_MARK_OPEN = "\ue000"
_MARK_CLOSE = "\ue001"


def _fts_query(tokens: list[str], raw_query: str) -> str:
  """Build the FTS5 candidate query for NFC ``tokens`` of ``raw_query``.

  The index keeps each document's stored spelling. ``unicode61
  remove_diacritics 2`` already folds a composed and a decomposed Latin
  spelling of ``Réunion`` to one token, so Latin text needs only
  the NFC comparison in ``_chat_hit``. The per-word ``OR "<NFD>"`` and the
  mixed-spelling branch exist for scripts whose decomposed form the tokenizer
  does not fold, such as Hangul syllables versus their jamo. Keep them: they
  find those documents without reindexing every stored transcript.
  """
  def conjunction(words: list[str], *, include_decomposed: bool) -> str:
    clauses = []
    for index, token in enumerate(words):
      suffix = "*" if index == len(words) - 1 else ""
      exact = f'"{token}"{suffix}'
      decomposed = unicodedata.normalize("NFD", token) if include_decomposed else token
      clauses.append(
        exact if token == decomposed else f'({exact} OR "{decomposed}"{suffix})'
      )
    return " AND ".join(clauses)

  query = conjunction(tokens, include_decomposed=True)
  # A query typed with some letters composed and others decomposed (Hangul
  # pasted from mixed sources) matches a document stored with that same
  # mixture only through its own spelling. A wholly NFC or NFD query is
  # already covered above; ``\w+`` would also split a decomposed Latin query
  # at its combining marks, which only adds candidates that comparison discards.
  if raw_query not in (
    unicodedata.normalize("NFC", raw_query),
    unicodedata.normalize("NFD", raw_query),
  ):
    original = _query_tokens(raw_query)
    if original:
      query = f"({query}) OR ({conjunction(original, include_decomposed=False)})"
  return query


def _query_tokens(raw: str) -> list[str]:
  return re.findall(r"\w+", raw, flags=re.UNICODE)


def _token_patterns(tokens: list[str]) -> list[re.Pattern[str]]:
  patterns = []
  for index, token in enumerate(tokens):
    escaped = re.escape(token)
    if index == len(tokens) - 1:
      escaped = rf"(?<!\w){escaped}\w*"
    else:
      escaped = rf"(?<!\w){escaped}(?!\w)"
    patterns.append(re.compile(escaped, flags=re.IGNORECASE | re.UNICODE))
  return patterns


def _match_spans(
  text: str,
  patterns: list[re.Pattern[str]],
) -> list[tuple[int, int]]:
  spans: list[tuple[int, int]] = []
  for pattern in patterns:
    before = len(spans)
    spans.extend(match.span() for match in pattern.finditer(text))
    if len(spans) == before:
      return []
  return sorted(set(spans))


def _snippet(
  text: str,
  spans: list[tuple[int, int]],
  width: int = 180,
) -> str:
  """Build one sentinel-marked excerpt around the first matching span."""
  first_start = spans[0][0]
  start = max(0, first_start - width // 3)
  end = min(len(text), start + width)
  start = max(0, end - width)
  pieces = ["…"] if start else []
  cursor = start
  for span_start, span_end in spans:
    if span_start >= end:
      break
    if span_start < cursor or span_end > end:
      continue
    pieces.extend((
      text[cursor:span_start],
      _MARK_OPEN,
      text[span_start:span_end],
      _MARK_CLOSE,
    ))
    cursor = span_end
  pieces.append(text[cursor:end])
  if end < len(text):
    pieces.append("…")
  return "".join(pieces)


def _matching_chats(db: Session, fts_query: str):
  """Yield the owner's chats with a candidate entry, most recently active first.

  Each carries the positions of its candidate entries, never their text: a short
  prefix such as ``s`` matches nearly every message stored, and reading them
  all is what made search take many seconds. The unary ``+`` keeps SQLite from
  fetching every candidate's row by id to learn its chat; the (chat_id, seq)
  index answers that alone, with far less disk reading.
  """
  chats = db.execute(
    sql(
      "SELECT chat.id, chat.title, "
      "COALESCE(CAST(COALESCE(chat.activity_at, chat.updated_at) AS TEXT), '') AS last_active, "
      "chat.archived_at IS NOT NULL AS archived, chat.agent_settings_json, "
      "chat.created_by_app_id, json_group_array(e.seq) AS seqs "
      "FROM chats chat JOIN chat_search_entries e ON e.chat_id = chat.id "
      "WHERE chat.deleted_at IS NULL AND +e.id IN ("
      "SELECT rowid FROM chat_search_entries_fts "
      "WHERE chat_search_entries_fts MATCH :query) "
      # A project member's own chats are theirs alone (project_guest_chats).
      "AND chat.id NOT IN (SELECT chat_id FROM project_guest_chats) "
      "GROUP BY chat.id ORDER BY last_active DESC, chat.id DESC"
    ).execution_options(stream_results=True, max_row_buffer=256),
    {"query": fts_query},
  )
  # Hidden app and helper chats never match.
  return (
    chat for chat in chats
    if _in_owner_drawer(chat.agent_settings_json, chat.created_by_app_id)
  )


def _in_owner_drawer(settings: str | None, app_id: int | None) -> bool:
  # Raw JSON-column text, decoded as the ORM's JSON type would.
  return chat_visibility.visible_in_owner_drawer(SimpleNamespace(
    agent_settings_json=None if settings is None else json.loads(settings),
    created_by_app_id=app_id,
  ))


def _entries(db: Session, chat_id: str, seqs: str):
  """Stream ``(seq, ts, role, text)`` of one chat's candidate entries.

  By position, not entry id: a message rewritten since the chats were listed
  has a new entry, whose id may differ, at the same position.
  """
  rows = db.execute(
    sql(
      # Raw bytes: json_extract renders an escaped lone surrogate as bytes
      # that are not UTF-8, which the driver would refuse to decode.
      "SELECT seq, ts, role, CAST(text AS BLOB) FROM chat_search_entries "
      "WHERE chat_id = :chat_id AND seq IN (SELECT value FROM json_each(:seqs))"
    ).execution_options(stream_results=True, max_row_buffer=16),
    {"chat_id": chat_id, "seqs": seqs},
  )
  for seq, ts, role, raw in rows:
    text = bytes(raw).decode("utf-8", "replace")
    if role == "user":
      # The index still holds the hidden upload manifest; never match or
      # show it. A chat matched only there gets no spans and is dropped.
      text = strip_upload_augmentation(text)
    yield seq, ts, role, text


def _iso_timestamp(stored: str) -> str | None:
  """Convert a CAST-to-text timestamp to ISO 8601, or None when absent.

  Both backends serialize the naive-UTC datetime space-separated
  ('YYYY-MM-DD HH:MM:SS.ffffff'); the shell's relative-time formatter — and
  Safari's stricter ``Date.parse`` — need the 'T' separator. Empty text means
  the chat carried neither an ``activity_at`` nor an ``updated_at`` value.
  """
  if not stored:
    return None
  return stored.replace(" ", "T", 1)


def _chat_hit(chat, entries, patterns: list[re.Pattern[str]]) -> dict | None:
  """Describe one chat by its best matching message, or None without a match.

  The best message has the most matching words, the earliest winning a tie.
  A chat matched only by its title has no snippet or jump target.
  """
  matched = False
  best = None
  for seq, ts, role, text in entries:
    # FTS already admits equivalent spellings. Use the same Unicode form
    # for the exact comparison and the displayed snippet, without changing
    # the original transcript or its reveal anchor.
    text = unicodedata.normalize("NFC", text)
    spans = _match_spans(text, patterns)
    if not spans:
      continue
    matched = True
    if seq < 0:
      continue
    if best is None or (len(spans), -seq) > (len(best[4]), -best[0]):
      best = (seq, ts, role, text, spans)
  if not matched:
    return None
  snippet = anchor_key = author_at = None
  if best is not None:
    seq, ts, role, text, spans = best
    snippet = _snippet(text, spans)
    anchor_key = f"{role}-{ts if ts is not None else seq}"
    author_at = seq if role == "user" else None
  return {
    "id": chat.id,
    "title": chat.title,
    "snippet": snippet,
    "anchor_key": anchor_key,
    "last_active": _iso_timestamp(chat.last_active),
    # Archived chats stay findable; the shell labels them.
    "archived": bool(chat.archived),
    # Resolved by the caller: who wrote a person's matching message.
    "_author_at": author_at,
  }


def search(db: Session, raw_query: str, limit: int = 20) -> list[dict]:
  """Return the ``limit`` most recently active matching chats, newest first.

  Every hit already contains all the query's words, so recency alone orders
  them: counting words would let old verbose chats crowd out recent exact
  ones. It also means the search can stop at ``limit`` hits without reading
  the text of any older chat.
  """
  tokens = _query_tokens(unicodedata.normalize("NFC", raw_query))
  if not tokens or limit <= 0:
    return []
  patterns = _token_patterns(tokens)
  hits = (
    _chat_hit(chat, _entries(db, chat.id, chat.seqs), patterns)
    for chat in _matching_chats(db, _fts_query(tokens, raw_query))
  )
  newest = list(islice((hit for hit in hits if hit is not None), limit))
  return [_with_author(db, hit) for hit in newest]


def _with_author(db: Session, hit: dict) -> dict:
  """Name the author of a matching message in a shared chat, so an agent
  reading search never takes a guest's words, or their agent's, for the owner's
  (``chat_authors``). Other hits are unchanged."""
  from app import transcript_rows
  seq = hit.pop("_author_at", None)
  if seq is None:
    return hit
  mark = chat_authors.speaker(transcript_rows.at(db, hit["id"], seq))
  if mark is not None:
    hit["author"] = {"role": mark["role"], "handle": mark["handle"]}
  return hit
