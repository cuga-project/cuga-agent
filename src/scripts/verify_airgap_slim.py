"""Smoke-test bundled assets for the slim image. Run with Docker's --network=none.

Slim variant of verify_airgap.py: omits the Evolve and Docling checks, since
neither is installed (torch-free image — see Dockerfile.ubi.slim). It does check what
parsing through a docling-serve service needs here: reading a DoclingDocument and
chunking it with a hosted embedder's tokenizer, offline.
"""

from pathlib import Path


def verify_service_parsing_assets() -> None:
    from docling_core.transforms.chunker import HybridChunker
    from docling_core.transforms.chunker.tokenizer.huggingface import HuggingFaceTokenizer
    from docling_core.types.doc import DoclingDocument
    from transformers import AutoTokenizer

    from scripts.preload_models import CHUNKING_TOKENIZER_REPOS

    doc = DoclingDocument(name="airgap")
    doc.add_heading("Airgap check")
    doc.add_text(label="text", text="A document parsed by a service is chunked here, offline.")
    doc = DoclingDocument.model_validate(doc.export_to_dict())  # what a service sends back
    for repo_id in CHUNKING_TOKENIZER_REPOS:
        tokenizer = HuggingFaceTokenizer(tokenizer=AutoTokenizer.from_pretrained(repo_id), max_tokens=496)
        if not list(HybridChunker(tokenizer=tokenizer).chunk(doc)):
            raise RuntimeError(f"No chunks from a DoclingDocument with the {repo_id} tokenizer")


def main() -> None:
    from scripts.verify_image_licenses import verify_image_licenses

    verify_image_licenses(Path(__file__).resolve().parents[2])

    from scripts.preload_models import preload_fastembed, preload_tiktoken

    preload_fastembed()
    preload_tiktoken()
    verify_service_parsing_assets()

    print("Airgap asset verification passed (slim: fastembed, tiktoken, service parsing)")


if __name__ == "__main__":
    main()
