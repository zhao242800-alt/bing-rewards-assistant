"""Build lightweight source hot-update bundle (~80 KB) and optional full portable ZIP."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import sys
import zipfile

APP_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = APP_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from src.version import APP_VERSION, SOURCE_BUNDLE_PREFIX  # noqa: E402


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _iter_source_bundle_files(root: Path) -> list[tuple[Path, str]]:
    """Collect allowlisted lightweight source & doc files for hot updates (never data/logs/runtime)."""
    app_dir = root / "app"
    files: list[tuple[Path, str]] = []

    for rel in (
        "app/app.py",
        "app/apply_update.py",
        "app/make_release_bundle.py",
        "app/requirements.txt",
        "app/LICENSE",
        "README.md",
        "启动助手.vbs",
    ):
        p = root / rel
        if p.is_file():
            files.append((p, rel))

    for sub in ("src", "tests"):
        base = app_dir / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo"):
                continue
            rel = p.relative_to(root).as_posix()
            files.append((p, rel))

    return files


def build_source_bundle(root: Path, out_dir: Path, version: str = APP_VERSION) -> tuple[Path, str]:
    """Create bing-rewards-src-v<version>.zip and return (zip_path, sha256_hex)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    clean_ver = version.lstrip("vV")
    zip_path = out_dir / f"{SOURCE_BUNDLE_PREFIX}v{clean_ver}.zip"

    entries = _iter_source_bundle_files(root)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for src_path, arcname in entries:
            zf.write(src_path, arcname)

    return zip_path, _sha256_file(zip_path)


def build_portable_bundle(root: Path, out_dir: Path, version: str = APP_VERSION) -> tuple[Path, str]:
    """Create full first-time portable ZIP containing 启动助手.vbs, README.md, app/ (excluding data/logs)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    clean_ver = version.lstrip("vV")
    zip_path = out_dir / f"bing-rewards-portable-v{clean_ver}.zip"

    excluded_parts = {"__pycache__", ".pytest_cache", ".git", "data", "logs", "dist", "build"}
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for root_file in ("启动助手.vbs", "README.md"):
            p = root / root_file
            if p.is_file():
                zf.write(p, root_file)
        app_base = root / "app"
        if app_base.is_dir():
            for p in sorted(app_base.rglob("*")):
                if not p.is_file():
                    continue
                if any(part in excluded_parts for part in p.parts) or p.suffix in (".pyc", ".pyo"):
                    continue
                zf.write(p, p.relative_to(root).as_posix())

    return zip_path, _sha256_file(zip_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Bing Rewards Assistant release bundles")
    parser.add_argument("--version", default=APP_VERSION, help="Release version (default: src.version.APP_VERSION)")
    parser.add_argument("--out-dir", default=str(PROJECT_ROOT / "dist"), help="Output directory")
    parser.add_argument("--portable", action="store_true", help="Also build full portable first-time ZIP")
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    checksums: list[str] = []

    src_zip, src_sha = build_source_bundle(PROJECT_ROOT, out_dir, args.version)
    checksums.append(f"{src_sha}  {src_zip.name}")
    print(f"[OK] Source hot-update bundle: {src_zip} ({src_zip.stat().st_size:,} bytes, sha256={src_sha})")

    if args.portable:
        port_zip, port_sha = build_portable_bundle(PROJECT_ROOT, out_dir, args.version)
        checksums.append(f"{port_sha}  {port_zip.name}")
        print(f"[OK] Full portable bundle:     {port_zip} ({port_zip.stat().st_size:,} bytes, sha256={port_sha})")

    sums_path = out_dir / "sha256sums.txt"
    sums_path.write_text("\n".join(checksums) + "\n", encoding="utf-8")
    print(f"[OK] Checksums written:        {sums_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
