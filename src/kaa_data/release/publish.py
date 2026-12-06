from __future__ import annotations

import json
import subprocess
from pathlib import Path

from collections import Counter

from kaa_data.models import BuildReport, FetchReport, FileInfo, SkippedAsset
from kaa_data.release.cnb import CnbClient
from kaa_data.release.versioning import (
    base_sha_from_tag,
    format_manifest_version,
    parse_data_tag,
)

MAX_RELEASE_NOTES_CHARS = 120_000
MAX_SKIPPED_TABLE_ROWS = 50


def gakumasu_diff_sha(gakumasu_diff: Path) -> str:
    return subprocess.check_output(
        ["git", "-C", str(gakumasu_diff), "rev-parse", "HEAD"],
        text=True,
    ).strip()


def needs_release(sha: str, *, force: bool = False) -> bool:
    if force:
        return True
    try:
        result = subprocess.run(
            ["gh", "release", "list", "--limit", "1", "--json", "tagName", "-q", ".[0].tagName"],
            capture_output=True,
            text=True,
            check=False,
        )
        last_tag = (result.stdout or "").strip() or "none"
        if last_tag == "none":
            return True
        last_sha = base_sha_from_tag(last_tag)
        if last_sha is None:
            return True
        return sha != last_sha
    except FileNotFoundError:
        return True


def list_releases(*, limit: int = 100) -> list[str]:
    """List release tag names via `gh`, newest first.

    Raises RuntimeError if the `gh` CLI fails.
    """
    cmd = [
        "gh",
        "release",
        "list",
        "--limit",
        str(limit),
        "--json",
        "tagName",
        "-q",
        ".[].tagName",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"gh release list failed: {result.stderr.strip()}")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def prune_releases(*, keep: int = 3, dry: bool = False) -> tuple[list[str], list[str]]:
    """Delete all but the `keep` newest data releases.

    Only releases whose tag matches the pipeline `data-<sha>` convention
    are considered, so unrelated manual releases are left untouched.

    Returns (kept_tags, removed_tags). In dry mode nothing is actually
    deleted, only the plan is returned.
    """
    if keep < 1:
        raise ValueError("keep must be >= 1")
    tags = [tag for tag in list_releases() if parse_data_tag(tag) is not None]
    kept = tags[:keep]
    removed = tags[keep:]
    if dry:
        return kept, removed
    for tag in removed:
        cmd = ["gh", "release", "delete", tag, "--yes", "--cleanup-tag"]
        subprocess.run(cmd, check=True)
    return kept, removed


def write_release_notes(sha: str, skipped: list[SkippedAsset], out_path: Path) -> None:
    notes = f"gakumasu-diff commit: {sha}"
    if skipped:
        notes += f"\n\n## Skipped Assets ({len(skipped)})\n\n"
        notes += (
            "These assets are referenced in game master data but not yet available on the game CDN.\n"
            "They will be included in a future build when the CDN is updated.\n"
            "See `skipped_assets.json` in the release assets for the full list.\n\n"
        )
        reason_counts = Counter(item.reason or "unknown" for item in skipped)
        notes += "### By reason\n\n"
        for reason, count in reason_counts.most_common(10):
            notes += f"- {reason}: {count}\n"
        notes += "\n### Sample\n\n"
        notes += "| Asset ID | Reference | Reason |\n| --- | --- | --- |\n"
        for item in skipped[:MAX_SKIPPED_TABLE_ROWS]:
            notes += f"| {item.asset_name} | {item.ref_id} | {item.reason} |\n"
        if len(skipped) > MAX_SKIPPED_TABLE_ROWS:
            notes += (
                f"\n_Showing {MAX_SKIPPED_TABLE_ROWS} of {len(skipped)} skipped assets._\n"
            )
    if len(notes) > MAX_RELEASE_NOTES_CHARS:
        notes = notes[: MAX_RELEASE_NOTES_CHARS - 20].rstrip() + "\n\n_(truncated)_\n"
    out_path.write_text(notes, encoding="utf-8")


