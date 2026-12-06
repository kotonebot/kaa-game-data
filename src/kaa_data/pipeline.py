from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from kaa_data.config import PipelineConfig
from kaa_data.models import FetchReport
from kaa_data.schema import build_schema
from kaa_data.tasks import build_tasks, read_tasks, write_tasks


def run_schema(config: PipelineConfig) -> None:
    config.ensure_output_dirs()
    build_schema(config.gakumasu_diff, config.game_db)


def run_tasks(config: PipelineConfig):
    config.ensure_output_dirs()
    manifest = build_tasks(config.game_db, config.sprites_dir)
    write_tasks(manifest, config.tasks_path)
    return manifest


def run_adv_tasks(config: PipelineConfig):
    from kaa_data.adv import build_adv_tasks, write_adv_tasks

    config.ensure_output_dirs()
    manifest = build_adv_tasks(config.game_db, config.texts_dir)
    write_adv_tasks(manifest, config.adv_tasks_path)
    return manifest


def run_adv(config: PipelineConfig, backend_name: str, *, force: bool = False):
    from kaa_data.adv import (
        build_odekake_index,
        read_adv_tasks,
        write_odekake_index,
    )
    from kaa_data.backends import get_backend

    config.ensure_output_dirs()
    if config.adv_tasks_path.exists():
        adv_manifest = read_adv_tasks(config.adv_tasks_path)
    else:
        adv_manifest = run_adv_tasks(config)

    backend = get_backend(backend_name)
    backend.healthcheck(config)
    report = backend.fetch_adv(config, adv_manifest, force=force)

    rows = build_odekake_index(config.game_db, config.texts_dir)
    write_odekake_index(rows, config.odekake_path)
    return report


def run_sprites(config: PipelineConfig, backend_name: str, *, force: bool = False) -> FetchReport:
    from kaa_data.backends import get_backend

    config.ensure_output_dirs()
    if config.tasks_path.exists():
        task_manifest = read_tasks(config.tasks_path)
    else:
        task_manifest = run_tasks(config)

    backend = get_backend(backend_name)
    backend.healthcheck(config)
    return backend.fetch(config, task_manifest, force=force)


def _collect_assets(
    sources: list[Path],
    cnb_dir: Path,
    part_size: int,
) -> tuple[dict, dict[str, int], dict[str, str]]:
    from kaa_data.package import PartInfo, file_md5, split_asset

    assets: dict[str, list[PartInfo]] = {}
    full_sizes: dict[str, int] = {}
    full_md5s: dict[str, str] = {}
    for src in sources:
        assets[src.name] = split_asset(src, cnb_dir, part_size=part_size)
        full_sizes[src.name] = src.stat().st_size
        full_md5s[src.name] = file_md5(src)
    return assets, full_sizes, full_md5s


def run_package(
    config: PipelineConfig,
    sha: str,
    *,
    version: str | None = None,
    part_size: int | None = None,
) -> dict:
    import shutil

    from kaa_data.package import (
        build_manifest,
        build_volumes,
        compress_db,
        write_manifest,
        zip_directory,
    )

    config.ensure_output_dirs()
    release_dir = config.release_dir
    build_dir = release_dir / "build"
    github_dir = release_dir / "github"
    cnb_dir = release_dir / "cnb"
    for d in (build_dir, github_dir, cnb_dir):
        d.mkdir(parents=True, exist_ok=True)

    if part_size is None:
        part_size = config.part_size

    sources: list[Path] = []
    zst_path = build_dir / "game.db.zst"
    compress_db(config.game_db, zst_path, level=config.zstd_level)
    sources.append(zst_path)
    for name in ("idol_cards", "skill_cards", "drinks"):
        path = build_dir / f"{name}.zip"
        zip_directory(config.sprites_dir / name, path)
        sources.append(path)

    odekake_release: Path | None = None
    if config.odekake_path.exists():
        odekake_release = build_dir / "odekake.json"
        shutil.copyfile(config.odekake_path, odekake_release)
        sources.append(odekake_release)

    files = build_manifest(
        version or sha,
        config.game_db,
        config.sprites_dir,
        release_dir / "manifest.json",
        odekake_release,
    )

    assets, full_sizes, full_md5s = _collect_assets(sources, cnb_dir, part_size)

    volumes = build_volumes(
        assets, part_size=part_size, full_sizes=full_sizes, full_md5s=full_md5s
    )
    manifest_path = release_dir / "manifest.json"
    write_manifest(
        manifest_path, version=version or sha, files=files, volumes=volumes
    )

    for src in sources:
        shutil.copy2(src, github_dir / src.name)
    shutil.copy2(manifest_path, github_dir / "manifest.json")
    shutil.copy2(manifest_path, cnb_dir / "manifest.json")

    github_digest = hashlib.sha256((github_dir / "manifest.json").read_bytes()).hexdigest()
    cnb_digest = hashlib.sha256((cnb_dir / "manifest.json").read_bytes()).hexdigest()
    if github_digest != cnb_digest:
        raise RuntimeError("github/cnb manifest.json sha256 mismatch")

    return files


