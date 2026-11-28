"""Fetch, verify & stream real Dukascopy XAUUSD millisecond Bid/Ask tick data.

Primary mirror: Touhid-HZ/xauusd-tick-data-{2024,2025,2026} (MIT license, extracted from
Dukascopy Bank SA public feed with millisecond UTC timestamps, Bid/Ask prices & volumes).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import time
import urllib.request
from typing import Any, Iterator

import numpy as np

REPO_TEMPLATE = "https://raw.githubusercontent.com/Touhid-HZ/xauusd-tick-data-{year}/main"
DOWNLOAD_TEMPLATE = "https://github.com/Touhid-HZ/xauusd-tick-data-{year}/raw/main/data/tick/{filename}"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "dukascopy_xauusd"


@dataclass(frozen=True, slots=True)
class WeeklyFileSpec:
    year: int
    filename: str
    date_from: str
    date_to_exclusive: str
    rows: int
    compressed_bytes: int
    sha256: str | None = None


def fetch_year_manifest(year: int, timeout: float = 20.0) -> tuple[dict[str, Any], list[WeeklyFileSpec]]:
    """Fetch DATA_STATUS.json manifest for a calendar year (2024, 2025, or 2026)."""
    url = f"{REPO_TEMPLATE.format(year=year)}/DATA_STATUS.json"
    req = urllib.request.Request(url, headers={"User-Agent": "lrbot-dukascopy-fetcher/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        meta = json.loads(resp.read().decode("utf-8"))

    raw_files = meta.get("files")
    if raw_files is None:
        raw_files = meta.get("years", {}).get(str(year), {}).get("files", [])

    specs: list[WeeklyFileSpec] = []
    for entry in raw_files:
        specs.append(
            WeeklyFileSpec(
                year=year,
                filename=str(entry["file"]),
                date_from=str(entry.get("date_from", "")),
                date_to_exclusive=str(entry.get("date_to_exclusive", "")),
                rows=int(entry.get("rows", 0)),
                compressed_bytes=int(entry.get("compressed_bytes", 0)),
                sha256=entry.get("sha256"),
            )
        )
    return meta, specs


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_weekly_file(
    spec: WeeklyFileSpec,
    out_dir: Path,
    *,
    retries: int = 3,
    timeout: float = 60.0,
) -> tuple[Path, bool]:
    """Download one weekly .csv.gz tick file with byte-size & optional SHA256 verification."""
    year_dir = out_dir / str(spec.year)
    year_dir.mkdir(parents=True, exist_ok=True)
    dest = year_dir / spec.filename

    if dest.exists() and dest.stat().st_size == spec.compressed_bytes and spec.compressed_bytes > 0:
        if spec.sha256 is None or _file_sha256(dest) == spec.sha256:
            return dest, False

    url = DOWNLOAD_TEMPLATE.format(year=spec.year, filename=spec.filename)
    tmp = dest.with_suffix(".part")
    last_err: Exception | None = None

    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "lrbot-dukascopy-fetcher/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open("wb") as out:
                while True:
                    chunk = resp.read(1 << 18)
                    if not chunk:
                        break
                    out.write(chunk)
            if spec.compressed_bytes > 0 and tmp.stat().st_size != spec.compressed_bytes:
                raise IOError(
                    f"Size mismatch for {spec.filename}: got {tmp.stat().st_size}, expected {spec.compressed_bytes}"
                )
            if spec.sha256 and _file_sha256(tmp) != spec.sha256:
                raise IOError(f"SHA256 mismatch for {spec.filename}")
            tmp.replace(dest)
            return dest, True
        except Exception as exc:
            last_err = exc
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            if attempt < retries:
                time.sleep(1.5 * attempt)

    raise RuntimeError(f"Failed downloading {spec.filename} after {retries} attempts: {last_err}")


def fetch_xauusd_ticks(
    years: list[int],
    out_dir: Path = DEFAULT_CACHE_DIR,
    *,
    workers: int = 8,
    progress: bool = True,
) -> dict[str, Any]:
    """Download & verify all weekly XAUUSD Bid/Ask tick files for the requested years."""
    out_dir.mkdir(parents=True, exist_ok=True)
    all_specs: list[WeeklyFileSpec] = []
    manifests: dict[str, Any] = {}

    for yr in sorted(years):
        meta, specs = fetch_year_manifest(yr)
        manifests[str(yr)] = meta
        all_specs.extend(specs)

    t0 = time.time()
    downloaded = 0
    cached = 0
    total_bytes = 0
    total_rows = 0

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(download_weekly_file, s, out_dir): s for s in all_specs}
        done = 0
        for fut in as_completed(futs):
            spec = futs[fut]
            path, was_dl = fut.result()
            done += 1
            if was_dl:
                downloaded += 1
            else:
                cached += 1
            total_bytes += path.stat().st_size
            total_rows += spec.rows
            if progress and (done % 15 == 0 or done == len(all_specs)):
                dt = max(0.01, time.time() - t0)
                print(
                    f"[fetch] {done}/{len(all_specs)} files "
                    f"({total_bytes/1e6:.1f} MB, {total_rows:,} ticks, {dt:.1f}s)",
                    flush=True,
                )

    summary = {
        "years": sorted(years),
        "out_dir": str(out_dir),
        "files_total": len(all_specs),
        "files_downloaded": downloaded,
        "files_cached": cached,
        "compressed_bytes": total_bytes,
        "compressed_mb": round(total_bytes / 1e6, 2),
        "expected_ticks": total_rows,
        "elapsed_s": round(time.time() - t0, 2),
        "coverage_from": all_specs[0].date_from if all_specs else None,
        "coverage_to_exclusive": all_specs[-1].date_to_exclusive if all_specs else None,
    }
    (out_dir / "manifest_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def list_local_tick_files(data_dir: Path = DEFAULT_CACHE_DIR, years: list[int] | None = None) -> list[Path]:
    """Return all downloaded weekly .csv.gz files in chronological order."""
    if years is None:
        return sorted(data_dir.glob("*/*.csv.gz"))
    out: list[Path] = []
    for yr in sorted(years):
        out.extend(sorted((data_dir / str(yr)).glob("*.csv.gz")))
    return out


def iter_ticks_from_gz(gz_path: Path) -> Iterator[tuple[int, float, float]]:
    """Yield `(epoch_ms, bid, ask)` from one Dukascopy weekly .csv.gz file."""
    with gzip.open(gz_path, "rt", encoding="utf-8") as fh:
        header = fh.readline()
        if not header:
            return
        for line in fh:
            parts = line.rstrip("\n").split(",")
            if len(parts) < 3:
                continue
            # Fast ISO parse: 'YYYY-MM-DD HH:MM:SS.mmm'
            ts_str = parts[0]
            dt = datetime(
                int(ts_str[0:4]),
                int(ts_str[5:7]),
                int(ts_str[8:10]),
                int(ts_str[11:13]),
                int(ts_str[14:16]),
                int(ts_str[17:19]),
                int(ts_str[20:23]) * 1000,
                tzinfo=timezone.utc,
            )
            ms = int(dt.timestamp() * 1000)
            ask = float(parts[1])
            bid = float(parts[2])
            yield ms, bid, ask
