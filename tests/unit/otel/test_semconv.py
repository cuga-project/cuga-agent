"""The pinned names, checked against the names of that GenAI conventions release."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cuga.backend.observability.otel import semconv
from cuga.backend.observability.otel.export import _is_content

pytestmark = pytest.mark.unit

RELEASE = json.loads((Path(__file__).parent / "genai_semconv_names.json").read_text())

# Marked sensitive in the release, but exported: v0.1.0 recommends recording the descriptions and the
# source by default, and a *_ref is an address in the user's own storage.
EXPORTED = {
    "gen_ai.tool.description",
    "gen_ai.skill.description",
    "gen_ai.skill.source.uri",
    "gen_ai.input.messages_ref",
    "gen_ai.output.messages_ref",
    "gen_ai.system_instructions_ref",
    "gen_ai.tool.definitions_ref",
}


# From OpenInference: the conventions have no names for the input and the output of these steps.
OPENINFERENCE = {"input.value", "input.mime_type", "output.value", "output.mime_type"}


def test_every_name_is_in_the_pinned_release():
    assert semconv.GENAI_SEMCONV_VERSION == RELEASE["version"]
    names = {k: v for k, v in vars(semconv).items() if k.isupper() and k != "GENAI_SEMCONV_VERSION"}
    known = {*RELEASE["attributes"], *RELEASE["metrics"], *RELEASE["events"]}
    unknown = {k: v for k, v in names.items() if v not in known | OPENINFERENCE and not v.startswith("cuga.")}
    assert names and not unknown, unknown


def test_the_export_filter_knows_every_sensitive_attribute_of_the_release():
    assert {name for name in RELEASE["sensitive"] if not _is_content(name)} == EXPORTED
