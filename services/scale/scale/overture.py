"""Read Overture Maps features for one small site straight from the public bucket.

Overture publishes GeoParquet partitioned by location. A shipped index records the extent of every
file, so a query reads the footer and a few row groups of the one or two files that touch the site
(about 5 MB) instead of depending on a shared Overpass server.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path
import re
import time
from typing import Any

import httpx
import pyarrow.compute as pc
import pyarrow.parquet as pq
import shapely

from .schemas import BBox
from .sources import SourceError

BUCKET = "https://overturemaps-us-west-2.s3.amazonaws.com"
PACKAGED_INDEX = Path(__file__).parent / "data" / "overture_index.json"
THEMES = {
    "building": "theme=buildings/type=building",
    "segment": "theme=transportation/type=segment",
    "place": "theme=places/type=place",
    "water": "theme=base/type=water",
    "infrastructure": "theme=base/type=infrastructure",
}
RELEASE_CHECK_SECONDS = 24 * 3600


class RemoteFile(io.RawIOBase):
    """Seekable view of one object that keeps the footer in memory."""

    def __init__(self, client: httpx.Client, key: str, size: int, tail: int = 1 << 20) -> None:
        super().__init__()
        self.client, self.key, self.size, self.position = client, key, size, 0
        self.tail_start = max(0, size - tail)
        self.tail = b""

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self.position = {io.SEEK_SET: 0, io.SEEK_CUR: self.position, io.SEEK_END: self.size}[whence] + offset
        return self.position

    def _range(self, start: int, stop: int) -> bytes:
        for attempt in range(4):
            try:
                response = self.client.get(f"{BUCKET}/{self.key}",
                                           headers={"Range": f"bytes={start}-{stop - 1}"})
                response.raise_for_status()
                if response.status_code != 206 or len(response.content) != stop - start:
                    raise httpx.HTTPError("range request returned an unexpected size")
                return response.content
            except httpx.HTTPError:
                if attempt == 3:
                    raise
                time.sleep(.4 * 2 ** attempt)
        raise AssertionError("unreachable")

    def read(self, count: int = -1) -> bytes:
        stop = self.size if count < 0 else min(self.size, self.position + count)
        start, self.position = self.position, max(self.position, stop)
        if stop <= start:
            return b""
        if start >= self.tail_start:
            self.tail = self.tail or self._range(self.tail_start, self.size)
            return self.tail[start - self.tail_start:stop - self.tail_start]
        return self._range(start, stop)

    def readinto(self, buffer: Any) -> int:
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)


def row_group_extents(metadata: pq.FileMetaData) -> list[tuple[float, float, float, float]]:
    if not metadata.num_row_groups:
        return []
    first = metadata.row_group(0)
    columns = {first.column(i).path_in_schema: i for i in range(metadata.num_columns)}
    output = []
    for number in range(metadata.num_row_groups):
        group = metadata.row_group(number)
        stats = [group.column(columns[f"bbox.{name}"]).statistics
                 for name in ("xmin", "ymin", "xmax", "ymax")]
        output.append((stats[0].min, stats[1].min, stats[2].max, stats[3].max))
    return output


def overlaps(extent: Any, bbox: BBox) -> bool:
    west, south, east, north = extent
    return west <= bbox.east and east >= bbox.west and south <= bbox.north and north >= bbox.south


class OvertureSource:
    name = "Overture Maps"

    def __init__(self, cache_dir: Path, timeout_seconds: float = 45,
                 cache_ttl_hours: int = 168) -> None:
        self.cache_dir, self.cache_ttl_seconds = cache_dir, cache_ttl_hours * 3600
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.client = httpx.Client(timeout=min(timeout_seconds, 45),
                                   limits=httpx.Limits(max_connections=16))
        self._releases: tuple[float, list[str]] | None = None

    def fetch(self, kind: str, bbox: BBox, columns: list[str]) -> tuple[list[dict[str, Any]], str]:
        """Return features whose bounding box touches the site, plus the release they came from."""
        try:
            release = self.release()
            key = hashlib.sha256(json.dumps([release, kind, bbox.model_dump(), sorted(columns)])
                                 .encode()).hexdigest()
            path = self.cache_dir / f"{key}.json"
            if path.exists() and time.time() - path.stat().st_mtime < self.cache_ttl_seconds:
                return json.loads(path.read_text(encoding="utf-8")), release
            rows = self._read(kind, release, bbox, columns)
            text = json.dumps(rows, ensure_ascii=False, default=str)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(text, encoding="utf-8")
            temporary.replace(path)
            return json.loads(text), release
        except (httpx.HTTPError, OSError, ValueError, KeyError) as error:
            raise SourceError("OVERTURE_UNAVAILABLE",
                              f"Overture Maps could not be read ({type(error).__name__})") from error

    def _read(self, kind: str, release: str, bbox: BBox, columns: list[str]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for key, size, *extent in self.index(kind, release):
            if not overlaps(extent, bbox):
                continue
            file = pq.ParquetFile(io.BufferedReader(RemoteFile(self.client, key, size), 1 << 16),
                                  pre_buffer=True)
            groups = [number for number, item in enumerate(row_group_extents(file.metadata))
                      if overlaps(item, bbox)]
            if not groups:
                continue
            available = [name for name in columns if name in file.schema_arrow.names]
            table = file.read_row_groups(groups, columns=sorted({*available, "bbox", "geometry"}))
            box = table["bbox"].combine_chunks()
            table = table.filter(pc.and_(
                pc.and_(pc.less_equal(box.field("xmin"), bbox.east),
                        pc.greater_equal(box.field("xmax"), bbox.west)),
                pc.and_(pc.less_equal(box.field("ymin"), bbox.north),
                        pc.greater_equal(box.field("ymax"), bbox.south))))
            for row in table.to_pylist():
                row["geometry"] = shapely.geometry.mapping(shapely.from_wkb(row["geometry"]))
                rows.append(row)
        return rows

    def releases(self) -> list[str]:
        if self._releases is None or time.time() - self._releases[0] > RELEASE_CHECK_SECONDS:
            response = self.client.get(BUCKET, params={
                "list-type": "2", "prefix": "release/", "delimiter": "/"})
            response.raise_for_status()
            found = sorted(set(re.findall(r"<Prefix>release/([\d.-]+)/</Prefix>", response.text)))
            if not found:
                raise ValueError("no Overture release is listed")
            self._releases = (time.time(), found)
        return self._releases[1]

    def release(self) -> str:
        """Overture keeps only recent releases, so a shipped index eventually expires."""
        available = self.releases()
        packaged = json.loads(PACKAGED_INDEX.read_text(encoding="utf-8"))["release"]
        return packaged if packaged in available else available[-1]

    def index(self, kind: str, release: str) -> list[list[Any]]:
        packaged = json.loads(PACKAGED_INDEX.read_text(encoding="utf-8"))
        if packaged["release"] == release and kind in packaged["files"]:
            prefix = f"release/{release}/{THEMES[kind]}/"
            return [[prefix + name, *rest] for name, *rest in packaged["files"][kind]]
        path = self.cache_dir / f"index-{release}-{kind}.json"
        if not path.exists():
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.build_index(kind, release)), encoding="utf-8")
            temporary.replace(path)
        return json.loads(path.read_text(encoding="utf-8"))

    def build_index(self, kind: str, release: str) -> list[list[Any]]:
        """Read every footer once. Buildings are the largest theme at about 400 MB of footers."""
        with ThreadPoolExecutor(8) as executor:
            return list(executor.map(self._file_extent, self._list(release, kind)))

    def _file_extent(self, item: tuple[str, int]) -> list[Any]:
        key, size = item
        extents = row_group_extents(pq.read_metadata(
            io.BufferedReader(RemoteFile(self.client, key, size), 1 << 16)))
        west, south = (min(value[i] for value in extents) for i in (0, 1))
        east, north = (max(value[i] for value in extents) for i in (2, 3))
        # Round outwards so a feature on the edge of a file is never missed.
        return [key, size, *(round(value, 4) for value in (
            west - 1e-4, south - 1e-4, east + 1e-4, north + 1e-4))]

    def _list(self, release: str, kind: str) -> list[tuple[str, int]]:
        found: list[tuple[str, int]] = []
        token = None
        while True:
            params = {"list-type": "2", "prefix": f"release/{release}/{THEMES[kind]}/"}
            if token:
                params["continuation-token"] = token
            response = self.client.get(BUCKET, params=params)
            response.raise_for_status()
            found += [(key, int(size)) for key, size in re.findall(
                r"<Key>([^<]+\.parquet)</Key>.*?<Size>(\d+)</Size>", response.text, re.S)]
            match = re.search(r"<NextContinuationToken>([^<]+)<", response.text)
            if not match:
                return found
            token = match[1]
