"""成品 ZIP 打包（虚拟归档：只存元数据，直接读取现有 PNG）。

设计要点（对应需求）：
  * 建包只对“受理时已存在的成品”做一次快照：记录 PNG 路径、字节数、CRC32
    和 ZIP 布局偏移，**不复制 PNG 字节、不落盘 zip 文件**，归档里只存元数据；
  * ZIP 采用 STORE（不压缩），条目名即 ``<job_id>.png``；
  * 成品 PNG 一旦由调度器原子改名交付就不再被修改，因此同一个包在本次服务
    运行内每次下载都对应同一份字节；
  * 整包按“段（segment）”布局：每段要么是内存中的 ZIP 头尾字节，要么是
    指向现有 PNG 的文件段；Range 请求只打开并读取覆盖区间内的 PNG 字节；
  * 支持整包 GET 与单段 ``Range``（含 ``bytes=-N`` 后缀范围）；
  * 建包期间不持有调度器锁做文件 IO，出图与单图下载照常进行。
"""
from __future__ import annotations

import asyncio
import struct
import time
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# ZIP 固定签名
_LOCAL_FILE_HEADER = 0x04034B50
_CENTRAL_DIR_HEADER = 0x02014B50
_EOCD_SIGNATURE = 0x06054B50

# 固定 DOS 时间/日期（1980-01-01 00:00:00），保证同一包字节确定
_DOS_TIME = 0
_DOS_DATE = 0x21

_READ_CHUNK = 64 * 1024

SEG_BYTES = "bytes"   # 内存字节段（ZIP 头尾 / 中央目录）
SEG_FILE = "file"     # 文件段（直接引用现有 PNG，不复制内容）


@dataclass
class Segment:
    """归档字节流中的一段：[start, end) 全局偏移区间。"""
    kind: str
    start: int
    end: int
    data: bytes = b""          # kind=bytes 时有效
    path: Optional[str] = None  # kind=file 时有效

    @property
    def size(self) -> int:
        return self.end - self.start


@dataclass
class PackageEntry:
    job_id: str
    tile_id: str
    file_name: str          # ZIP 内条目名：<job_id>.png
    source_path: str        # 现有 PNG 的绝对路径（元数据引用）
    size: int
    crc32: int
    header_offset: int      # 本地文件头在归档中的偏移

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "tile_id": self.tile_id,
            "file_name": self.file_name,
            "size": self.size,
            "crc32": f"{self.crc32:08x}",
            "header_offset": self.header_offset,
            "source_path": self.source_path,
            "thumbnail_url": f"/jobs/{self.job_id}/thumbnail",
        }


@dataclass
class Package:
    package_id: str
    entries: list[PackageEntry]
    segments: list[Segment]
    total_size: int
    created_at: float = field(default_factory=time.monotonic)
    not_ready: list[dict] = field(default_factory=list)
    unknown_job_ids: list[str] = field(default_factory=list)

    @property
    def file_name(self) -> str:
        return f"package-{self.package_id[:8]}.zip"

    def to_dict(self) -> dict:
        return {
            "package_id": self.package_id,
            "status": "ready",
            "entry_count": len(self.entries),
            "total_size": self.total_size,
            "archive_url": f"/packages/{self.package_id}/archive",
            "file_name": self.file_name,
            "entries": [e.to_dict() for e in self.entries],
            "not_ready": self.not_ready,
            "unknown_job_ids": self.unknown_job_ids,
            "created_at": self.created_at,
        }

    def source_paths(self) -> list[str]:
        return [e.source_path for e in self.entries]

    def iter_chunks(self, start: int, end_inclusive: int):
        """生成归档 [start, end_inclusive] 区间的字节块。

        只对覆盖到的文件段执行 open/seek/read，绝不读取区间外的 PNG 字节。
        """
        if start < 0 or end_inclusive >= self.total_size or start > end_inclusive:
            raise ValueError(f"bad range {start}-{end_inclusive} / {self.total_size}")
        for seg in self.segments:
            if seg.end <= start:
                continue
            if seg.start > end_inclusive:
                break
            local_start = max(start, seg.start) - seg.start
            local_end = min(end_inclusive, seg.end - 1) - seg.start
            if seg.kind == SEG_BYTES:
                yield seg.data[local_start:local_end + 1]
                continue
            # 文件段：按需打开、定位，只读覆盖到的字节
            with open(seg.path, "rb") as fh:  # noqa: ASYNC230 - 缩略图 PNG 很小
                if local_start:
                    fh.seek(local_start)
                remaining = local_end - local_start + 1
                while remaining > 0:
                    chunk = fh.read(min(_READ_CHUNK, remaining))
                    if not chunk:
                        raise EOFError(
                            f"源 PNG 提前结束: {seg.path}")
                    remaining -= len(chunk)
                    yield chunk


