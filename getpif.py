#!/usr/bin/env python3
"""getpif - build a PIF-style pif.prop from a full Android OTA zip.

The tool downloads (or opens) an OTA package, extracts payload.bin, unpacks
system/vendor/product/images with payload-dumper-go, reads build.prop from
those images (ext4 or EROFS), and writes a pif.prop in the format used by
Play Integrity Fix.

Examples:
    python3 getpif.py --ota https://example.com/full-ota.zip
    python3 getpif.py --file /path/to/ota.zip --out pif.prop

Only the Python standard library is required. External helpers:
    payload-dumper-go   (auto-downloaded if not on PATH)
    debugfs             (e2fsprogs, for ext4 images)
    dump.erofs / fsck.erofs (erofs-utils, for EROFS images)
"""

import argparse
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

LOG = "[getpif]"
DUMPER_VERSION = "2.1.0"
DUMPER_SHA256 = "bbbb53a71955c69272afdef7bc7e83a1bb1770f453d0c21dcaf61a3ba0463c11"
DEFAULT_OTA = (
    "https://android.googleapis.com/packages/ota-api/package/"
    "757474ae29e5566b1dbf8970c03011f4687712fc.zip"
)

FIELDS = [
    "MANUFACTURER", "MODEL", "FINGERPRINT", "BRAND", "PRODUCT", "DEVICE",
    "RELEASE", "ID", "INCREMENTAL", "TYPE", "TAGS", "SECURITY_PATCH",
    "DEVICE_INITIAL_SDK_INT",
]

# First key that has a value wins. Order matters: generic -> partition-specific.
KEYS = {
    "MANUFACTURER": ["ro.product.manufacturer", "ro.product.manufacturer_for_attestation",
                     "ro.product.vendor.manufacturer", "ro.product.product.manufacturer",
                     "ro.product.odm.manufacturer", "ro.product.system_ext.manufacturer"],
    "MODEL": ["ro.product.model", "ro.product.model_for_attestation",
              "ro.product.vendor.model", "ro.product.product.model",
              "ro.product.odm.model", "ro.product.system_ext.model"],
    "FINGERPRINT": ["ro.build.fingerprint", "ro.vendor.build.fingerprint",
                    "ro.product.build.fingerprint", "ro.system_ext.build.fingerprint",
                    "ro.odm.build.fingerprint", "ro.system.build.fingerprint"],
    "BRAND": ["ro.product.brand", "ro.product.brand_for_attestation",
              "ro.product.vendor.brand", "ro.product.product.brand",
              "ro.product.odm.brand", "ro.product.system_ext.brand"],
    "PRODUCT": ["ro.product.name", "ro.product.name_for_attestation",
                "ro.product.vendor.name", "ro.product.product.name",
                "ro.product.odm.name", "ro.product.system_ext.name"],
    "DEVICE": ["ro.product.device", "ro.product.device_for_attestation",
               "ro.product.vendor.device", "ro.product.product.device",
               "ro.product.odm.device", "ro.product.system_ext.device"],
    "RELEASE": ["ro.build.version.release", "ro.vendor.build.version.release",
                "ro.product.build.version.release", "ro.system.build.version.release"],
    "ID": ["ro.build.id", "ro.vendor.build.id", "ro.product.build.id",
           "ro.system.build.id"],
    "INCREMENTAL": ["ro.build.version.incremental", "ro.vendor.build.version.incremental",
                    "ro.product.build.version.incremental"],
    "TYPE": ["ro.build.type", "ro.vendor.build.type", "ro.product.build.type"],
    "TAGS": ["ro.build.tags", "ro.vendor.build.tags", "ro.product.build.tags"],
    "SECURITY_PATCH": ["ro.build.version.security_patch", "ro.vendor.build.security_patch"],
    "DEVICE_INITIAL_SDK_INT": ["ro.board.first_api_level", "ro.product.first_api_level",
                               "ro.vendor.first_api_level"],
}