def run_build(
    config: PipelineConfig,
    backend_name: str,
    *,
    force: bool = False,
    release_suffix: str | None = None,
) -> FetchReport:
    from kaa_data.release import gakumasu_diff_sha, make_build_report, write_build_report
    from kaa_data.release.versioning import format_manifest_version, resolve_release_suffix

    sha = gakumasu_diff_sha(config.gakumasu_diff)
    suffix = resolve_release_suffix(force=force, explicit=release_suffix)
    run_schema(config)
    task_manifest = run_tasks(config)
    fetch_report = run_sprites(config, backend_name, force=force)

    output_files = run_package(config, sha, version=format_manifest_version(sha, suffix))
    report = make_build_report(sha, backend_name, fetch_report, output_files)
    write_build_report(config.build_report_path, report)

    skipped_path = config.output_dir / "skipped_assets.json"
    with skipped_path.open("w", encoding="utf-8") as f:
        json.dump([s.to_json() for s in fetch_report.skipped], f, ensure_ascii=False, indent=2)

    return fetch_report


def run_release(
    config: PipelineConfig,
    *,
    force: bool = False,
    release_suffix: str | None = None,
    draft: bool = False,
    skip_cnb: bool = False,
    cnb_only: bool = False,
) -> None:
    from kaa_data.release import (
        CnbClient,
        CnbError,
        gakumasu_diff_sha,
        needs_release,
        publish_cnb,
        publish_github,
        write_release_notes,
    )
    from kaa_data.release.versioning import (
        format_data_tag,
        format_manifest_version,
        parse_data_tag,
        resolve_release_suffix,
    )

    sha = gakumasu_diff_sha(config.gakumasu_diff)
    if not cnb_only and not needs_release(sha, force=force):
        print(f"No release needed for {sha}")
        return

    suffix = resolve_release_suffix(force=force, explicit=release_suffix)
    tag = format_data_tag(sha, suffix)
    skipped = []
    skipped_path = config.output_dir / "skipped_assets.json"
    if skipped_path.exists():
        raw = json.loads(skipped_path.read_text(encoding="utf-8"))
        from kaa_data.models import SkippedAsset

        skipped = [SkippedAsset(x["id"], x["refId"], x.get("reason", "")) for x in raw]

    notes_path = config.root / "release_notes.md"
    extra_assets = [
        path
        for path in (config.output_dir / "skipped_assets.json", config.build_report_path)
        if path.exists()
    ]
    if cnb_only:
        write_release_notes(sha, skipped, notes_path)
    else:
        publish_github(
            tag,
            sha,
            config.release_dir / "github",
            skipped,
            notes_path,
            extra_assets=extra_assets,
            draft=draft,
        )

    if skip_cnb or not config.cnb_enabled:
        return
    token = os.environ.get("CNB_TOKEN", "").strip()
    if not token:
        raise CnbError("CNB_TOKEN 未设置，无法发布镜像")
    parsed = parse_data_tag(tag)
    version_label = (
        format_manifest_version(parsed[0], parsed[1]) if parsed is not None else sha
    )
    uploaded = publish_cnb(
        CnbClient(config.cnb_slug, token),
        tag,
        config.release_dir / "cnb",
        title=f"Game Data {version_label}",
        body=notes_path.read_text(encoding="utf-8"),
        target_commitish=config.cnb_target_commitish,
    )
    print(f"CNB mirrored: {len(uploaded)} asset(s) uploaded")