def _local_file_header(name: bytes, crc: int, size: int) -> bytes:
    return struct.pack(
        "<IHHHHHIIIHH",
        _LOCAL_FILE_HEADER,
        20,          # 解压所需版本
        0,           # 标志位
        0,           # 压缩方式：0 = STORE（不压缩）
        _DOS_TIME,
        _DOS_DATE,
        crc,
        size,        # 压缩后大小（STORE 下等于原大小）
        size,        # 原始大小
        len(name),
        0,           # 无 extra 字段
    ) + name


def _central_dir_header(name: bytes, crc: int, size: int,
                        header_offset: int) -> bytes:
    return struct.pack(
        "<IHHHHHHIIIHHHHHII",
        _CENTRAL_DIR_HEADER,
        20,          # 制作版本
        20,          # 解压所需版本
        0,           # 标志位
        0,           # STORE
        _DOS_TIME,
        _DOS_DATE,
        crc,
        size,
        size,
        len(name),
        0, 0,        # extra / comment 长度
        0,           # 起始盘号
        0,           # 内部属性
        0,           # 外部属性
        header_offset,
    ) + name


def _eocd(entry_count: int, cd_size: int, cd_offset: int) -> bytes:
    return struct.pack(
        "<IHHHHIIH",
        _EOCD_SIGNATURE,
        0, 0,                         # 盘号
        entry_count, entry_count,     # 本盘 / 全部条目数
        cd_size,
        cd_offset,
        0,                            # 无注释
    )


class PackageManager:
    """内存态包注册表：包只在本次服务运行内有效。"""

    def __init__(self) -> None:
        self._packages: dict[str, Package] = {}
        self._lock = asyncio.Lock()

    async def list_packages(self) -> list[Package]:
        async with self._lock:
            return list(self._packages.values())

    async def get_package(self, package_id: str) -> Optional[Package]:
        async with self._lock:
            return self._packages.get(package_id)

    async def build_package(self, product_snapshot: dict,
                            not_ready: list[dict],
                            unknown_job_ids: list[str]) -> Package:
        """根据成品快照构建包（快照由 JobManager 在其锁内给出）。

        product_snapshot: {job_id: {"tile_id", "result_path"}}
        """
        package_id = uuid.uuid4().hex
        # 文件 IO 放到锁外；注册本身在锁内完成
        entries, segments = await asyncio.to_thread(
            self._build_layout, product_snapshot)
        pkg = Package(
            package_id=package_id,
            entries=entries,
            segments=segments,
            total_size=segments[-1].end if segments else 0,
            not_ready=not_ready,
            unknown_job_ids=list(unknown_job_ids),
        )
        async with self._lock:
            self._packages[package_id] = pkg
        return pkg

    @staticmethod
    def _build_layout(product_snapshot: dict
                      ) -> tuple[list[PackageEntry], list[Segment]]:
        entries: list[PackageEntry] = []
        segments: list[Segment] = []
        offset = 0

        def append_bytes(data: bytes) -> None:
            nonlocal offset
            if not data:
                return
            segments.append(
                Segment(SEG_BYTES, offset, offset + len(data), data=data))
            offset += len(data)

        def append_file(path: str, size: int) -> None:
            nonlocal offset
            segments.append(
                Segment(SEG_FILE, offset, offset + size, path=path))
            offset += size

        for job_id, info in product_snapshot.items():
            source = Path(info["result_path"])
            # 建包时完整读一次仅用于核算 CRC32 与字节数；读完即释放，不缓存内容
            crc = 0
            size = 0
            with open(source, "rb") as fh:
                while True:
                    chunk = fh.read(_READ_CHUNK)
                    if not chunk:
                        break
                    crc = zlib.crc32(chunk, crc)
                    size += len(chunk)
            crc &= 0xFFFFFFFF

            name = f"{job_id}.png".encode("ascii")
            header_offset = offset
            append_bytes(_local_file_header(name, crc, size))
            append_file(str(source), size)
            entries.append(PackageEntry(
                job_id=job_id,
                tile_id=info["tile_id"],
                file_name=name.decode("ascii"),
                source_path=str(source),
                size=size,
                crc32=crc,
                header_offset=header_offset,
            ))

        cd_offset = offset
        cd_blob = bytearray()
        for entry in entries:
            cd_blob += _central_dir_header(
                entry.file_name.encode("ascii"),
                entry.crc32, entry.size, entry.header_offset)
        append_bytes(bytes(cd_blob))
        append_bytes(_eocd(len(entries), len(cd_blob), cd_offset))
        return entries, segments