ADVANCED = [
    ("spoofBuild", "1"), ("spoofProps", "1"), ("spoofProvider", "0"),
    ("spoofSignature", "0"), ("spoofVendingFinger", "1"),
    ("spoofVendingSdk", "0"), ("verboseLogs", "0"),
]

FINGERPRINT_RE = re.compile(
    r"^(?P<brand>[^/]+)/(?P<product>[^/]+)/(?P<device>[^:]+):"
    r"(?P<release>[^/]+)/(?P<id>[^/]+)/(?P<incremental>[^:]+):"
    r"(?P<type>[^/]+)/(?P<tags>.*)$"
)

PROP_PATHS = [
    "/build.prop", "/system/build.prop", "/product/build.prop",
    "/vendor/build.prop", "/system_ext/build.prop", "/odm/build.prop",
    "/product/etc/build.prop", "/vendor/etc/build.prop",
]


def log(msg):
    print("%s %s" % (LOG, msg), flush=True)


def die(msg):
    print("%s ERROR: %s" % (LOG, msg), file=sys.stderr, flush=True)
    sys.exit(1)


def try_run(cmd, cwd=None):
    try:
        return subprocess.run(
            [str(c) for c in cmd], cwd=cwd,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace",
        )
    except OSError:
        return None


def download(url, dest):
    log("downloading %s" % url)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (getpif)"})
    with urllib.request.urlopen(req, timeout=180) as response, open(dest, "wb") as out:
        length = response.headers.get("Content-Length")
        total = int(length) if length and length.isdigit() else 0
        done = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if total:
                pct = done * 100 // total
                print("\r%s downloaded %d%% (%.1f/%.1f MiB)" % (
                    LOG, pct, done / 1048576.0, total / 1048576.0
                ), end="", flush=True)
        if total:
            print(flush=True)


def parse_props(text):
    result = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip()
    return result


def inspect_zip(path, workdir):
    """Return (payload.bin path, metadata dict, list of build.prop texts)."""
    payload = None
    metadata = {}
    props = []
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            base = name.rsplit("/", 1)[-1]
            if base == "payload.bin" and payload is None:
                target = workdir / "payload.bin"
                with archive.open(name) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                payload = target
                log("found payload.bin (%.1f MiB)" % (target.stat().st_size / 1048576.0))
            elif base in ("metadata", "metadata.txt") and "META-INF" in name and not metadata:
                try:
                    metadata = parse_props(archive.read(name).decode("utf-8", "replace"))
                except Exception:
                    pass
            elif base == "build.prop":
                props.append(archive.read(name).decode("utf-8", "replace"))
    return payload, metadata, props


def ensure_dumper(explicit):
    if explicit:
        candidate = Path(explicit).expanduser()
        if not candidate.is_file():
            die("payload-dumper-go not found: %s" % candidate)
        return str(candidate)

    found = shutil.which("payload-dumper-go")
    if found:
        return found

    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64",
            "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine)
    system = platform.system().lower()
    asset = "payload-dumper-go_%s_%s_%s.tar.gz" % (DUMPER_VERSION, system, arch)
    url = "https://github.com/ssut/payload-dumper-go/releases/download/%s/%s" % (
        DUMPER_VERSION, asset)
    archive = Path(tempfile.gettempdir()) / asset
    if not archive.is_file():
        log("payload-dumper-go missing; downloading %s" % asset)
        download(url, archive)

    folder = Path(tempfile.mkdtemp(prefix="pdg-"))
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(folder)
    binaries = [p for p in folder.rglob("payload-dumper-go") if p.is_file()]
    if not binaries:
        die("could not find the payload-dumper-go binary in %s" % asset)
    binary = binaries[0]
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(binary)