def run_mirror(
    config: PipelineConfig,
    tag: str,
    *,
    repo: str | None = None,
    workdir: Path | None = None,
) -> list[str]:
    import subprocess

    from kaa_data.models import FileInfo
    from kaa_data.package import build_volumes, write_manifest
    from kaa_data.release import CnbClient, CnbError, publish_cnb
    from kaa_data.release.versioning import format_manifest_version, parse_data_tag

    work = workdir or (config.output_dir / f"mirror-{tag}")
    work.mkdir(parents=True, exist_ok=True)
    cmd = [
        "gh", "release", "download", tag,
        "--dir", str(work), "--pattern", "*", "--clobber",
    ]
    if repo:
        cmd.extend(["--repo", repo])
    subprocess.run(cmd, check=True)

    payload = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
    version = payload["version"]
    files = {
        key: FileInfo(md5=value["md5"], size=value["size"])
        for key, value in payload["files"].items()
    }

    sources = [
        work / name
        for name in (
            "game.db.zst",
            "idol_cards.zip",
            "skill_cards.zip",
            "drinks.zip",
            "odekake.json",
        )
        if (work / name).exists()
    ]
    cnb_dir = work / "cnb"
    cnb_dir.mkdir(parents=True, exist_ok=True)
    assets, full_sizes, full_md5s = _collect_assets(sources, cnb_dir, config.part_size)
    volumes = build_volumes(
        assets,
        part_size=config.part_size,
        full_sizes=full_sizes,
        full_md5s=full_md5s,
    )
    write_manifest(
        cnb_dir / "manifest.json", version=version, files=files, volumes=volumes
    )

    token = os.environ.get("CNB_TOKEN", "").strip()
    if not token:
        raise CnbError("CNB_TOKEN 未设置，无法发布镜像")
    parsed = parse_data_tag(tag)
    version_label = (
        format_manifest_version(parsed[0], parsed[1]) if parsed is not None else version
    )
    return publish_cnb(
        CnbClient(config.cnb_slug, token),
        tag,
        cnb_dir,
        title=f"Game Data {version_label}",
        body=f"Mirror of GitHub release {tag}",
        target_commitish=config.cnb_target_commitish,
    )


def diff_backends(config: PipelineConfig) -> None:
    import hashlib

    from kaa_data.backends import get_backend

    reports: dict[str, dict[str, str]] = {}
    for name in ("gom", "campus"):
        out_dir = config.output_dir / f"sprites-{name}"
        alt = PipelineConfig.load(config.root)
        alt.sprites_dir = out_dir
        alt.tasks_path = config.output_dir / f"tasks-{name}.json"
        alt.ensure_output_dirs()

        manifest = build_tasks(config.game_db, out_dir)
        write_tasks(manifest, alt.tasks_path)
        backend = get_backend(name)
        backend.healthcheck(alt)
        backend.fetch(alt, manifest)

        files: dict[str, str] = {}
        for png in out_dir.rglob("*.png"):
            rel = png.relative_to(out_dir).as_posix()
            files[rel] = hashlib.md5(png.read_bytes()).hexdigest()
        reports[name] = files

    gom_files = reports["gom"]
    campus_files = reports["campus"]
    all_keys = sorted(set(gom_files) | set(campus_files))
    diff_count = 0
    for key in all_keys:
        gom_md5 = gom_files.get(key)
        campus_md5 = campus_files.get(key)
        if gom_md5 != campus_md5:
            diff_count += 1
            print(f"DIFF {key}: gom={gom_md5} campus={campus_md5}")
    print(f"Compared {len(all_keys)} files, {diff_count} differences")