def write_build_report(path: Path, report: BuildReport) -> None:
    payload = {
        "gakumasu_diff_sha": report.gakumasu_diff_sha,
        "backend": report.backend,
        "tasks_total": report.tasks_total,
        "tasks_ok": report.tasks_ok,
        "tasks_failed": [t.asset_name for t in report.tasks_failed],
        "skipped": [s.to_json() for s in report.skipped],
        "output_files": {
            k: {"md5": v.md5, "size": v.size} for k, v in report.output_files.items()
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def publish_github(
    tag: str,
    sha: str,
    release_dir: Path,
    skipped: list[SkippedAsset],
    notes_path: Path,
    *,
    extra_assets: list[Path] | None = None,
    draft: bool = False,
) -> None:
    write_release_notes(sha, skipped, notes_path)
    parsed = parse_data_tag(tag)
    version_label = (
        format_manifest_version(parsed[0], parsed[1])
        if parsed is not None
        else sha
    )
    assets = [
        release_dir / "manifest.json",
        release_dir / "game.db.zst",
        release_dir / "idol_cards.zip",
        release_dir / "skill_cards.zip",
        release_dir / "drinks.zip",
        release_dir / "odekake.json",
        *(extra_assets or []),
    ]
    assets = [p for p in assets if p.exists()]
    view = subprocess.run(
        ["gh", "release", "view", tag],
        capture_output=True,
        text=True,
        check=False,
    )
    if view.returncode == 0:
        subprocess.run(
            ["gh", "release", "upload", tag, *map(str, assets), "--clobber"],
            check=True,
        )
        return
    cmd = [
        "gh",
        "release",
        "create",
        tag,
        "--title",
        f"Game Data {version_label}",
        "--notes-file",
        str(notes_path),
    ]
    if draft:
        cmd.append("--draft")
    cmd.extend(str(p) for p in assets)
    subprocess.run(cmd, check=True)


def publish_cnb(
    client: CnbClient,
    tag: str,
    cnb_dir: Path,
    *,
    title: str,
    body: str,
    target_commitish: str,
) -> list[str]:
    existing = client.get_release_by_tag(tag)
    if existing is None:
        release_id = client.create_release(
            tag,
            title=title,
            body=body,
            target_commitish=target_commitish,
            make_latest="true",
        )
        present: set[str] = set()
    else:
        release_id = str(existing["id"])
        present = {a.name for a in client.list_assets(existing)}

    uploaded: list[str] = []
    for f in sorted(cnb_dir.iterdir()):
        if not f.is_file() or f.name in present:
            continue
        client.upload_asset(release_id, f)
        uploaded.append(f.name)
    return uploaded


def prune_cnb(client: CnbClient, *, keep: int = 3) -> tuple[list[str], list[str]]:
    """列出全部 release（按 tag 过滤 data- 前缀），保留最新 keep 个，删除其余。"""
    if keep < 1:
        raise ValueError("keep must be >= 1")
    entries: list[tuple[str, dict]] = []
    for release in client.list_releases():
        raw_tag = (
            release.get("tag_ref")
            or release.get("tag_name")
            or release.get("tag")
            or ""
        )
        tag = str(raw_tag).removeprefix("refs/tags/")
        if parse_data_tag(tag) is None:
            continue
        entries.append((tag, release))

    kept = [tag for tag, _ in entries[:keep]]
    removed = [tag for tag, _ in entries[keep:]]
    latest_tag = next(
        (tag for tag, release in entries if release.get("is_latest")), None
    )
    if latest_tag is not None and latest_tag in removed:
        removed.remove(latest_tag)
        kept.append(latest_tag)

    for tag in removed:
        release = next(r for t, r in entries if t == tag)
        client.delete_release(str(release["id"]))
    return kept, removed


def make_build_report(
    sha: str,
    backend: str,
    fetch_report: FetchReport,
    output_files: dict[str, FileInfo],
) -> BuildReport:
    return BuildReport(
        gakumasu_diff_sha=sha,
        backend=backend,
        tasks_total=fetch_report.tasks_total,
        tasks_ok=fetch_report.tasks_ok,
        tasks_failed=fetch_report.tasks_failed,
        skipped=fetch_report.skipped,
        output_files=output_files,
    )