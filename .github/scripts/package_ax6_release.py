#!/usr/bin/env python3
"""Collect Redmi AX6 firmware and per-plugin APK dependency sets from an OpenWrt build.

- Reads .PKGINFO from every built .apk to get pkgname / depends / provides / size.
- Excludes packages already installed in the firmware image (manifest + profiles.json).
- For each proxy plugin, computes the minimal transitive dependency closure and
  writes numbered .apk files (installation order) plus install.sh into its own folder.
"""

import argparse
import glob
import json
import os
import re
import shutil
import sys
import tarfile
from collections import defaultdict

PLUGINS = [
    ("01-ssr-plus", "luci-app-ssr-plus"),
    ("02-passwall", "luci-app-passwall"),
    ("03-passwall2", "luci-app-passwall2"),
]


def read_pkginfo(path):
    """Return dict of PKGINFO fields for an OpenWrt APK (gzip tar)."""
    info = {"depends": [], "provides": []}
    try:
        with tarfile.open(path, "r:gz") as tf:
            member = None
            for m in tf.getmembers():
                if os.path.basename(m.name) == ".PKGINFO":
                    member = m
                    break
            if member is None:
                return None
            f = tf.extractfile(member)
            if f is None:
                return None
            for raw in f.read().decode("utf-8", "replace").splitlines():
                if "=" not in raw:
                    continue
                key, value = raw.split("=", 1)
                key = key.strip()
                value = value.strip()
                if key in ("depends", "provides"):
                    info[key].append(value)
                else:
                    info[key] = value
    except (OSError, tarfile.TarError) as exc:
        print(f"WARN: cannot read {path}: {exc}", file=sys.stderr)
        return None
    return info if "pkgname" in info else None


def dep_name(token):
    """Strip version comparison and whitespace from an apk dependency token."""
    token = token.strip()
    token = re.split(r"[<>=~! ]", token, maxsplit=1)[0]
    return token.strip()


def build_index(bin_dir):
    index = {}
    provides = defaultdict(set)
    duplicates = []
    for path in sorted(glob.glob(os.path.join(bin_dir, "**", "*.apk"), recursive=True)):
        info = read_pkginfo(path)
        if not info:
            continue
        name = info["pkgname"]
        if name in index:
            duplicates.append((name, path))
            continue
        info["path"] = path
        info["size"] = int(info.get("size", "0") or 0)
        index[name] = info
        for prov in info["provides"]:
            pname = dep_name(prov.split("=", 1)[0])
            if pname:
                provides[pname].add(name)
    if duplicates:
        print(f"INFO: skipped {len(duplicates)} duplicate APK entries")
    return index, provides


def firmware_packages(bin_dir, device):
    pkgs = set()
    target_dir = os.path.join(bin_dir, "targets", "qualcommax", "ipq807x")
    root = os.path.abspath(os.path.join(bin_dir, ".."))
    manifest_globs = [
        os.path.join(target_dir, "*.manifest"),
        os.path.join(root, "build_dir", "target-*", "linux-qualcommax_ipq807x", "*.manifest"),
    ]
    for pattern in manifest_globs:
        for mf in glob.glob(pattern):
            with open(mf, encoding="utf-8", errors="replace") as f:
                for line in f:
                    tok = line.split()
                    if tok:
                        pkgs.add(tok[0])
    pj = os.path.join(target_dir, "profiles.json")
    if os.path.isfile(pj):
        try:
            data = json.load(open(pj, encoding="utf-8"))
            pkgs.update(data.get("default_packages", []))
            pkgs.update(data.get("arch_packages", []))
            for profile, pdata in data.get("profiles", {}).items():
                if device == profile or device.replace("-", "_") == profile.replace("-", "_"):
                    pkgs.update(pdata.get("packages", []))
        except (ValueError, OSError) as exc:
            print(f"WARN: cannot parse profiles.json: {exc}", file=sys.stderr)
    return pkgs


def resolve_dep(token, index, provides, firmware):
    """Return pkgname that satisfies one dependency token, or None."""
    for alt in token.split("|"):
        name = dep_name(alt)
        if not name:
            continue
        if name in firmware or name in index or name in provides:
            if name in provides and name not in index and name not in firmware:
                return sorted(provides[name])[0]
            return name
    return None


def closure(root, index, provides, firmware):
    """Return (ordered list of pkgname in install order, warnings)."""
    ordered = []
    visited = set()
    in_stack = set()
    warnings = []

    def visit(pkg):
        if pkg in visited:
            return
        if pkg in in_stack:
            return
        info = index.get(pkg)
        if info is None:
            return
        in_stack.add(pkg)
        for dep in info["depends"]:
            resolved = resolve_dep(dep, index, provides, firmware)
            if resolved is None:
                # Virtual so:/cmd:/pc: deps are normally satisfied by the firmware image
                if not dep_name(dep).startswith(("so:", "cmd:", "pc:")):
                    warnings.append(f"{pkg} depends on missing '{dep}'")
                continue
            if resolved in firmware:
                continue
            if resolved in index:
                visit(resolved)
        in_stack.discard(pkg)
        visited.add(pkg)
        ordered.append(pkg)

    if root not in index:
        return [], [f"plugin {root} not found in built packages"]
    visit(root)
    return ordered, warnings


