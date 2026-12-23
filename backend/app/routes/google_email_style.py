"""Settings › Google: the owner's email writing style, as the skill agents read before writing email.

The skill is learned and updated by an agent in an ordinary chat that Settings
opens, so this route only shows what is saved.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException

from app import models
from app.config import get_settings
from app.deps import get_current_owner

router = APIRouter(prefix="/api/google-connection/email-style", tags=["google-connection"])

SKILL_NAME = "email-writing-style"


@router.get("")
def get_style(_owner: models.Owner = Depends(get_current_owner)) -> dict:
  root = Path(get_settings().data_dir) / "shared" / "skills"
  for path in (root / SKILL_NAME / "SKILL.md", root / f"{SKILL_NAME}.md"):
    try:
      return {"status": "ready", "content": path.read_text(encoding="utf-8", errors="replace")}
    except (FileNotFoundError, NotADirectoryError):
      continue
    except OSError as exc:
      raise HTTPException(500, "Could not read your email writing style.") from exc
  return {"status": "none"}
