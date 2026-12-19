"""CLI Interface for AlterEgo Video Pipeline.

Strictly satisfies the 8 Tasks specified in the museAI integration plan:
Task 1: Explicit non-zero exit code on failure (sys.exit(1)).
Task 2: Single line of machine-readable JSON output on success.
Task 3: Deterministic predictable output path (no random timestamps).
Task 4: All input paths normalized to absolute paths.
Task 5: End-frame freeze padding (Rule 2).
Task 6: Smart trim enabled by default.
Task 7: Explicit project name required (--project-name).
Task 8: Standard post-processing compliance (-14 LUFS).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

# Setup UTF-8 encoding on Windows console
if sys.stdout.encoding != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

from .pipeline import VideoPipeline
from .config import load_pipeline_config


def main():
    parser = argparse.ArgumentParser(description="AlterEgo Automated Video Pipeline CLI")
    parser.add_argument("--video", required=True, help="Absolute path to raw recorded video file")
    parser.add_argument("--project-name", required=True, help="Explicit project name (e.g. YYYYMMDD-topic)")
    parser.add_argument("--mode", choices=["analyze", "compile", "all"], default="all",
                        help="Mode: 'analyze' (Step 2 script draft), 'compile' (Step 4 final render), or 'all'")
    parser.add_argument("--script", default="", help="Optional explicit script.txt path (for compile mode)")
    parser.add_argument("--bgm", default="", help="Optional background music .mp3 path")
    parser.add_argument("--verbose", action="store_true", help="Print verbose logs to stderr")

    args = parser.parse_args()

    # Configure logging to stderr so stdout remains clean for machine JSON
    log_level = logging.INFO if args.verbose else logging.WARNING
    logging.basicConfig(level=log_level, format="[VideoPipeline] %(levelname)s: %(message)s", stream=sys.stderr)

    # Task 4: Normalize to absolute paths
    video_abs = str(Path(args.video).resolve())
    if not Path(video_abs).is_file():
        sys.stderr.write(f"Error: Video file does not exist: {video_abs}\n")
        sys.exit(1)

    project_name = args.project_name.strip()
    if not project_name:
        sys.stderr.write("Error: Project name cannot be empty (Task 7)\n")
        sys.exit(1)

    try:
        pipeline = VideoPipeline()

        if args.mode == "analyze":
            result = pipeline.analyze(video_abs, project_name)
        elif args.mode == "compile":
            result = pipeline.compile(video_abs, project_name, script_path=args.script or None, bgm_path=args.bgm or None)
        else:  # all
            analyze_res = pipeline.analyze(video_abs, project_name)
            result = pipeline.compile(video_abs, project_name, script_path=analyze_res.get("script_path"), bgm_path=args.bgm or None)

        # Task 2: Output a single line of machine-readable JSON to stdout
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(0)

    except Exception as exc:
        # Task 1: Explicit non-zero exit code on failure
        sys.stderr.write(f"Pipeline Execution Failed: {exc}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
