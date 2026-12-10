"""Publish per-day CN OHLCV files that the ChanLun Android app can consume directly.

Data source: 通达信 ``hsjday.zip`` — the same package the app imports locally, so the
numbers are byte-for-byte identical to the app's cache:

- stock prices: raw int / 100
- ETF prices:   raw int / 1000  (three decimals)
- volume:       raw int
- prices are 不复权

Output (one file per trading day, so the phone only downloads the days it is missing)::

    out/2026-12-08.ndjson.gz    code,open,high,low,close,volume
    data/manifest.json          {"latest": ..., "days": [...], "counts": {...}}

The NDJSON files are uploaded as GitHub Release assets by the workflow; only the tiny
manifest is committed to git.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import logging
import struct
import urllib.request
import zipfile
from pathlib import Path
from typing import IO

logger = logging.getLogger(__name__)

DEFAULT_URL = "https://data.tdx.com.cn/vipdoc/hsjday.zip"
RECORD = struct.Struct("<IIIIIfII")  # date, open, high, low, close, amount, volume, reserved

ETF_PREFIXES = ("sh51", "sh56", "sh58", "sz159")


def is_a_stock(code: str) -> bool:
    """Mirror StockUniverse.isAStock in the Android app."""
    if not (code.startswith("sh") or code.startswith("sz") or code.startswith("bj")):
        return False
    n = code[2:]
    if code.startswith("sh"):
        return n[:3] in {"600", "601", "603", "605", "688", "689"}
    if code.startswith("sz"):
        return n[:3] in {"000", "001", "002", "003", "300", "301", "302"}
    return n[:2] in {"43", "83", "87", "88", "92"}


def is_etf(code: str) -> bool:
    """Mirror StockUniverse.isEtf in the Android app."""
    return code.startswith(ETF_PREFIXES)


def price_divisor(code: str) -> float:
    """Stocks carry two decimals, ETF/fund three (same rule as TdxImporter.kt)."""
    return 1000.0 if is_etf(code) else 100.0


def parse_day_bytes(raw: bytes, code: str, limit: int) -> list[tuple[str, float, float, float, float, int]]:
    """Parse the tail of a TDX ``.day`` file into OHLCV rows."""
    divisor = price_divisor(code)
    start = max(0, len(raw) // RECORD.size - limit)
    rows: list[tuple[str, float, float, float, float, int]] = []
    for offset in range(start * RECORD.size, len(raw) - RECORD.size + 1, RECORD.size):
        date, open_, high, low, close, _amount, volume, _reserved = RECORD.unpack_from(raw, offset)
        if date < 19900101 or close <= 0 or high <= 0 or low <= 0:
            continue
        text = str(date)
        day = f"{text[:4]}-{text[4:6]}-{text[6:]}"
        rows.append(
            (
                day,
                round(open_ / divisor, 3),
                round(high / divisor, 3),
                round(low / divisor, 3),
                round(close / divisor, 3),
                volume,
            )
        )
    return rows


def collect(zip_path: Path, limit: int) -> dict[str, list[tuple[str, float, float, float, float, int]]]:
    """Read every eligible ``vipdoc/*/lday/*.day`` entry and group rows by date."""
    by_day: dict[str, list[tuple[str, float, float, float, float, int]]] = {}
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            if not name.endswith(".day") or "/lday/" not in name:
                continue
            # vipdoc/sh/lday/sh600000.day -> sh600000
            parts = name.split("/")
            market = parts[-3] if len(parts) >= 3 else ""
            code = Path(parts[-1]).stem
            if market not in {"sh", "sz", "bj"} or not code.startswith(market):
                code = market + code if market in {"sh", "sz", "bj"} else code
            if not (is_a_stock(code) or is_etf(code)):
                continue
            raw = archive.read(info)
            for day, open_, high, low, close, volume in parse_day_bytes(raw, code, limit):
                by_day.setdefault(day, []).append((code, open_, high, low, close, volume))
    return by_day


def write_days(
    by_day: dict[str, list[tuple[str, float, float, float, float, int]]],
    out_dir: Path,
    only: set[str] | None = None,
) -> list[str]:
    """Write one gzip NDJSON file per day and return the sorted trading days."""
    out_dir.mkdir(parents=True, exist_ok=True)
    days = sorted(day for day in by_day if only is None or day in only)
    for day in days:
        rows = sorted(by_day[day])
        with gzip.open(out_dir / f"{day}.ndjson.gz", "wt", encoding="utf-8", newline="\n") as handle:
            for code, open_, high, low, close, volume in rows:
                handle.write(f"{code},{open_:.3f},{high:.3f},{low:.3f},{close:.3f},{volume}\n")
        logger.info("%s -> %d rows", day, len(rows))
    return days


def load_manifest(path: Path) -> dict:
    """Read the previously published manifest, tolerating a missing/corrupt file."""
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("ignoring unreadable manifest %s", path)
        return {}


def write_manifest(
    by_day: dict[str, list[tuple[str, float, float, float, float, int]]],
    path: Path,
    previous: dict,
    history_days: int,
    *,
    source: str | None = None,
) -> dict:
    """Merge today's snapshot into the cumulative manifest the app reads first.

    The manifest is cumulative: every trading day ever published stays listed (up to
    ``history_days``), so a phone that was off for months can still fetch the backlog
    instead of ending up with a hole in its K-line series.
    """
    merged = sorted(set(previous.get("days", [])) | set(by_day))
    merged = merged[-history_days:]
    merged_set = set(merged)
    counts = {
        day: count for day, count in (previous.get("counts") or {}).items() if day in merged_set
    }
    counts.update({day: len(rows) for day, rows in by_day.items() if day in merged_set})
    manifest = {
        "latest": merged[-1] if merged else None,
        "days": merged,
        "counts": counts,
        "generated": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source or previous.get("source", ""),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def source_unchanged(previous: dict, fingerprint: str) -> bool:
    """Whether a HEAD fingerprint proves the remote ZIP has not changed."""
    return bool(fingerprint) and previous.get("source") == fingerprint


def remote_source(url: str) -> str:
    """Read the ZIP version without downloading its 500MB+ body."""
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "open-stock-data/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.headers.get("Last-Modified") or response.headers.get("ETag") or ""
    except OSError as exc:
        logger.warning("source HEAD failed, will download normally: %s", exc)
        return ""


def download(url: str, dest: Path) -> Path:
    """Stream the 500MB+ archive to disk without loading it into memory."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    logger.info("downloading %s", url)
    with urllib.request.urlopen(url, timeout=120) as response, dest.open("wb") as handle:
        _copy(response, handle)  # type: ignore[arg-type]
    logger.info("downloaded %.1f MB", dest.stat().st_size / 1024 / 1024)
    return dest


def _copy(source: IO[bytes], target: IO[bytes]) -> None:
    while chunk := source.read(1024 * 1024):
        target.write(chunk)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--zip", type=Path, default=None, help="use an existing hsjday.zip")
    parser.add_argument("--days", type=int, default=40, help="trading days to keep per symbol / per run window")
    parser.add_argument("--history-days", type=int, default=750, help="days retained in the cumulative manifest")
    parser.add_argument("--out", type=Path, default=Path("out"))
    parser.add_argument("--manifest", type=Path, default=Path("data/manifest.json"))
    parser.add_argument("--force", action="store_true", help="rebuild even when the source ZIP is unchanged")
    args = parser.parse_args()

    previous = load_manifest(args.manifest)
    use_local_zip = args.zip is not None and args.zip.exists()
    source = "" if use_local_zip else remote_source(args.url)
    if not args.force and not use_local_zip and source_unchanged(previous, source):
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "written.txt").write_text("", encoding="utf-8")
        print(json.dumps({"unchanged": True, "latest": previous.get("latest"), "source": source}))
        return

    zip_path = args.zip if use_local_zip else download(args.url, Path("/tmp/hsjday.zip"))
    by_day = collect(zip_path, args.days)
    if not by_day:
        raise SystemExit("no bars parsed from the TDX package")

    # Keep only the newest N trading days globally: delisted symbols still carry their
    # own last N records, which would otherwise add thousands of stale dates.
    all_days = sorted(by_day)
    if len(all_days) > args.days:
        keep = set(all_days[-args.days :])
        by_day = {day: rows for day, rows in by_day.items() if day in keep}

    # Only emit days that are not published yet: the release keeps every file, so
    # re-uploading the same 40 files every night would be pure waste.
    known = set(previous.get("days", []))
    missing = {day for day in by_day if day not in known}
    if by_day:
        # 收盘数据可能被交易所修正, 最新一天始终重写。
        missing.add(max(by_day))
    days = write_days(by_day, args.out, missing)
    (args.out / "written.txt").write_text("".join(f"{day}\n" for day in days), encoding="utf-8")

    manifest = write_manifest(by_day, args.manifest, previous, args.history_days, source=source)
    print(
        json.dumps(
            {
                "latest": manifest["latest"],
                "new_days": len(days),
                "history": len(manifest["days"]),
                "rows": sum(manifest["counts"].values()),
            }
        )
    )


if __name__ == "__main__":
    main()