def dump_images(source, dumper, workdir, base_dir=None):
    # payload-dumper-go reads the OTA zip in place, so we avoid writing a
    # second multi-GB payload.bin copy and save disk on CI runners.
    outdir = workdir / "images"
    outdir.mkdir(parents=True, exist_ok=True)
    partitions = "system,vendor,product,system_ext,odm"
    prefix = [dumper]
    if base_dir:
        prefix += ["-old", str(base_dir)]
    commands = [
        prefix + ["-o", str(outdir), "-p", partitions, str(source)],
        prefix + ["-o", str(outdir), str(source)],
    ]
    for cmd in commands:
        result = try_run(cmd)
        if result is None:
            die("cannot run payload-dumper-go")
        if result.returncode == 0:
            images = sorted(outdir.rglob("*.img")) + sorted(outdir.rglob("*.bin"))
            if images:
                log("unpacked %d partition images" % len(images))
                return images
        else:
            errors = result.stderr.strip().splitlines()
            log("dumper attempt failed: %s" % (errors[-1] if errors else "unknown error"))
    log("no partition images available (incremental OTA without base images); "
        "falling back to OTA metadata")
    return []


def image_fs(image):
    with open(image, "rb") as handle:
        head = handle.read(4096)
    if head[0x438:0x43A] == b"\x53\xef":
        return "ext4"
    # EROFS superblock magic 0xE0F5E1E2 at fixed offset 1024.
    if head[1024:1028] == b"\xe2\xe1\xf5\xe0":
        return "erofs"
    if b"\xe2\xe1\xf5\xe0" in head:
        return "erofs"
    return "unknown"


def erofs_cat_supported():
    result = try_run(["dump.erofs", "--help"])
    return bool(result and "--cat" in (result.stdout + result.stderr))


def read_props_from_image(image, workdir, use_cat):
    """Collect build.prop texts from one partition image."""
    texts = []
    fs = image_fs(image)
    log("reading %s (%s)" % (image.name, fs))

    if fs in ("ext4", "unknown") and shutil.which("debugfs"):
        for path in PROP_PATHS:
            result = try_run(["debugfs", "-R", "cat %s" % path, str(image)])
            if result and result.returncode == 0:
                clean = "\n".join(
                    line for line in result.stdout.splitlines()
                    if "=" in line and not line.startswith("debugfs")
                )
                if clean:
                    texts.append(clean)

    if fs in ("erofs", "unknown"):
        if use_cat and shutil.which("dump.erofs"):
            for path in PROP_PATHS:
                result = try_run(["dump.erofs", "--cat", "--path=%s" % path, str(image)])
                if result and result.returncode == 0 and result.stdout.strip():
                    texts.append(result.stdout)
        elif shutil.which("fsck.erofs"):
            folder = workdir / ("erofs-" + image.stem)
            folder.mkdir(parents=True, exist_ok=True)
            for cmd in (
                ["fsck.erofs", "--extract=%s" % folder, str(image)],
                ["fsck.erofs", "--extract", str(image)],
            ):
                result = try_run(cmd, cwd=folder)
                if result and result.returncode == 0:
                    for path in PROP_PATHS:
                        prop_file = folder / path.lstrip("/")
                        if prop_file.is_file():
                            texts.append(prop_file.read_text("utf-8", "replace"))
                    break
    return texts


def value_for(props, keys, fallback=""):
    for key in keys:
        value = props.get(key)
        if value:
            return value.strip()
    return fallback


