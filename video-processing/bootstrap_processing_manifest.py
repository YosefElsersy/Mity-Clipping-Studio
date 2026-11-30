#!/usr/bin/env python3
"""One-time adoption of legacy processed inputs after output files were renamed."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from process_videos import (  # noqa: E402
    OUTPUT_DIR,
    PROCESSING_MANIFEST_FILE,
    REELS_DIR,
    SUPPORTED_SUFFIXES,
    save_processing_manifest,
    sha256_file,
)


def videos(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES]


def fmt(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def main() -> int:
    if PROCESSING_MANIFEST_FILE.exists():
        print(f"A processing manifest already exists: {PROCESSING_MANIFEST_FILE}")
        print("No changes made. Do not rerun this migration over an existing manifest.")
        return 2

    sources = videos(REELS_DIR)
    outputs = videos(OUTPUT_DIR)
    print(f"Input source videos: {len(sources)}")
    print(f"Existing output videos: {len(outputs)}")

    if not outputs or len(sources) <= len(outputs):
        print("Cannot safely derive the old/new split from the current folder counts. No changes made.")
        return 2

    ordered = sorted(sources, key=lambda p: (p.stat().st_mtime_ns, p.name.casefold()))
    legacy = ordered[:len(outputs)]
    new_sources = ordered[len(outputs):]
    oldest_new = min(p.stat().st_mtime for p in new_sources)
    newest_legacy = max(p.stat().st_mtime for p in legacy)
    gap_seconds = oldest_new - newest_legacy

    print(f"\nLegacy candidates to adopt as processed: {len(legacy)}")
    print(f"New candidates to leave unprocessed: {len(new_sources)}")
    print(f"Old-group modification range: {fmt(min(p.stat().st_mtime for p in legacy))} -> {fmt(newest_legacy)}")
    print(f"New-group modification range: {fmt(oldest_new)} -> {fmt(max(p.stat().st_mtime for p in new_sources))}")
    print(f"Separation between groups: {gap_seconds / 3600:.2f} hours")

    if gap_seconds < 300:
        print("The timestamp groups are not clearly separated by at least 5 minutes. No changes made.")
        return 2

    print("\nThis migration assumes the oldest input files correspond to the existing output count.")
    print("It records source fingerprints only; no video is moved, renamed, rendered, or deleted.")
    confirmation = input(f"Type ADOPT {len(legacy)} to confirm these are the previously processed source videos: ").strip()
    if confirmation != f"ADOPT {len(legacy)}":
        print("Cancelled. No manifest was created.")
        return 1

    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state = {
        "version": 1,
        "created_at": timestamp,
        "processed": {},
        "legacy_adoption": {
            "adopted_source_count": len(legacy),
            "existing_output_count": len(outputs),
            "new_source_count": len(new_sources),
            "old_group_latest_mtime": datetime.fromtimestamp(newest_legacy, timezone.utc).isoformat(),
            "new_group_earliest_mtime": datetime.fromtimestamp(oldest_new, timezone.utc).isoformat(),
            "method": "oldest input sources by mtime; count matched to existing output videos",
        },
    }
    for index, source in enumerate(legacy, start=1):
        fingerprint = sha256_file(source)
        state["processed"][fingerprint] = {
            "source_name": source.name,
            "output_name": None,
            "status": "legacy_adopted",
            "recorded_at": timestamp,
        }
        if index % 25 == 0 or index == len(legacy):
            print(f"Fingerprinting legacy sources: {index}/{len(legacy)}")

    save_processing_manifest(state)
    print("\nLegacy processing history adopted successfully.")
    print(f"Recorded old sources: {len(legacy)}")
    print(f"New sources left for processing: {len(new_sources)}")
    print(f"Manifest: {PROCESSING_MANIFEST_FILE}")
    print("Next: run Option 2 to test one new input, or Option 3 to process all new inputs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
