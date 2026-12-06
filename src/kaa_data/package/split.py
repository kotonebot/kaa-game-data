from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

_CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class PartInfo:
    name: str
    size: int
    md5: str


def file_md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def split_asset(src: Path, out_dir: Path, *, part_size: int) -> list[PartInfo]:
    """把 src 裸切到 out_dir，返回卷信息。

    src 大小小于等于 part_size 时不切分，原样复制为 out_dir/src.name，
    返回单元素列表，调用方据此决定是否写入 manifest.volumes。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    size = src.stat().st_size
    if size <= part_size:
        dest = out_dir / src.name
        shutil.copyfile(src, dest)
        return [PartInfo(name=src.name, size=size, md5=file_md5(dest))]

    parts: list[PartInfo] = []
    index = 1
    name = f"{src.name}.part{index:03d}"
    h = hashlib.md5()
    written = 0
    dest: BinaryIO | None = None
    try:
        with src.open("rb") as f_in:
            for chunk in iter(lambda: f_in.read(_CHUNK_SIZE), b""):
                offset = 0
                while offset < len(chunk):
                    if dest is None:
                        dest = (out_dir / name).open("wb")
                    take = min(part_size - written, len(chunk) - offset)
                    piece = chunk[offset : offset + take]
                    dest.write(piece)
                    h.update(piece)
                    written += take
                    offset += take
                    if written == part_size:
                        dest.close()
                        dest = None
                        parts.append(PartInfo(name=name, size=written, md5=h.hexdigest()))
                        index += 1
                        name = f"{src.name}.part{index:03d}"
                        h = hashlib.md5()
                        written = 0
    finally:
        if dest is not None:
            dest.close()
    if written:
        parts.append(PartInfo(name=name, size=written, md5=h.hexdigest()))
    return parts
