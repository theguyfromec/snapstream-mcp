"""Build the shareable install package: dist/snapstream-mcp-<version>.zip.

    .venv\\Scripts\\python.exe tools\\build_package.py [--out-dir DIR]

The zip holds one folder, snapstream-mcp-<version>/, with:
  snapstream_mcp-<version>-py3-none-any.whl   the package (dependencies come from PyPI at install)
  install.ps1                                  Windows installer
  install.sh                                   macOS installer (also works on Linux)
  INSTALL.md                                   instructions (docs/INSTALL.md)
  PASTE-THIS-PROMPT.txt                        the prompt to paste into Claude Desktop's Code tab

The wheel is built here with the standard library only (no setuptools, no network), from the
package list, package data, dependencies and console script in pyproject.toml. Timestamps are
fixed, so the same sources always give the same bytes. The build refuses to run when the version
in pyproject.toml and snapstream_mcp/__init__.py differ. secrets.yaml, config files, audit logs
and caches are never included: only snapstream_mcp/*.py and the package-data patterns are.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import io
import re
import sys
import tomllib
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging"
FIXED_TIME = (2026, 1, 1, 0, 0, 0)
DIST_NAME = "snapstream_mcp"

# (path inside the package folder, source, line ending: "lf", "crlf" or None for as is)
PACKAGE_FILES: List[Tuple[str, Path, Optional[str]]] = [
    ("install.ps1", PACKAGING / "install.ps1", "crlf"),
    ("install.sh", PACKAGING / "install.sh", "lf"),
    ("INSTALL.md", ROOT / "docs" / "INSTALL.md", None),
    ("PASTE-THIS-PROMPT.txt", PACKAGING / "PASTE-THIS-PROMPT.txt", None),
]
EXECUTABLE = {"install.sh"}


class BuildError(Exception):
    pass


def read_project(root: Path = ROOT) -> Dict:
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    init = (root / "snapstream_mcp" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', init)
    if not m:
        raise BuildError("snapstream_mcp/__init__.py has no __version__.")
    if m.group(1) != project["version"]:
        raise BuildError(f"Version mismatch: pyproject.toml has {project['version']}, __init__.py has {m.group(1)}.")
    tool = data.get("tool", {}).get("setuptools", {})
    return {
        "name": project["name"],
        "version": project["version"],
        "summary": project.get("description", ""),
        "requires_python": project.get("requires-python", ""),
        "dependencies": list(project.get("dependencies", [])),
        "extras": dict(project.get("optional-dependencies", {})),
        "scripts": dict(project.get("scripts", {})),
        "packages": list(tool.get("packages", [DIST_NAME])),
        "package_data": dict(tool.get("package-data", {})),
    }


def package_sources(root: Path, meta: Dict) -> List[Tuple[str, Path]]:
    """(archive path, source file) for every module and package-data file, sorted."""
    out: List[Tuple[str, Path]] = []
    for pkg in meta["packages"]:
        pdir = root / pkg.replace(".", "/")
        for f in sorted(pdir.glob("*.py")):
            out.append((f"{pkg.replace('.', '/')}/{f.name}", f))
        for pattern in meta["package_data"].get(pkg, []):
            for f in sorted(pdir.glob(pattern)):
                if f.is_file() and "__pycache__" not in f.parts:
                    out.append((f"{pkg.replace('.', '/')}/{f.relative_to(pdir).as_posix()}", f))
    seen, uniq = set(), []
    for arc, f in out:
        if arc not in seen:
            seen.add(arc)
            uniq.append((arc, f))
    for arc, _ in uniq:
        base = arc.rsplit("/", 1)[-1]
        if fnmatch.fnmatch(base, "secrets*.yaml") or base.endswith((".jsonl", ".pyc")):
            raise BuildError(f"Refusing to package {arc}.")
    return uniq


def _record_hash(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")


def _zinfo(name: str, executable: bool = False) -> zipfile.ZipInfo:
    zi = zipfile.ZipInfo(name, date_time=FIXED_TIME)
    zi.compress_type = zipfile.ZIP_DEFLATED
    zi.external_attr = ((0o755 if executable else 0o644) | 0o100000) << 16
    return zi


def metadata_text(meta: Dict) -> str:
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {meta['name']}",
        f"Version: {meta['version']}",
        f"Summary: {meta['summary']}",
    ]
    if meta["requires_python"]:
        lines.append(f"Requires-Python: {meta['requires_python']}")
    for dep in meta["dependencies"]:
        lines.append(f"Requires-Dist: {dep}")
    for extra, deps in sorted(meta["extras"].items()):
        lines.append(f"Provides-Extra: {extra}")
        for dep in deps:
            req, _, marker = dep.partition(";")
            cond = f'({marker.strip()}) and extra == "{extra}"' if marker.strip() else f'extra == "{extra}"'
            lines.append(f"Requires-Dist: {req.strip()}; {cond}")
    return "\n".join(lines) + "\n"


def build_wheel(out_dir: Path, root: Path = ROOT) -> Path:
    meta = read_project(root)
    files: List[Tuple[str, bytes]] = [(arc, src.read_bytes()) for arc, src in package_sources(root, meta)]
    dist_info = f"{DIST_NAME}-{meta['version']}.dist-info"
    files.append((f"{dist_info}/METADATA", metadata_text(meta).encode("utf-8")))
    files.append((f"{dist_info}/WHEEL", (
        "Wheel-Version: 1.0\nGenerator: snapstream-mcp build_package\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    ).encode("utf-8")))
    if meta["scripts"]:
        eps = "[console_scripts]\n" + "".join(f"{k} = {v}\n" for k, v in sorted(meta["scripts"].items()))
        files.append((f"{dist_info}/entry_points.txt", eps.encode("utf-8")))
    files.append((f"{dist_info}/top_level.txt", ("\n".join(meta["packages"]) + "\n").encode("utf-8")))
    record_lines = [f"{arc},{_record_hash(data)},{len(data)}" for arc, data in files]
    record_lines.append(f"{dist_info}/RECORD,,")
    files.append((f"{dist_info}/RECORD", ("\n".join(record_lines) + "\n").encode("utf-8")))

    out_dir.mkdir(parents=True, exist_ok=True)
    wheel = out_dir / f"{DIST_NAME}-{meta['version']}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as zf:
        for arc, data in files:
            zf.writestr(_zinfo(arc), data)
    return wheel


VERSION_TOKEN = b"@VERSION@"


def _normalize(data: bytes, eol: Optional[str], version: str = "") -> bytes:
    if version:
        data = data.replace(VERSION_TOKEN, version.encode("ascii"))
    if eol is None:
        return data
    text = data.replace(b"\r\n", b"\n")
    return text.replace(b"\n", b"\r\n") if eol == "crlf" else text


def build_package(out_dir: Path, root: Path = ROOT) -> Path:
    meta = read_project(root)
    wheel = build_wheel(out_dir, root)
    folder = f"snapstream-mcp-{meta['version']}"
    target = out_dir / f"{folder}.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(_zinfo(f"{folder}/{wheel.name}"), wheel.read_bytes())
        for name, src, eol in PACKAGE_FILES:
            if not src.is_file():
                raise BuildError(f"Missing package file {src.relative_to(root)}.")
            zf.writestr(_zinfo(f"{folder}/{name}", executable=name in EXECUTABLE), _normalize(src.read_bytes(), eol, meta["version"]))
    target.write_bytes(buf.getvalue())
    return target


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Build dist/snapstream-mcp-<version>.zip")
    ap.add_argument("--out-dir", default=str(ROOT / "dist"), help="output folder (default: dist)")
    args = ap.parse_args(argv)
    try:
        target = build_package(Path(args.out_dir))
    except BuildError as exc:
        print(f"build failed: {exc}", file=sys.stderr)
        return 1
    with zipfile.ZipFile(target) as zf:
        names = zf.namelist()
    print(f"built {target} ({target.stat().st_size} bytes)")
    for n in names:
        print(f"  {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
