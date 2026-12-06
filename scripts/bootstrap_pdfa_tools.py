#!/usr/bin/env python3
"""Download/install local PDF/A toolchain assets for the unified PVT backend.

Installs into <repo>/tools/pdfa/:
  fonts/   Noto + DejaVu (checksum-pinned versions from vtt test_lab manifest)
  icc/     sRGB profile (from Ghostscript share when available, else downloaded)
  verapdf/ CLI installer under tools/pdfa/verapdf

Then prints env vars to set (also writes tools/pdfa/env.sh).
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools" / "pdfa"
FONTS = TOOLS / "fonts"
ICC = TOOLS / "icc"
VERAPDF_HOME = TOOLS / "verapdf"

ARTIFACTS = [
    {
        "id": "noto_naskh",
        "url": "https://github.com/notofonts/arabic/releases/download/NotoNaskhArabic-v2.021/NotoNaskhArabic-v2.021.zip",
        "archive_sha256": "6c050ab9bd087d69b733c505a7576e60c528c2f33cd7b91005a5bd7da4514032",
        "member": "NotoNaskhArabic/full/ttf/NotoNaskhArabic-Regular.ttf",
        "dest": FONTS / "NotoNaskhArabic-Regular.ttf",
        "file_sha256": "c9a039ce48a477243c1eb7d561b13de115cfd651d8a83fa42e2f4d63c2e11b00",
    },
    {
        "id": "noto_sans",
        "url": "https://github.com/notofonts/arabic/releases/download/NotoSansArabic-v2.013/NotoSansArabic-v2.013.zip",
        "archive_sha256": "1301aceaea84c501cf2e6dcfb3182e2328c8eae5725817fcb239672bda7154f1",
        "member": "NotoSansArabic/full/ttf/NotoSansArabic-Regular.ttf",
        "dest": FONTS / "NotoSansArabic-Regular.ttf",
        "file_sha256": "7ed3fe069312aceac454f17cf613a30f95271d6ed7ce58005ed4d016bd3823d7",
    },
    {
        "id": "dejavu",
        "url": "https://github.com/dejavu-fonts/dejavu-fonts/releases/download/version_2_37/dejavu-fonts-ttf-2.37.zip",
        "archive_sha256": "7576310b219e04159d35ff61dd4a4ec4cdba4f35c00e002a136f00e96a908b0a",
        "member": "dejavu-fonts-ttf-2.37/ttf/DejaVuSans.ttf",
        "dest": FONTS / "DejaVuSans.ttf",
        "file_sha256": "7da195a74c55bef988d0d48f9508bd5d849425c1770dba5d7bfc6ce9ed848954",
    },
]

VERAPDF_VERSION = "1.30.2"
VERAPDF_URL = (
    f"https://software.verapdf.org/rel/1.30/verapdf-greenfield-{VERAPDF_VERSION}-installer.zip"
)
VERAPDF_ZIP_SHA256 = "6cc6341cb1af644044054b81f00a6590a7918abb18f762243de115258bcad838"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as response:
        return response.read()


def ensure_font(item: dict) -> None:
    dest: Path = item["dest"]
    if dest.is_file() and sha256_file(dest) == item["file_sha256"]:
        print(f"OK font {dest.name}")
        return
    print(f"FETCH {item['id']}…")
    blob = download(item["url"])
    digest = sha256_bytes(blob)
    if digest != item["archive_sha256"]:
        raise SystemExit(f"Archive checksum mismatch for {item['id']}: {digest}")
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        data = archive.read(item["member"])
    if sha256_bytes(data) != item["file_sha256"]:
        raise SystemExit(f"Font checksum mismatch for {item['id']}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    print(f"OK font {dest.name}")


def ensure_icc() -> Path:
    ICC.mkdir(parents=True, exist_ok=True)
    target = ICC / "srgb.icc"
    if target.is_file() and target.stat().st_size > 100:
        print(f"OK icc {target}")
        return target
    # Prefer Ghostscript's bundled profile after brew install.
    candidates = []
    gs = shutil.which("gs")
    if gs:
        prefix = Path(gs).resolve().parent.parent
        candidates.extend(prefix.glob("share/ghostscript/*/iccprofiles/srgb.icc"))
        candidates.extend(prefix.glob("share/ghostscript/*/Resource/Color/sRGB.icc"))
    candidates.extend(
        [
            Path("/opt/homebrew/share/ghostscript"),
            Path("/usr/local/share/ghostscript"),
            Path("/usr/share/color/icc/ghostscript/srgb.icc"),
            Path("/usr/share/color/icc/colord/sRGB.icc"),
        ]
    )
    found: Path | None = None
    for item in candidates:
        if item.is_file():
            found = item
            break
        if item.is_dir():
            for hit in item.rglob("srgb.icc"):
                found = hit
                break
            if found:
                break
            for hit in item.rglob("sRGB.icc"):
                found = hit
                break
            if found:
                break
    if found:
        shutil.copy2(found, target)
        print(f"OK icc copied from {found}")
        return target
    # Public sRGB IEC61966-2.1 profile (color.org mirror via github raw of color.org sample often blocked;
    # use Ghostscript source tree copy from debian icc-profiles-free equivalent).
    url = "https://raw.githubusercontent.com/ArtifexSoftware/ghostpdl/ghostpdl-10.03.1/iccprofiles/srgb.icc"
    print("FETCH srgb.icc…")
    data = download(url)
    if len(data) < 100:
        raise SystemExit("Failed to download sRGB ICC profile")
    target.write_bytes(data)
    print(f"OK icc {target}")
    return target


def find_java() -> str:
    """Prefer a real JDK over macOS /usr/bin/java stub."""
    candidates: list[str] = []
    which = shutil.which("java")
    if which:
        candidates.append(which)
    for path in (
        "/opt/homebrew/opt/openjdk@21/bin/java",
        "/opt/homebrew/opt/openjdk/bin/java",
        "/usr/local/opt/openjdk@21/bin/java",
        "/usr/local/opt/openjdk/bin/java",
    ):
        if path not in candidates:
            candidates.append(path)
    for java in candidates:
        if not Path(java).is_file():
            continue
        try:
            proc = subprocess.run(
                [java, "-version"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            continue
        combined = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0 and "Unable to locate a Java Runtime" not in combined:
            return java
    raise SystemExit(
        "A real JDK is required to install veraPDF. Install with: brew install openjdk@21"
    )


def ensure_verapdf() -> Path:
    cli = VERAPDF_HOME / "verapdf"
    if cli.is_file() and os.access(cli, os.X_OK):
        print(f"OK verapdf {cli}")
        return cli
    print("FETCH veraPDF installer…")
    blob = download(VERAPDF_URL)
    if sha256_bytes(blob) != VERAPDF_ZIP_SHA256:
        raise SystemExit(f"veraPDF zip checksum mismatch: {sha256_bytes(blob)}")
    java = find_java()
    with tempfile.TemporaryDirectory(prefix="verapdf-install-") as tmp:
        root = Path(tmp)
        zip_path = root / "verapdf.zip"
        zip_path.write_bytes(blob)
        subprocess.run(["unzip", "-q", str(zip_path), "-d", str(root / "unpack")], check=True)
        installer_dirs = list((root / "unpack").glob("verapdf-greenfield-*"))
        if not installer_dirs:
            raise SystemExit("veraPDF installer payload missing")
        jar = next(installer_dirs[0].glob("verapdf-izpack-installer-*.jar"))
        install_xml = root / "install.xml"
        install_xml.write_text(
            f"""<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<AutomatedInstallation langpack="eng">
  <com.izforge.izpack.panels.htmlhello.HTMLHelloPanel id="welcome"/>
  <com.izforge.izpack.panels.target.TargetPanel id="install_dir">
    <installpath>{VERAPDF_HOME}</installpath>
  </com.izforge.izpack.panels.target.TargetPanel>
  <com.izforge.izpack.panels.packs.PacksPanel id="sdk_pack_select">
    <pack index="0" name="veraPDF GUI" selected="false"/>
    <pack index="1" name="veraPDF CLI" selected="true"/>
    <pack index="2" name="veraPDF Documentation" selected="false"/>
    <pack index="3" name="veraPDF Sample Plugins" selected="false"/>
  </com.izforge.izpack.panels.packs.PacksPanel>
  <com.izforge.izpack.panels.install.InstallPanel id="install"/>
  <com.izforge.izpack.panels.finish.FinishPanel id="finish"/>
