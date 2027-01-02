#!/usr/bin/env python3
"""Print an explicit OpenTofu artifact manifest; never upload or modify inputs."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import re
import shutil


def safe_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", name):
        raise ValueError(f"Not a safe artifact basename: {name!r}")
    if any(word in name.lower() for word in ("lan-test", "-test", "localhost")):
        raise ValueError(f"Refusing test artifact: {name}")
    return name


def file_sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_sha256_file(checksum_path, target_path, expected_name):
    lines = [line.strip() for line in checksum_path.read_text().splitlines() if line.strip()]
    if len(lines) != 1:
        raise ValueError(f"Checksum file must have exactly one entry: {checksum_path}")
    fields = lines[0].split()
    if not fields or not re.fullmatch(r"[0-9a-fA-F]{64}", fields[0]) or len(fields) > 2:
        raise ValueError(f"Invalid SHA-256 entry in {checksum_path}")
    if len(fields) == 2 and fields[1].lstrip("*") != expected_name:
        raise ValueError(f"Checksum file {checksum_path} names {fields[1]!r}, expected {expected_name!r}")
    actual = file_sha256(target_path)
    if fields[0].lower() != actual:
        raise ValueError(f"SHA-256 mismatch for {target_path}: {checksum_path} has {fields[0]}, actual is {actual}")


def verify_gzip_file(path):
    total = 0
    with gzip.open(path, "rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
    if total == 0:
        raise ValueError(f"Compressed stage1 artifact is empty: {path}")


def compress_stage1(source_path, out_dir, gz_name):
    out_dir.mkdir(parents=True, exist_ok=True)
    gz_path = out_dir / gz_name
    sha_path = out_dir / f"{gz_name}.sha256"
    with source_path.open("rb") as src, gz_path.open("wb") as raw_dst:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_dst, mtime=0, compresslevel=9) as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
    digest = file_sha256(gz_path)
    sha_path.write_text(f"{digest}  {gz_name}\n")
    return gz_path, sha_path


def generate(serve, bootstrap, previous=None, stage1_out=None):
    serve = serve.resolve()
    bootstrap = bootstrap.resolve()
    stage1_dir = (stage1_out.resolve() if stage1_out is not None else (serve / ".stage1-compressed").resolve())
    script = bootstrap.read_text()
    for forbidden in ("IPSW_BASE", "localhost", "127.0.0.1", "lan-test", "installer-dev", "--insecure", "SSL_CERT_FILE"):
        if forbidden in script:
            raise ValueError(f"Bootstrap contains test/local override: {forbidden}")
    for value in ("https://cdn.gravitylinux.org/installer/latest" if "$INSTALLER_BASE/latest" not in script else "$INSTALLER_BASE/latest",
                  "https://cdn.gravitylinux.org/installer/installer_data.json",
                  "https://cdn.gravitylinux.org/installer"):
        if value not in script:
            raise ValueError(f"Missing production bootstrap URL: {value}")
    version = safe_name((serve / "installer/latest").read_text().strip())
    data = json.loads((serve / "installer/installer_data.json").read_text())
    entries = data["os_list"]
    if not entries:
        raise ValueError("Installer OS list is empty")
    paths = {
        "index.sh": bootstrap,
        "installer/latest": serve / "installer/latest",
        "installer/installer_data.json": serve / "installer/installer_data.json",
        f"installer/installer-{version}.tar.gz": serve / f"installer/installer-{version}.tar.gz",
    }
    boot_objects = set()
    for entry in entries:
        name = safe_name(entry["package"])
        if not name.endswith(".zip"):
            raise ValueError("OS packages must be ZIP files")
        if "hardware test" in entry.get("name", "").lower():
            raise ValueError("Installer data still describes a hardware-test image")
        paths[f"os/{name}"] = serve / "os" / name
        boot_object = entry.get("boot_object")
        if boot_object:
            boot_objects.add(safe_name(boot_object))

    swift = (serve / "installer/latest.json").is_file()
    if swift:
        paths["installer/latest.json"] = serve / "installer/latest.json"
        paths[f"installer/installer-{version}.tar.gz.sha256"] = serve / f"installer/installer-{version}.tar.gz.sha256"
        if not boot_objects:
            boot_objects.add("graviton.macho")
        raw_stage1 = serve / "boot/graviton.bin"
        if raw_stage1.is_file():
            boot_objects.add("graviton.bin")
        for boot_object in sorted(boot_objects):
            gz_name = boot_object if boot_object.endswith(".gz") else f"{boot_object}.gz"
            gz_path = serve / "boot" / gz_name
            gz_sha_path = serve / "boot" / f"{gz_name}.sha256"
            if gz_path.is_file() and gz_sha_path.is_file():
                verify_gzip_file(gz_path)
                verify_sha256_file(gz_sha_path, gz_path, gz_name)
                paths[f"boot/{gz_name}"] = gz_path
                paths[f"boot/{gz_name}.sha256"] = gz_sha_path
            else:
                raw_path = serve / "boot" / boot_object
                if boot_object.endswith(".gz") or not raw_path.is_file() or raw_path.stat().st_size == 0:
                    raise ValueError(f"Missing/empty stage1 artifact: {gz_path}")
                out_gz, out_sha = compress_stage1(raw_path, stage1_dir, gz_name)
                paths[f"boot/{gz_name}"] = out_gz
                paths[f"boot/{gz_name}.sha256"] = out_sha
            if boot_object == "graviton.bin":
                raw_path = serve / "boot/graviton.bin"
                raw_sha_path = serve / "boot/graviton.bin.sha256"
                if not raw_path.is_file() or raw_path.stat().st_size == 0:
                    raise ValueError(f"Missing/empty raw stage1 artifact: {raw_path}")
                if not raw_sha_path.is_file():
                    raise ValueError(f"Missing raw stage1 checksum: {raw_sha_path}")
                verify_sha256_file(raw_sha_path, raw_path, "graviton.bin")
                paths["boot/graviton.bin"] = raw_path
                paths["boot/graviton.bin.sha256"] = raw_sha_path

        # Optional standalone Stage 2 (boot.bin) and recovery kernel/initramfs
        # assets used by the installer's Full and Recovery repair flows.
        stage2_raw = serve / "boot/boot.bin"
        stage2_gz = serve / "boot/boot.bin.gz"
        stage2_gz_sha = serve / "boot/boot.bin.gz.sha256"
        if stage2_gz.is_file() and stage2_gz_sha.is_file():
            verify_gzip_file(stage2_gz)
            verify_sha256_file(stage2_gz_sha, stage2_gz, "boot.bin.gz")
            paths["boot/boot.bin.gz"] = stage2_gz
            paths["boot/boot.bin.gz.sha256"] = stage2_gz_sha
        elif stage2_raw.is_file():
            if stage2_raw.stat().st_size == 0:
                raise ValueError(f"Empty stage2 artifact: {stage2_raw}")
            out_gz, out_sha = compress_stage1(stage2_raw, stage1_dir, "boot.bin.gz")
            paths["boot/boot.bin.gz"] = out_gz
            paths["boot/boot.bin.gz.sha256"] = out_sha
        if stage2_raw.is_file():
            stage2_sha = serve / "boot/boot.bin.sha256"
            if stage2_sha.is_file():
                verify_sha256_file(stage2_sha, stage2_raw, "boot.bin")
                paths["boot/boot.bin"] = stage2_raw
                paths["boot/boot.bin.sha256"] = stage2_sha

        for recovery_name in ("recovery-vmlinuz", "recovery-initramfs.img"):
            rec_path = serve / "boot" / recovery_name
            rec_sha = serve / "boot" / f"{recovery_name}.sha256"
            rec_gz = serve / "boot" / f"{recovery_name}.gz"
            rec_gz_sha = serve / "boot" / f"{recovery_name}.gz.sha256"
            if rec_gz.is_file() or rec_gz_sha.is_file():
                if not rec_gz.is_file() or rec_gz.stat().st_size == 0:
                    raise ValueError(f"Missing/empty recovery artifact: {rec_gz}")
                if not rec_gz_sha.is_file():
                    raise ValueError(f"Missing recovery checksum: {rec_gz_sha}")
                verify_gzip_file(rec_gz)
                verify_sha256_file(rec_gz_sha, rec_gz, f"{recovery_name}.gz")
                paths[f"boot/{recovery_name}.gz"] = rec_gz
                paths[f"boot/{recovery_name}.gz.sha256"] = rec_gz_sha
            elif rec_path.is_file() or rec_sha.is_file():
                if not rec_path.is_file() or rec_path.stat().st_size == 0:
                    raise ValueError(f"Missing/empty recovery artifact: {rec_path}")
                if not rec_sha.is_file():
                    raise ValueError(f"Missing recovery checksum: {rec_sha}")
                verify_sha256_file(rec_sha, rec_path, recovery_name)
                paths[f"boot/{recovery_name}"] = rec_path
                paths[f"boot/{recovery_name}.sha256"] = rec_sha
    else:
        paths["os/boot.bin"] = serve / "os/boot.bin"

    result = dict(previous or {})
    for key, path in paths.items():
        resolved = path.resolve()
        allowed = (
            key == "index.sh"
            or resolved.is_relative_to(serve)
            or (key.startswith("boot/") and resolved.is_relative_to(stage1_dir))
        )
        if not allowed:
            raise ValueError(f"Artifact escapes serve directory: {path}")
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"Missing/empty artifact: {path}")
        digest = file_sha256(path)
        mutable = (
            key in ("index.sh", "installer/latest", "installer/latest.json",
                    "installer/installer_data.json", "os/boot.bin")
            or key.startswith("boot/")
        )
        if not mutable and key in result and result[key]["sha256"] != digest:
            raise ValueError(f"Immutable artifact changed: {key}; use a new filename")
        content_type = "application/octet-stream"
        if key.endswith(".zip"):
            content_type = "application/zip"
        elif key.endswith(".gz"):
            content_type = "application/gzip"
        elif key.endswith(".json"):
            content_type = "application/json"
        elif key.endswith(".sha256") or key in ("index.sh", "installer/latest"):
            content_type = "text/plain; charset=utf-8"
        result[key] = {"source": str(resolved), "sha256": digest, "content_type": content_type}
    # Historical payloads stay in the manifest; historical control pointers don't.
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", type=Path, required=True)
    parser.add_argument("--bootstrap", type=Path, required=True,
                        help="Use installer/scripts/bootstrap-prod.sh, NOT the LAN index.sh")
    parser.add_argument("--previous", type=Path,
                        help="Previous manifest, to retain immutable releases")
    parser.add_argument("--stage1-out", type=Path,
                        help="Output directory for deterministically gzip-compressed stage1 files")
    args = parser.parse_args()
    previous = json.loads(args.previous.read_text()) if args.previous else None
    try:
        result = generate(args.serve, args.bootstrap, previous, stage1_out=args.stage1_out)
    except (ValueError, KeyError, OSError) as error:
        parser.exit(1, f"Artifact validation failed: {error}\n")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