def build_pif(props, metadata, direct_props, model_override=""):
    for text in direct_props:
        for key, value in parse_props(text).items():
            props.setdefault(key, value)

    fingerprint = value_for(props, KEYS["FINGERPRINT"],
                            metadata.get("post-build", ""))
    match = FINGERPRINT_RE.match(fingerprint)
    fp = match.groupdict() if match else {}

    fields = {}
    for name in FIELDS:
        extra = ""
        if name == "FINGERPRINT":
            extra = metadata.get("post-build", "")
        elif name == "SECURITY_PATCH":
            extra = metadata.get("post-security-patch-level", "")
        elif name == "DEVICE_INITIAL_SDK_INT":
            extra = metadata.get("post-sdk-level") or metadata.get("sdk-level", "")
        fallback = extra or fp.get(name.lower(), "")
        if name == "MANUFACTURER" and not fallback:
            fallback = fp.get("brand", "").capitalize()
        fields[name] = value_for(props, KEYS[name], fallback)

    if model_override:
        fields["MODEL"] = model_override.strip()

    # The fingerprint's product segment is the value PIF expects, even on
    # builds where ro.product.name_for_attestation drops the "_beta" suffix.
    if fp.get("product"):
        fields["PRODUCT"] = fp["product"]

    missing = [name for name in ("MANUFACTURER", "MODEL", "FINGERPRINT", "BRAND",
                                 "PRODUCT", "DEVICE", "ID", "INCREMENTAL",
                                 "SECURITY_PATCH") if not fields[name]]
    if missing:
        die("could not determine: %s" % ", ".join(missing))

    # PIF expects these to mirror the build fields exactly, so synthesize
    # them instead of copying generic values from system/build.prop.
    raw = {
        "ro.build.fingerprint": fields["FINGERPRINT"],
        "ro.build.id": fields["ID"],
        "ro.product.device": fields["DEVICE"],
        "ro.product.name": fields["PRODUCT"],
        "ro.build.version.security_patch": fields["SECURITY_PATCH"],
        "ro.board.first_api_level": fields["DEVICE_INITIAL_SDK_INT"],
        "ro.product.first_api_level": fields["DEVICE_INITIAL_SDK_INT"],
    }

    lines = ["%s=%s" % (name, fields[name]) for name in FIELDS]
    lines.append("")
    lines += ["%s=%s" % (key, value) for key, value in raw.items()]
    lines.append("")
    lines += ["%s=%s" % (key, value) for key, value in ADVANCED]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(
        description="Generate a PIF pif.prop from a full Android OTA zip.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--ota", help="URL of a full OTA zip")
    source.add_argument("--file", help="path to a local OTA zip")
    parser.add_argument("--out", default="pif.prop", help="output file (default: pif.prop)")
    parser.add_argument("--dumper", help="path to payload-dumper-go")
    parser.add_argument("--base-images", help="directory with base images for an incremental OTA")
    parser.add_argument("--model", default="", help="override MODEL when build.prop is unavailable")
    parser.add_argument("--workdir", help="keep intermediate files here")
    parser.add_argument("--keep", action="store_true", help="do not delete the workdir")
    args = parser.parse_args()

    own_temp = not args.workdir
    if args.workdir:
        workdir = Path(args.workdir).expanduser().resolve()
        workdir.mkdir(parents=True, exist_ok=True)
    else:
        workdir = Path(tempfile.mkdtemp(prefix="getpif-"))

    try:
        if args.ota:
            zip_path = workdir / "ota.zip"
            download(args.ota, zip_path)
        else:
            zip_path = Path(args.file).expanduser().resolve()
            if not zip_path.is_file():
                die("not a file: %s" % zip_path)

        payload, metadata, direct_props = inspect_zip(zip_path, workdir)
        props = {}
        if payload:
            dumper = ensure_dumper(args.dumper)
            use_cat = erofs_cat_supported()
            base_dir = Path(args.base_images).expanduser().resolve() if args.base_images else None
            if base_dir and not base_dir.is_dir():
                die("base images directory not found: %s" % base_dir)
            for image in dump_images(zip_path, dumper, workdir, base_dir):
                for text in read_props_from_image(image, workdir, use_cat):
                    props.update(parse_props(text))
                image.unlink(missing_ok=True)
            payload.unlink(missing_ok=True)
        elif direct_props:
            log("no payload.bin found; using build.prop files inside the zip")
        else:
            die("OTA contains neither payload.bin nor build.prop")

        content = build_pif(props, metadata, direct_props, args.model)
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content, encoding="utf-8")
        log("wrote %s" % out.resolve())
        print(content, end="")
    finally:
        if own_temp and not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    main()
