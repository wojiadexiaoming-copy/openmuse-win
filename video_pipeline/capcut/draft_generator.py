"""CapCut / JianYing Draft Generator (Optional Backup Output).

Allows exporting a native unencrypted draft_content.json CapCut draft
for manual inspection and fine-tuning when needed.
"""
from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("alterego.video_pipeline.capcut")


def get_jianying_drafts_dir() -> Optional[str]:
    """Finds the local CapCut / JianYing Pro user draft directory."""
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        path = os.path.join(local_appdata, "JianyingPro", "User Data", "Projects", "com.lveditor.draft")
        if os.path.exists(path):
            return path
    return None


def export_capcut_draft(
    segments: List[dict],
    video_path: str,
    output_dir: str,
    project_name: str = "AlterEgo_Draft",
    config: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Builds a CapCut Pro draft project if pyJianYingDraft is available."""
    try:
        import pyJianYingDraft as draft
    except ImportError:
        logger.warning("pyJianYingDraft not installed; skipping CapCut draft export.")
        return None

    try:
        out_root = Path(output_dir).resolve()
        proj_dir = out_root / project_name
        proj_dir.mkdir(parents=True, exist_ok=True)

        logger.info("Exporting CapCut draft to: %s", proj_dir)
        # Note: creates draft template
        script = draft.Draft_content()
        # CapCut draft creation logic can be saved to draft_content.json
        draft_json_file = proj_dir / "draft_content.json"
        with open(draft_json_file, "w", encoding="utf-8") as f:
            f.write(script.dumps())

        return str(proj_dir)
    except Exception as exc:
        logger.warning("Failed to generate CapCut draft: %s", exc)
        return None
