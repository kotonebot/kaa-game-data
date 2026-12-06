from __future__ import annotations

import json
from pathlib import Path

from kaa_data.models import FileInfo
from kaa_data.package.split import PartInfo, file_md5


def build_manifest(
    sha: str,
    db_path: Path,
    sprites_dir: Path,
    out_path: Path,
    odekake_path: Path | None = None,
) -> dict[str, FileInfo]:
    files: dict[str, FileInfo] = {}
    files["game.db"] = FileInfo(md5=file_md5(db_path), size=db_path.stat().st_size)

    for category in ("idol_cards", "skill_cards", "drinks"):
        cat_dir = sprites_dir / category
        if not cat_dir.exists():
            continue
        for png in sorted(cat_dir.glob("*.png")):
            key = f"{category}/{png.name}"
            files[key] = FileInfo(md5=file_md5(png), size=png.stat().st_size)

    if odekake_path is not None and odekake_path.exists():
        files["odekake.json"] = FileInfo(
            md5=file_md5(odekake_path), size=odekake_path.stat().st_size
        )

    return files


def build_volumes(
    assets: dict[str, list[PartInfo]],
    *,
    part_size: int,
    full_sizes: dict[str, int],
    full_md5s: dict[str, str],
) -> dict | None:
    """仅当存在 len(parts) > 1 的资产时返回 volumes 字典，否则返回 None。"""
    split_assets = {key: parts for key, parts in assets.items() if len(parts) > 1}
    if not split_assets:
        return None
    return {
        "format": "parts/1",
        "part_size": part_size,
        "assets": {
            key: {
                "size": full_sizes[key],
                "md5": full_md5s[key],
                "parts": [
                    {"name": p.name, "size": p.size, "md5": p.md5} for p in parts
                ],
            }
            for key, parts in sorted(split_assets.items())
        },
    }


def write_manifest(
    path: Path,
    *,
    version: str,
    files: dict[str, FileInfo],
    volumes: dict | None,
) -> None:
    """volumes 为 None 时不得写出该键。"""
    payload = {
        "version": version,
        "files": {k: {"md5": v.md5, "size": v.size} for k, v in files.items()},
    }
    if volumes is not None:
        payload["volumes"] = volumes
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