def make_install_script(folder):
    script = os.path.join(folder, "install.sh")
    with open(script, "w", encoding="utf-8", newline="\n") as f:
        f.write("#!/bin/sh\n")
        f.write("# Install this plugin in the numbered order (dependencies first).\n")
        f.write("set -e\n")
        f.write('cd "$(dirname "$0")"\n')
        f.write('for f in [0-9][0-9]_*.apk; do\n')
        f.write('  echo ">>> apk add --no-cache --no-network $f"\n')
        f.write('  apk add --no-cache --no-network "$f"\n')
        f.write("done\n")
        f.write('echo "Done. Reboot or restart the plugin service if required."\n')
    os.chmod(script, 0o755)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin-dir", required=True)
    ap.add_argument("--release-dir", required=True)
    ap.add_argument("--device", default="redmi_ax6-stock")
    ap.add_argument("--upstream-sha", default="")
    ap.add_argument("--run-number", default="")
    args = ap.parse_args()

    bin_dir = args.bin_dir
    release_dir = args.release_dir
    os.makedirs(release_dir, exist_ok=True)
    target_dir = os.path.join(bin_dir, "targets", "qualcommax", "ipq807x")

    # 1. Firmware images (filename uses underscore or hyphen for the profile)
    firmware_files = sorted(
        set(
            glob.glob(os.path.join(target_dir, "*squashfs-sysupgrade.bin"))
            + glob.glob(os.path.join(target_dir, "*squashfs-factory.ubi"))
        )
    )
    # Only keep images relevant to the requested device (first sysupgrade + factory)
    if firmware_files:
        for f in firmware_files:
            shutil.copy2(f, release_dir)
    for extra in ("sha256sums", "profiles.json", "version.buildinfo"):
        p = os.path.join(target_dir, extra)
        if os.path.isfile(p):
            shutil.copy2(p, release_dir)
    print(f"Firmware files: {[os.path.basename(f) for f in firmware_files]}")

    # 2. Index all APKs and packages already inside the firmware
    index, provides = build_index(bin_dir)
    firmware = firmware_packages(bin_dir, args.device)
    print(f"Indexed {len(index)} APKs; {len(firmware)} packages already in firmware")

    # 3. Per-plugin dependency closure, numbered in topological order
    plugin_folders = os.path.join(release_dir, "plugins")
    os.makedirs(plugin_folders, exist_ok=True)
    readme_lines = [
        "Redmi AX6 (VIKINGYFY owrt / NSS-PPE) - Release contents",
        "",
        f"Device profile : {args.device}",
        f"Upstream commit: {args.upstream_sha}",
        f"Build run      : {args.run_number}",
        "",
        "Firmware (sysupgrade):",
    ]
    for f in firmware_files:
        readme_lines.append(f"  - {os.path.basename(f)}")

    readme_lines += [
        "",
        "Proxy plugins (APK, built against this exact firmware):",
        "  Each plugin is in its own numbered archive containing ONLY its own",
        "  required packages that are NOT already in the firmware, sorted in",
        "  dependency-first installation order (01_, 02_, ...).",
        "  Install only the ONE plugin you need to save flash space.",
        "",
        "  Offline install: unzip the chosen archive on the router, then run:",
        "    sh install.sh",
        "  Or: apk add --no-cache 01_*.apk 02_*.apk ...",
        "",
    ]

    for label, root in PLUGINS:
        ordered, warnings = closure(root, index, provides, firmware)
        folder = os.path.join(plugin_folders, label)
        if os.path.exists(folder):
            shutil.rmtree(folder)
        os.makedirs(folder)
        total_size = 0
        for i, pkg in enumerate(ordered, 1):
            info = index[pkg]
            dest = os.path.join(folder, f"{i:02d}_{os.path.basename(info['path'])}")
            shutil.copy2(info["path"], dest)
            total_size += info["size"]
        make_install_script(folder)

        note = os.path.join(folder, "README.txt")
        with open(note, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"Plugin: {root} ({label})\n")
            f.write(f"Packages to install: {len(ordered)}\n")
            f.write(f"Estimated installed size: {total_size / 1024 / 1024:.2f} MiB\n")
            f.write("Install order (dependencies first):\n")
            for i, pkg in enumerate(ordered, 1):
                f.write(f"  {i:02d}. {pkg} ({index[pkg]['size'] / 1024:.1f} KiB)\n")
            if warnings:
                f.write("\nWarnings:\n")
                for w in warnings:
                    f.write(f"  - {w}\n")
            f.write("\nRun: sh install.sh\n")
            f.write("Packages already present in the firmware are intentionally excluded.\n")

        # One zip per plugin, with files at archive root for easy offline install
        zip_path = os.path.join(release_dir, f"{label}-deps.zip")
        if os.path.exists(zip_path):
            os.remove(zip_path)
        import zipfile

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for name in sorted(os.listdir(folder)):
                zf.write(os.path.join(folder, name), arcname=name)
        readme_lines.append(
            f"  - {os.path.basename(zip_path)}: {root}, {len(ordered)} packages, "
            f"~{total_size / 1024 / 1024:.2f} MiB installed"
        )
        print(f"{root}: {len(ordered)} pkgs, ~{total_size / 1024 / 1024:.2f} MiB")
        for w in warnings:
            print(f"  WARN {w}")

    readme_lines += [
        "",
        "Note: Chinese language packs (luci-i18n-*-zh-cn) are not included to save",
        "flash space; install them separately from the repository if needed.",
        "",
    ]
    with open(os.path.join(release_dir, "README.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(readme_lines))

    # Safety check: firmware must exist
    if not firmware_files:
        print("ERROR: no sysupgrade firmware found!", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
