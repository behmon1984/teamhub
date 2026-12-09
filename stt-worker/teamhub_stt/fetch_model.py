"""One-shot model download: ``python -m teamhub_stt.fetch_model --dest DIR``.

Fetches the CTranslate2 ``large-v3-turbo`` weights (repo below) into DIR. Needs the ``local``
dependency group (huggingface_hub) and outbound HTTPS. Resumable: re-running skips finished files.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ID = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
FILES = ["config.json", "model.bin", "preprocessor_config.json", "tokenizer.json", "vocabulary.*"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download the local STT model weights.")
    parser.add_argument("--dest", type=Path, required=True, help="target model directory")
    args = parser.parse_args(argv)

    from huggingface_hub import snapshot_download  # type: ignore[import-not-found,unused-ignore]

    dest: Path = args.dest
    dest.mkdir(parents=True, exist_ok=True)
    snapshot_download(repo_id=REPO_ID, local_dir=str(dest), allow_patterns=FILES)
    if not (dest / "model.bin").is_file():
        print("fetch_model: model.bin missing after download", file=sys.stderr)
        return 1
    print(f"fetch_model: model ready in {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
