"""Search chat titles and conversation prose through derived entries.

``chat_search_entries`` holds one row per non-empty title (seq -1) and one
per prose transcript row, with an external-content FTS5 index. Schema
triggers keep it current for every writer in the same transaction as the
change (schema_baseline); search itself never writes.
Which rows are prose is decided by transcript_rows.attributes. Drawer
visibility is applied here, at query time, from the chat's current columns.
"""

import heapq
import json
import re
import unicodedata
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
  the NFC comparison in ``_rank_results``. The per-word ``OR "<NFD>"`` and the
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
  # at its combining marks, which only adds candidates that ranking discards.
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


def _candidate_rows(db: Session, fts_query: str):
  """Stream FTS candidates of live chats, grouped by chat and position."""
  return db.execute(
    sql(
      # Raw bytes: json_extract renders an escaped lone surrogate as bytes
      # that are not UTF-8, which the driver would refuse to decode.
      "SELECT e.chat_id, e.seq, e.ts, e.role, CAST(e.text AS BLOB), chat.title, "
      "CAST(COALESCE(chat.activity_at, chat.updated_at) AS TEXT), "
      "chat.archived_at IS NOT NULL, chat.agent_settings_json, chat.created_by_app_id "
      "FROM chat_search_entries_fts "
      "JOIN chat_search_entries e ON e.id = chat_search_entries_fts.rowid "
      "JOIN chats chat ON chat.id = e.chat_id "
      "WHERE chat.deleted_at IS NULL AND chat_search_entries_fts MATCH :query "
      # A project member's own chats are theirs alone (project_guest_chats).
      "AND chat.id NOT IN (SELECT chat_id FROM project_guest_chats) "
      "ORDER BY e.chat_id, e.seq"
    ).execution_options(stream_results=True, max_row_buffer=256),
    {"query": fts_query},
  )


def _in_owner_drawer(settings: str | None, app_id: int | None) -> bool:
  # Raw JSON-column text, decoded as the ORM's JSON type would.
  return chat_visibility.visible_in_owner_drawer(SimpleNamespace(
    agent_settings_json=None if settings is None else json.loads(settings),
    created_by_app_id=app_id,
  ))


def _visible_rows(rows):
  """Only chats in the owner's drawer; hidden app and helper chats never match."""
  # _candidate_rows orders by chat and sequence. A finished chat will
  # never be revisited, even when the query matches the entire drawer.
  previous_id = None
  visible = False
  for row in rows:
    chat_id, seq, ts, role, raw, title, active, archived, settings, app_id = row
    if chat_id != previous_id:
      previous_id = chat_id
      visible = _in_owner_drawer(settings, app_id)
    if visible:
      text = bytes(raw).decode("utf-8", "replace")
      if role == "user":
        # The index still holds the hidden upload manifest; never match or
        # show it. A chat matched only there gets no spans and is dropped.
        text = strip_upload_augmentation(text)
      yield (chat_id, seq, ts, role, text, title, active, archived)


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


def _rank_results(rows, tokens: list[str], limit: int) -> list[dict]:
  """Return matching chats recent-first with memory bounded by ``limit``.

  Candidate selection already requires every query token to occur in one
  visible title/message document. Counting the same words across a long chat
  therefore measures transcript length, not match quality, and used to let old
  verbose conversations crowd recent exact reports out of the result window.
  Recency owns ordering once that full-query relevance boundary is crossed.
  """
  patterns = _token_patterns(tokens)
  top_results = []
  current = None

  def finish(result) -> None:
    if result is None or result["match_count"] == 0:
      return
    rank = (result["last_active"], result["id"])
    if len(top_results) == limit and rank <= top_results[0][0]:
      return
    # Keep only the excerpt and jump target in the heap, not the winning
    # message body and every matching word position for each retained chat.
    best = result["best_prose"]
    if best is None:
      snippet = None
      anchor_key = None
    else:
      _count, negative_index, timestamp, role, doc_text, spans = best
      msg_idx = -negative_index
      snippet = _snippet(doc_text, spans)
      anchor_key = (
        f"{role}-{timestamp}" if timestamp is not None else f"{role}-{msg_idx}"
      )
    heapq.heappush(top_results, (rank, {
      "id": result["id"],
      "title": result["title"],
      "snippet": snippet,
      "anchor_key": anchor_key,
      "last_active": _iso_timestamp(result["last_active"]),
      # Archived chats stay findable; the shell labels them.
      "archived": result["archived"],
      # Resolved after ranking: who wrote a person's matching message.
      "_author_at": msg_idx if best is not None and role == "user" else None,
    }))
    if len(top_results) > limit:
      heapq.heappop(top_results)

  for (
    chat_id, msg_idx, timestamp, role, doc_text, title, active_text, archived,
  ) in rows:
    if current is None or current["id"] != chat_id:
      finish(current)
      current = {
        "id": chat_id,
        "title": title,
        "archived": bool(archived),
        "last_active": active_text or "",
        "match_count": 0,
        "best_prose": None,
      }
    # FTS already admits equivalent spellings. Use the same Unicode form
    # for the exact comparison and the displayed snippet, without changing
    # the original transcript or its reveal anchor.
    doc_text = unicodedata.normalize("NFC", doc_text)
    spans = _match_spans(doc_text, patterns)
    if not spans:
      continue
    current["match_count"] += 1
    if msg_idx < 0:
      continue
    candidate = (len(spans), -msg_idx, timestamp, role, doc_text, spans)
    if (
      current["best_prose"] is None
      or candidate[:2] > current["best_prose"][:2]
    ):
      current["best_prose"] = candidate
  finish(current)

  return [hit for _, hit in sorted(top_results, reverse=True)]


def search(db: Session, raw_query: str, limit: int = 20) -> list[dict]:
  """Return ranked chat hits with only the fields consumed by the shell."""
  tokens = _query_tokens(unicodedata.normalize("NFC", raw_query))
  if not tokens or limit <= 0:
    return []
  fts_query = _fts_query(tokens, raw_query)
  hits = _rank_results(_visible_rows(_candidate_rows(db, fts_query)), tokens, limit)
  return [_with_author(db, hit) for hit in hits]


def _with_author(db: Session, hit: dict) -> dict:
  """Name the author of a matching message in a shared chat, so an agent
  reading search never takes a guest's words for the owner's
  (``chat_authors``). Other hits are unchanged."""
  from app import transcript_rows
  seq = hit.pop("_author_at", None)
  if seq is None:
    return hit
  mark = chat_authors.of(transcript_rows.at(db, hit["id"], seq))
  if mark is not None:
    hit["author"] = {"role": mark["role"], "handle": mark["handle"]}
  return hit