</AutomatedInstallation>
""",
            encoding="utf-8",
        )
        VERAPDF_HOME.parent.mkdir(parents=True, exist_ok=True)
        if VERAPDF_HOME.exists():
            shutil.rmtree(VERAPDF_HOME)
        subprocess.run([java, "-jar", str(jar), str(install_xml)], check=True)
    if not cli.is_file():
        # Some installers nest the script.
        matches = list(VERAPDF_HOME.rglob("verapdf"))
        matches = [p for p in matches if p.is_file() and os.access(p, os.X_OK)]
        if not matches:
            raise SystemExit("veraPDF CLI not found after install")
        cli = matches[0]
    print(f"OK verapdf {cli}")
    return cli


def find_ghostscript() -> str:
    for name in ("gs", "gswin64c"):
        path = shutil.which(name)
        if path:
            return path
    raise SystemExit(
        "Ghostscript (gs) not found. Install with: brew install ghostscript"
    )


def java_home_for(java_bin: str) -> str | None:
    path = Path(java_bin).resolve()
    # .../bin/java → home is parent of bin
    if path.parent.name == "bin":
        return str(path.parent.parent)
    return None


def write_env(gs: str, verapdf: Path, icc: Path, java_home: str | None = None) -> Path:
    env_path = TOOLS / "env.sh"
    java_home = java_home or java_home_for(find_java())
    java_export = f'\nexport JAVA_HOME="{java_home}"' if java_home else ""
    content = f"""# Generated by scripts/bootstrap_pdfa_tools.py
