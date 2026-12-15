"""On-Demand Skills loader for Stage-3 Writer (src/skills.py).

Design rules:
- Loads concise Markdown skills from `skills/<skill_name>.md` (cached in memory).
- Strictly at most ONE skill may be attached per Writer call, and ONLY when Stage-2 Engine
  explicitly selects it for that turn.
- Standard catalog lookup, spec-gathering, and quotation turns pass `active_skill=None`
  (0 extra tokens; static Writer system prompt remains untouched for prompt caching).
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional

from src.config import ROOT_DIR

SKILLS_DIR = ROOT_DIR / "skills"
_VALID_SKILL_NAME_RE = re.compile(r"^[a-z0-9_]+$")


@lru_cache(maxsize=32)
def load_skill_text(skill_name: str) -> Optional[str]:
    """Load and cache markdown instructions for a single skill name."""
    name = (skill_name or "").strip().lower()
    if not name or not _VALID_SKILL_NAME_RE.match(name):
        return None
    path = SKILLS_DIR / f"{name}.md"
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    return text or None


def build_skill_payload(skill_name: Optional[str]) -> Optional[Dict[str, str]]:
    """
    Build the per-turn Writer payload object for at most ONE selected skill.
    Returns None when no skill is selected (zero extra tokens on standard turns).
    """
    if not skill_name:
        return None
    text = load_skill_text(skill_name)
    if not text:
        return None
    return {
        "skill_name": skill_name.strip().lower(),
        "instructions": text,
    }
