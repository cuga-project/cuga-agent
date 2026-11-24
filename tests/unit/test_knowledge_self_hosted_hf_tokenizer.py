"""A self-hosted server (llama.cpp, vLLM, TEI, Ollama) serving an HF embedding model must get
chunks its model can read. multilingual-e5-large reads 512 tokens, but the chunking tokenizer
dispatch picked tiktoken (provider ``openai`` or the ``openai/`` route) or the 8192 approximate
cap (``hosted_vllm/`` route, Ollama), and llama.cpp rejected the chunks: "input (699 tokens) is
too large". When the model's tokenizer is not on disk (air-gapped, no transformers), chunks fall
back to 496 characters, which no 512-token model can overflow. The paths that never reached the
Hub before (the openai and ollama providers, the openai/ route) read only the local cache, so an
air-gapped cluster whose firewall drops egress does not stall on Hub retries."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.documents import Document

from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import (
    _DEFAULT_APPROXIMATE_CAP,
    _TIKTOKEN_SAFE_MAX,
    ChunkingTokenizer,
    KnowledgeEngine,
    _hf_repo_id_candidate,
    _load_hf_tokenizer_for_chunking,
)

pytestmark = pytest.mark.unit

E5 = "intfloat/multilingual-e5-large"
SAFE_MAX = 512 - 16


@pytest.fixture(autouse=True)
def _clear_tokenizer_cache():
    _load_hf_tokenizer_for_chunking.cache_clear()
    yield
    _load_hf_tokenizer_for_chunking.cache_clear()


def _engine(tmp_path: Path, provider: str, model: str, base_url: str = "") -> KnowledgeEngine:
    return KnowledgeEngine(
        KnowledgeConfig(
            enabled=True,
            persist_dir=tmp_path,
            embedding_provider=provider,
            embedding_model=model,
            embedding_base_url=base_url,
        )
    )


def _tokenizer_for(tmp_path, provider, model, base_url=""):
    """Dispatch with a tokenizer on disk for every model (from_pretrained mocked)."""
    with patch(
        "transformers.AutoTokenizer.from_pretrained", return_value=SimpleNamespace(model_max_length=512)
    ) as m:
        tok = _engine(tmp_path, provider, model, base_url).get_chunking_tokenizer()
    return tok, m


def _tokenizer_offline(tmp_path, provider, model, base_url=""):
    """Dispatch with no tokenizer on disk (from_pretrained fails as it does offline)."""
    with patch("transformers.AutoTokenizer.from_pretrained", side_effect=OSError("offline")):
        return _engine(tmp_path, provider, model, base_url).get_chunking_tokenizer()


def test_openai_base_url_hf_model_uses_hf_tokenizer(tmp_path):
    tok, m = _tokenizer_for(tmp_path, "openai", E5, "http://llamacpp:8080/v1")

    assert (tok.kind, tok.name, tok.safe_max_tokens) == ("hf", E5, SAFE_MAX)
    m.assert_called_once_with(E5, local_files_only=True)


def test_litellm_openai_route_hf_model_uses_hf_tokenizer(tmp_path):
    tok, m = _tokenizer_for(tmp_path, "litellm", f"openai/{E5}")

    assert (tok.kind, tok.name, tok.safe_max_tokens) == ("hf", E5, SAFE_MAX)
    m.assert_called_once_with(E5, local_files_only=True)


def test_litellm_hosted_vllm_route_uses_hf_tokenizer(tmp_path):
    tok, m = _tokenizer_for(tmp_path, "litellm", f"hosted_vllm/{E5}")

    assert (tok.kind, tok.name, tok.safe_max_tokens) == ("hf", E5, SAFE_MAX)
    m.assert_called_once_with(E5)


@pytest.mark.parametrize("model", [f"{E5}:f16", "jeffh/intfloat-multilingual-e5-large:f16"])
def test_ollama_hf_models(tmp_path, model):
    tok, m = _tokenizer_for(tmp_path, "ollama", model)

    assert (tok.kind, tok.name, tok.safe_max_tokens) == ("hf", E5, SAFE_MAX)
    m.assert_called_once_with(E5, local_files_only=True)


@pytest.mark.parametrize(
    "provider,model,base_url",
    [
        ("openai", E5, "http://llamacpp:8080/v1"),
        ("litellm", f"hosted_vllm/{E5}", ""),
        ("litellm", f"openai/{E5}", ""),
        ("litellm", f"ollama/{E5}", ""),
        ("litellm", f"lm_studio/{E5}", ""),
        ("ollama", f"{E5}:f16", ""),
    ],
)
def test_self_hosted_tokenizer_miss_fails_safe_at_496(tmp_path, provider, model, base_url):
    tok = _tokenizer_offline(tmp_path, provider, model, base_url)

    assert (tok.kind, tok.safe_max_tokens) == ("approximate", SAFE_MAX)


def test_real_offline_uncached_falls_back_to_496(tmp_path):
    # huggingface_hub and transformers read HF_HUB_OFFLINE at import, so run in a fresh process
    # with an empty HF_HOME: the lookup must fail at once, with no network, and fail safe.
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from cuga.backend.knowledge.config import KnowledgeConfig\n"
        "from cuga.backend.knowledge.engine import KnowledgeEngine\n"
        "cfg = KnowledgeConfig(enabled=True, persist_dir=Path(sys.argv[1]), embedding_provider='openai',\n"
        f"    embedding_model={E5!r}, embedding_base_url='http://llamacpp:8080/v1')\n"
        "t = KnowledgeEngine(cfg).get_chunking_tokenizer()\n"
        "print('RESULT=' + json.dumps([t.kind, t.safe_max_tokens]))\n"
    )
    env = {
        **os.environ,
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HOME": str(tmp_path / "hf"),
        "PYTHONPATH": os.pathsep.join(p for p in sys.path if p),
    }
    out = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "kb")],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    line = next(x for x in out.stdout.splitlines() if x.startswith("RESULT="))

    assert json.loads(line[len("RESULT=") :]) == ["approximate", SAFE_MAX]


@pytest.mark.parametrize(
    "provider,model,base_url",
    [
        ("openai", E5, "http://llamacpp:8080/v1"),
        ("litellm", f"openai/{E5}", ""),
        ("ollama", f"{E5}:f16", ""),
    ],
)
def test_newly_routed_self_hosted_models_read_only_the_local_cache(tmp_path, provider, model, base_url):
    # These paths returned tiktoken or the 8192 cap before, with no Hub request; the HF lookup
    # they now make must stay local, or an air-gapped cluster stalls on Hub retries per file.
    calls = []

    def from_pretrained(repo_id, local_files_only=False):
        calls.append(local_files_only)
        raise OSError("not in the local cache")

    with patch("transformers.AutoTokenizer.from_pretrained", side_effect=from_pretrained):
        tok = _engine(tmp_path, provider, model, base_url).get_chunking_tokenizer()

    assert (tok.kind, tok.safe_max_tokens) == ("approximate", SAFE_MAX)
    assert calls == [True]


def test_real_uncached_lookup_never_reaches_an_unresponsive_hub(tmp_path):
    # An egress-dropping firewall, with HF_HUB_OFFLINE not set: the Hub accepts the connection and
    # never answers. The dispatch must not connect to it, so it returns at once and fails safe.
    hub = socket.socket()
    hub.bind(("127.0.0.1", 0))
    hub.listen(16)
    connections = []

    def accept():
        while True:
            try:
                connections.append(hub.accept()[0])
            except OSError:
                return

    threading.Thread(target=accept, daemon=True).start()
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from cuga.backend.knowledge.config import KnowledgeConfig\n"
        "from cuga.backend.knowledge.engine import KnowledgeEngine\n"
        "cfg = KnowledgeConfig(enabled=True, persist_dir=Path(sys.argv[1]), embedding_provider='openai',\n"
        f"    embedding_model={E5!r}, embedding_base_url='http://llamacpp:8080/v1')\n"
        "t = KnowledgeEngine(cfg).get_chunking_tokenizer()\n"
        "print('RESULT=' + json.dumps([t.kind, t.safe_max_tokens]))\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")}
    env.update(
        HF_ENDPOINT=f"http://127.0.0.1:{hub.getsockname()[1]}",
        HF_HOME=str(tmp_path / "hf"),
        PYTHONPATH=os.pathsep.join(p for p in sys.path if p),
    )
    try:
        out = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path / "kb")],
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
    finally:
        hub.close()
        for c in connections:
            c.close()
    assert out.returncode == 0, out.stderr[-2000:]
    line = next(x for x in out.stdout.splitlines() if x.startswith("RESULT="))

    assert json.loads(line[len("RESULT=") :]) == ["approximate", SAFE_MAX]
    assert connections == []


def test_fail_safe_text_splitter_bounded_in_chars(tmp_path):
    eng = _engine(tmp_path, "openai", E5, "http://llamacpp:8080/v1")
    text = "\n\n".join(
        [
            "Retrieval quality depends on chunk size and on the tokenizer that counts it. " * 40,
            "שלום עולם, זהו טקסט בעברית לבדיקת חלוקה למקטעים לפי תווים. " * 40,
            "这是用于测试按字符分块的中文文本，每个字符都可能是一个词元。" * 40,
            "def f(x):\n    return [i * x for i in range(100) if i % 3 == 0]\n" * 40,
        ]
    )

    with patch("transformers.AutoTokenizer.from_pretrained", side_effect=OSError("offline")):
        splitter = eng._build_text_splitter(chunk_size=1000, chunk_overlap=100)
    chunks = splitter.split_text(text)

    assert chunks and max(len(c) for c in chunks) <= SAFE_MAX


def _nfkc_len(text: str) -> int:
    return len(unicodedata.normalize("NFKC", text))


def test_fail_safe_text_splitter_counts_nfkc_expanded_characters(tmp_path):
    # XLM-R normalizes with NFKC before it tokenizes, so one character can become many: U+FDFA is
    # 18 characters (496 of them are 1988 e5 tokens). Each token still covers at least one
    # normalized character, so the bound holds in NFKC characters.
    eng = _engine(tmp_path, "openai", E5, "http://llamacpp:8080/v1")
    text = "\ufdfa" * 496

    with patch("transformers.AutoTokenizer.from_pretrained", side_effect=OSError("offline")):
        splitter = eng._build_text_splitter(chunk_size=1000, chunk_overlap=100)
    chunks = splitter.split_text(text)

    assert chunks and max(_nfkc_len(c) for c in chunks) <= SAFE_MAX


def test_approximate_guard_resplits_nfkc_expanding_chunk(tmp_path):
    # 100 characters, but 1800 once normalized: within safe_max raw, far over it for the model.
    eng = _engine(tmp_path, "litellm", f"hosted_vllm/{E5}")
    fail_safe = ChunkingTokenizer(
        kind="approximate",
        encoder=None,
        name="char-based",
        safe_max_tokens=SAFE_MAX,
        recommended_chunk_tokens=SAFE_MAX,
    )
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    loader_cls = MagicMock()
    loader_cls.return_value.load.return_value = [Document(page_content="\ufdfa" * 100)]

    with (
        patch.object(KnowledgeEngine, "get_chunking_tokenizer", return_value=fail_safe),
        patch("langchain_docling.DoclingLoader", loader_cls),
        patch.object(KnowledgeEngine, "_get_docling_converter", MagicMock()),
    ):
        docs = eng._load_document(pdf)

    assert len(docs) > 1
    assert max(_nfkc_len(d.page_content) for d in docs) <= SAFE_MAX


def test_approximate_guard_resplits_long_docling_chunk(tmp_path):
    # Docling sizes approximate chunks with cl100k, which undercounts XLM-R tokens (~1.4x);
    # the guard bounds them in characters, which no 512-token sentencepiece model can overflow.
    eng = _engine(tmp_path, "litellm", f"hosted_vllm/{E5}")
    fail_safe = ChunkingTokenizer(
        kind="approximate",
        encoder=None,
        name="char-based",
        safe_max_tokens=SAFE_MAX,
        recommended_chunk_tokens=SAFE_MAX,
    )
    short = "A short chunk that fits."
    long_ = " ".join(f"word{i}" for i in range(500))  # ~3400 characters
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    loader_cls = MagicMock()
    loader_cls.return_value.load.return_value = [Document(page_content=short), Document(page_content=long_)]

    with (
        patch.object(KnowledgeEngine, "get_chunking_tokenizer", return_value=fail_safe),
        patch("langchain_docling.DoclingLoader", loader_cls),
        patch.object(KnowledgeEngine, "_get_docling_converter", MagicMock()),
    ):
        docs = eng._load_document(pdf)

    texts = [d.page_content for d in docs]
    assert texts[0] == short
    assert len(texts) > 2
    assert max(len(t) for t in texts) <= SAFE_MAX


@pytest.mark.parametrize(
    "model_id,expected",
    [
        (f"{E5}:f16", E5),
        ("jeffh/intfloat-multilingual-e5-large:f16", E5),
        ("jeffh/intfloat-multilingual-e5-large", E5),
        (f"hosted_vllm/{E5}", E5),
        (f"together_ai/{E5}", E5),
        (f"hf.co/{E5}", E5),
        (f"openai/{E5}", E5),
        # Unchanged cases.
        ("cohere/embed-english-v3.0", "cohere/embed-english-v3.0"),
        ("watsonx/ibm/slate-30m-english-rtrvr", "ibm/slate-30m-english-rtrvr"),
        (f"watsonx/{E5}", E5),
        ("azure/my-deployment", None),
        ("openai/text-embedding-3-small", None),
        ("nomic-embed-text:latest", None),
    ],
)
def test_hf_repo_id_candidate_new_forms(model_id, expected):
    assert _hf_repo_id_candidate(model_id) == expected


@pytest.mark.parametrize(
    "provider,model,base_url",
    [
        ("openai", "text-embedding-3-small", ""),
        ("openai", "text-embedding-3-small", "http://proxy:8080/v1"),
        ("litellm", "openai/text-embedding-3-large", ""),
        ("litellm", "litellm/openai/text-embedding-3-large", ""),
        ("litellm", "azure/my-deployment", ""),
        ("litellm", "azure/org/my-deployment", ""),
        ("openrouter", "openai/text-embedding-3-small", ""),
    ],
)
def test_hosted_openai_paths_unchanged(tmp_path, provider, model, base_url):
    with patch("transformers.AutoTokenizer.from_pretrained") as m:
        tok = _engine(tmp_path, provider, model, base_url).get_chunking_tokenizer()

    assert (tok.kind, tok.name, tok.safe_max_tokens) == ("tiktoken", "cl100k_base", _TIKTOKEN_SAFE_MAX)
    m.assert_not_called()


@pytest.mark.parametrize(
    "provider,model",
    [
        ("litellm", "cohere/embed-english-v3.0"),
        ("litellm", "voyage-3"),
        ("ollama", "nomic-embed-text"),
        ("ollama", "nomic-embed-text:latest"),
        # An Ollama model is never an OpenAI one, whatever its name.
        ("ollama", "openai/foo"),
        ("ollama", "azure/foo"),
        # Hosted routes: a Hub miss keeps the cap they had, not the self-hosted 496.
        ("litellm", f"watsonx/{E5}"),
        ("litellm", "watsonx/ibm/slate-125m-english-rtrvr"),
        ("litellm", "huggingface/BAAI/bge-m3"),
        ("litellm", f"together_ai/{E5}"),
    ],
)
def test_other_approximate_paths_unchanged(tmp_path, provider, model):
    tok = _tokenizer_offline(tmp_path, provider, model)

    assert (tok.kind, tok.safe_max_tokens) == ("approximate", _DEFAULT_APPROXIMATE_CAP)