export VTT_APPROVED_FONT_DIR="{FONTS}"
export VTT_GHOSTSCRIPT="{gs}"
export VTT_VERAPDF="{verapdf}"
export VTT_PDFA_ICC_PROFILE="{icc}"{java_export}
"""
    env_path.write_text(content, encoding="utf-8")
    # Also merge into repo .env
    dotenv = ROOT / ".env"
    mapping = {
        "VTT_APPROVED_FONT_DIR": str(FONTS),
        "VTT_GHOSTSCRIPT": gs,
        "VTT_VERAPDF": str(verapdf),
        "VTT_PDFA_ICC_PROFILE": str(icc),
    }
    if java_home:
        mapping["JAVA_HOME"] = java_home
    lines = dotenv.read_text(encoding="utf-8").splitlines() if dotenv.exists() else []
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        written = False
        for key, value in mapping.items():
            if line.startswith(f"{key}="):
                out.append(f"{key}={value}")
                seen.add(key)
                written = True
                break
        if not written:
            out.append(line)
    for key, value in mapping.items():
        if key not in seen:
            out.append(f"{key}={value}")
    dotenv.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    print(f"OK wrote {env_path} and updated {dotenv}")
    return env_path


def main() -> int:
    FONTS.mkdir(parents=True, exist_ok=True)
    for item in ARTIFACTS:
        ensure_font(item)
    icc = ensure_icc()
    gs = find_ghostscript()
    java = find_java()
    verapdf = ensure_verapdf()
    write_env(gs, verapdf, icc, java_home=java_home_for(java))
    print("PDF/A toolchain ready.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
