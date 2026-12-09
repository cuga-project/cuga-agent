"""In-memory registry of discovered skills."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from cuga.backend.skills.guidance import (
    load_skill_command_normalization,
    LOAD_SKILL_COMPANIONS,
    LOAD_SKILL_GUIDANCE,
    LOAD_SKILL_PLAYBOOK,
)


@dataclass(frozen=True)
class SkillEntry:
    name: str
    description: str
    body: str
    source: str
    requirements: tuple[str, ...] = ()  # pip/npm packages declared in frontmatter
    arguments: tuple[str, ...] = ()  # named args declared in the `arguments` frontmatter key


class SkillRegistry:
    def __init__(self, entries: List[SkillEntry]):
        self._by_name: Dict[str, SkillEntry] = {e.name: e for e in entries}

    def summaries(self) -> List[dict[str, str]]:
        return [{"name": e.name, "description": e.description} for e in self._by_name.values()]

    def entries(self) -> List[SkillEntry]:
        return list(self._by_name.values())

    def entry(self, name: str) -> Optional[SkillEntry]:
        return self._by_name.get(name.strip())

    def load_skill(self, name: str, args: str = "") -> str:
        entry = self._by_name.get(name.strip())
        if not entry:
            known = ", ".join(sorted(self._by_name.keys())) or "(none)"
            return f"Unknown skill: {name!r}. Known skills: {known}"

        if args:
            from cuga.backend.slash_commands.arg_substitution import substitute

            body = substitute(entry.body, args, entry.arguments)
        else:
            body = entry.body

        skill_dir = f"/workspace/skills/{entry.name}"
        parts = [
            LOAD_SKILL_GUIDANCE,
            "",
            LOAD_SKILL_COMPANIONS.format(skill_dir=skill_dir),
            "",
            LOAD_SKILL_PLAYBOOK,
            "",
            load_skill_command_normalization(),
            "",
            f"STEP 1 — SKILL INSTRUCTIONS:\n{body}",
        ]
        return "\n".join(parts)
