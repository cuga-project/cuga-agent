from pathlib import Path

import pytest

from cuga.backend.skills.registry import SkillEntry, SkillRegistry
from cuga.backend.skills.sandbox_uv import (
    SANDBOX_UV_COMMAND_NORMALIZATION,
    SANDBOX_UV_COMMAND_NORMALIZATION_MERGED,
)

pytestmark = pytest.mark.unit


def test_sandbox_uv_guidance_forbids_bare_uv_run() -> None:
    assert "Never use bare `uv run`" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "uv pip install" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "python -c" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "python -m pip" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "retry once with" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "shell_path" not in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "workspace-relative" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "plain **string**" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "write_file" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "can't open file" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "head: None" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "infer prefixes" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "split('\\n[stderr]\\n', 1)" in SANDBOX_UV_COMMAND_NORMALIZATION
    assert "only on failure" in SANDBOX_UV_COMMAND_NORMALIZATION


def test_load_skill_includes_sandbox_uv_guidance() -> None:
    registry = SkillRegistry(
        [SkillEntry(name="x", description="d", body="Do work.", source="/skills/x/SKILL.md")]
    )
    loaded = registry.load_skill("x")
    assert SANDBOX_UV_COMMAND_NORMALIZATION in loaded
    assert "uv run --no-project" in loaded


def test_load_skill_guidance_follows_the_run_command_output_setting(monkeypatch) -> None:
    from cuga.config import settings

    registry = SkillRegistry(
        [SkillEntry(name="x", description="d", body="Do work.", source="/skills/x/SKILL.md")]
    )
    monkeypatch.setattr(settings.advanced_features, "run_command_merged_output", True, raising=False)
    loaded = registry.load_skill("x")
    assert SANDBOX_UV_COMMAND_NORMALIZATION_MERGED in loaded
    assert "split('\\n[stderr]\\n', 1)" not in loaded
    assert "(exit code N)" in loaded

    monkeypatch.setattr(settings.advanced_features, "run_command_merged_output", False, raising=False)
    assert SANDBOX_UV_COMMAND_NORMALIZATION in registry.load_skill("x")


@pytest.mark.parametrize("merged", [False, True])
def test_system_prompt_describes_the_configured_run_command_output(monkeypatch, merged: bool) -> None:
    from cuga.backend.cuga_graph.nodes.cuga_lite import prompt_utils
    from cuga.backend.llm.utils.helpers import load_one_prompt
    from cuga.config import settings

    monkeypatch.setattr(settings.advanced_features, "run_command_merged_output", merged, raising=False)
    template_path = Path(prompt_utils.__file__).parent / "prompts" / "mcp_prompt.jinja2"
    prompt = prompt_utils.create_mcp_prompt(
        [],
        prompt_template=load_one_prompt(str(template_path), relative_to_caller=False),
        enable_shell_tool=True,
    )

    assert ("returns **stdout only** on success" in prompt) is not merged
    assert ("returns stdout and stderr **together**" in prompt) is merged
    assert ("json.loads(out.strip().splitlines()[-1])" in prompt) is merged
