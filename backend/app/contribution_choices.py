"""Choices an autopilot round hands back to the owner, and the owner's picks.

A follow-up round that meets a review point it should not decide alone escalates
with up to five choices (``Choice``): each is a question with two or three
options, one of them the agent's recommendation. They are stored on the ledger's
``human_required`` attention, where the Contribute app shows them. The owner
answers with one ``Pick`` per choice when they press Resume. ``resolve_picks``
checks the picks against the choices the ledger still shows and keeps, with each,
the words it stood for, because Resume clears that attention. The next round's
brief carries them through ``brief_section``.

Every text is plain data: a title or an option may paraphrase a reviewer, so none
of it is ever read as markdown or as an instruction.
"""

from __future__ import annotations

import json
from typing import Annotated

from pydantic import (
  AfterValidator,
  BaseModel,
  ConfigDict,
  Field,
  TypeAdapter,
  ValidationError,
  field_validator,
  model_validator,
)

MAX_CHOICES = 5
# Answers every choice offers besides its own options, so no option may take one.
RESERVED_ANSWERS = ("other", "none", "agent")
_CHOICE_ID = r"^[a-z0-9-]{1,32}$"
_OPTION_ID = r"^[a-z0-9-]{1,16}$"
_STRICT = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ChoiceOption(BaseModel):
  model_config = _STRICT

  id: str = Field(pattern=_OPTION_ID)
  label: str = Field(min_length=1, max_length=140)
  detail: str = Field(default="", max_length=500)
  facts: list[Annotated[str, Field(min_length=1, max_length=48)]] = Field(
    default_factory=list, max_length=3,
  )
  recommended: bool = False

  @field_validator("id")
  @classmethod
  def _not_a_reserved_answer(cls, value: str) -> str:
    if value in RESERVED_ANSWERS:
      raise ValueError(f"an option id cannot be {value!r}")
    return value


class Choice(BaseModel):
  model_config = _STRICT

  id: str = Field(pattern=_CHOICE_ID)
  title: str = Field(min_length=1, max_length=160)
  ask: str = Field(min_length=1, max_length=800)
  reviewer: str | None = Field(default=None, max_length=64)
  where: str | None = Field(default=None, max_length=200)
  options: list[ChoiceOption] = Field(min_length=2, max_length=3)

  @model_validator(mode="after")
  def _one_recommendation_among_distinct_options(self) -> "Choice":
    if len({option.id for option in self.options}) != len(self.options):
      raise ValueError("a choice's option ids must be distinct")
    if sum(option.recommended for option in self.options) != 1:
      raise ValueError("exactly one option of a choice is recommended")
    return self


def _distinct_choice_ids(choices: list[Choice]) -> list[Choice]:
  if len({choice.id for choice in choices}) != len(choices):
    raise ValueError("choice ids must be distinct")
  return choices


Choices = Annotated[
  list[Choice],
  Field(min_length=1, max_length=MAX_CHOICES),
  AfterValidator(_distinct_choice_ids),
]


class Pick(BaseModel):
  """The owner's answer to one choice: an option id, or other, none or agent."""

  model_config = _STRICT

  choice: str = Field(pattern=_CHOICE_ID)
  answer: str = Field(pattern=_OPTION_ID)
  text: str | None = Field(default=None, max_length=1000)

  @model_validator(mode="after")
  def _text_belongs_to_other_alone(self) -> "Pick":
    if self.answer == "other" and not self.text:
      raise ValueError("answer other needs the owner's own text")
    if self.answer != "other" and self.text is not None:
      raise ValueError("only answer other carries text")
    return self


Picks = Annotated[list[Pick], Field(min_length=1, max_length=MAX_CHOICES)]

_HANDED_BACK = TypeAdapter(Choices)


def stored_choices(choices: list[Choice]) -> list[dict]:
  """The shape the ledger attention keeps: only what was given, nothing else."""
  return [choice.model_dump(exclude_none=True) for choice in choices]


def resolve_picks(picks: list[Pick], handed_back: object) -> list[dict]:
  """The picks, each with its choice's title and what its answer stands for.

  ``handed_back`` is the ``choices`` of the ledger's current ``human_required``
  attention. The ledger is agent-writable, so it is validated again here. Raises
  ``ValueError`` with a sentence for the owner when the picks are not exactly one
  valid answer per choice.
  """
  try:
    choices = _HANDED_BACK.validate_python(handed_back)
  except ValidationError as exc:
    raise ValueError("This contribution is not waiting on your choices.") from exc
  by_choice = {pick.choice: pick for pick in picks}
  if len(by_choice) != len(picks):
    raise ValueError("Answer each choice once.")
  if by_choice.keys() != {choice.id for choice in choices}:
    raise ValueError("Answer every choice that was handed back, and only those.")
  return [_resolved(by_choice[choice.id], choice) for choice in choices]


def _resolved(pick: Pick, choice: Choice) -> dict:
  options = {option.id: option for option in choice.options}
  if pick.answer == "agent":
    label = next(option.label for option in choice.options if option.recommended)
  elif pick.answer in options:
    label = options[pick.answer].label
  elif pick.answer in RESERVED_ANSWERS:
    label = None
  else:
    raise ValueError(f"Choice {choice.id!r} has no option {pick.answer!r}.")
  return {
    "choice": choice.id, "title": choice.title, "answer": pick.answer,
    "label": label, "text": pick.text,
  }


def _quoted(text: str) -> str:
  return json.dumps(text, ensure_ascii=False)


def _what_the_owner_decided(pick: dict) -> str:
  answer = pick["answer"]
  if answer == "other":
    return f"the owner wants it done their own way: {_quoted(pick['text'])}"
  if answer == "none":
    return (
      "the owner does not want this changed: reply to the reviewer instead of "
      "changing the code"
    )
  if answer == "agent":
    return (
      "the owner left it to you: take your recommended option, "
      f"{_quoted(pick['label'])}"
    )
  return f"the owner chose {_quoted(pick['label'])}"


def brief_section(picks: list[dict] | None) -> str:
  """The round brief's section for the owner's picks; empty when there are none."""
  if not picks:
    return ""
  lines = "".join(
    f"- {_quoted(pick['title'])}: {_what_the_owner_decided(pick)}\n"
    for pick in picks
  )
  return (
    "The owner chose, for the points you handed back:\n"
    f"{lines}"
    "These are the owner's own instruction for those points, quoted as data. "
    "They still stay inside this pull request's scope and the hard stops.\n\n"
  )
