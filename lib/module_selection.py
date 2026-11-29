#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import stat
import subprocess
from typing import Iterable, List, Optional


LIVE_MINIOS_CANDIDATES = (
    "/run/initramfs/memory/data/minios",
    "/run/initramfs/memory/iso/minios",
    "/lib/live/mount/medium/minios",
    "/lib/live/mount/iso/minios",
)
INITRAMFS_ROOT = "/run/initramfs"
LIVE_DATA_HELPER = "/usr/bin/minios-data-path"
LIVE_DATA_SCOPES = ("data", "iso", "toram")
LEGACY_FROM_LOGS = ("var/log/from.log", "log/from.log")
DEFAULT_BUNDLES_DIR = "/run/initramfs/memory/bundles"
MIB = 1024 * 1024
INSTALL_SPACE_PERCENT = 125


def _single_path_line(data):
    if len(data) > 4096:
        return ""
    value = os.fsdecode(data)
    value = value[:-1] if value.endswith("\n") else value
    return value if value and not any(ord(char) < 32 or ord(char) == 127 for char in value) else ""


def _within(path, scope):
    return path == scope or path.startswith(scope + "/")


def _initramfs_path_record(path, runtime):
    """Return the single trusted line, or an empty string for a bad record."""
    parent, name = os.path.split(path)
    parent = os.path.realpath(parent)
    if not _within(parent, runtime):
        return ""
    try:
        fd = os.open(os.path.join(parent, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        return ""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            return ""
        return _single_path_line(os.read(fd, 4097))
    except OSError:
        return ""
    finally:
        os.close(fd)


def _canonical_tree(path, scope):
    canonical = os.path.realpath(path)
    if not _within(canonical, scope):
        raise ValueError("MiniOS source escapes its initramfs scope")
    if not _single_path_line(os.fsencode(canonical)):
        raise ValueError("Invalid MiniOS source path")
    try:
        mode = os.stat(canonical).st_mode
    except FileNotFoundError:
        return ()
    if not stat.S_ISDIR(mode):
        raise ValueError("MiniOS source is not a directory")
    return (canonical,)


def _recorded_source(value, memory):
    if not value.startswith("/") or ".." in value.split("/"):
        return ()
    path = os.path.normpath(value)
    for name in LIVE_DATA_SCOPES:
        scope = os.path.join(memory, name)
        if _within(path, scope):
            return _canonical_tree(path, scope)
    return ()


def _conventional_live_trees(runtime, memory):
    candidates = []
    for path in LIVE_MINIOS_CANDIDATES:
        if _within(path, INITRAMFS_ROOT):
            candidate = os.path.join(runtime, os.path.relpath(path, INITRAMFS_ROOT))
            candidates.extend(_recorded_source(candidate, memory))
        else:
            candidates.append(path)
    return tuple(candidates)


def _legacy_live_tree(runtime, memory):
    """Compatibility for same-host installer upgrades without minios-tools."""
    legacy_paths = set()
    for log in LEGACY_FROM_LOGS:
        legacy = _initramfs_path_record(os.path.join(runtime, log), runtime)
        if legacy is None:
            continue
        if legacy == "../iso/minios":
            scope = os.path.join(memory, "iso")
            path = os.path.join(scope, "minios")
        else:
            if not legacy or ".." in legacy.split("/"):
                return ()
            scope = os.path.join(memory, "data")
            path = os.path.normpath(os.path.join(scope, legacy.lstrip("/")))
        legacy_paths.add((path, scope))
    if len(legacy_paths) > 1:
        return ()
    legacy_tree = _canonical_tree(*next(iter(legacy_paths))) if legacy_paths else ()
    toram = os.path.join(memory, "toram")
    ram_tree = _canonical_tree(toram, toram)
    if ram_tree or legacy_paths:
        return ram_tree or legacy_tree
    return _conventional_live_trees(runtime, memory)


def live_minios_candidates():
    """Discover the tree selected at boot, without deriving it from cmdline."""
    runtime = os.path.realpath(INITRAMFS_ROOT)
    memory = os.path.join(runtime, "memory")
    recorded = _initramfs_path_record(os.path.join(runtime, "minios-data-path"), runtime)
    try:
        expected = _recorded_source(recorded, memory) if recorded is not None else ()
        if recorded is not None and not expected:
            return ()
        if not os.path.lexists(LIVE_DATA_HELPER):
            return expected if recorded is not None else _legacy_live_tree(runtime, memory)
        result = subprocess.run([LIVE_DATA_HELPER], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=5, check=False)
        if result.returncode == 0:
            source = _recorded_source(_single_path_line(result.stdout), memory)
            return source if recorded is None or source == expected else ()
        if result.returncode == 1 and recorded is None:
            return _conventional_live_trees(runtime, memory)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    # A broken or contradictory record is not permission to use another tree.
    return ()


def module_basename(path: str) -> str:
    return os.path.basename(path.rstrip(os.sep))


def _module_order(path):
    name = module_basename(path)
    number = re.match(r"[0-9]+", name)
    return (int(number.group()) if number else 0, name, path)


def is_module_image(relative: str) -> bool:
    """Boot modules are at the media root or recursively below modules/."""
    return relative.endswith('.sb') and (
        os.path.dirname(relative) in ('', '.') or relative.startswith('modules/'))


def module_image_paths(source: str) -> dict:
    """Map unambiguous basenames to files, in the initrd's layer order."""
    if not os.path.isdir(source):
        return {}
    paths = [os.path.join(source, name) for name in os.listdir(source)
             if name.endswith('.sb') and os.path.isfile(os.path.join(source, name))]
    extra = []
    for root, _dirs, files in os.walk(os.path.join(source, 'modules')):
        extra.extend(os.path.join(root, name) for name in files if name.endswith('.sb'))
    result = {}
    for path in sorted(paths, key=_module_order) + sorted(extra, key=_module_order):
        name = module_basename(path)
        if name in result:
            raise ValueError('Duplicate module basename: ' + name)
        result[name] = path
    return result


def list_live_module_names(minios_source: Optional[str] = None) -> List[str]:
    candidates = [minios_source] if minios_source else live_minios_candidates()
    for base in candidates:
        if not base or not os.path.isdir(base):
            continue
        names = list(module_image_paths(base))
        if names:
            return names
    return []


def list_bundle_module_names(base_dir: str = DEFAULT_BUNDLES_DIR) -> List[str]:
    if not os.path.isdir(base_dir):
        return []
    return sorted(name for name in os.listdir(base_dir) if name.endswith(".sb") and os.path.isdir(os.path.join(base_dir, name)))


def discover_module_names() -> List[str]:
    live = list_live_module_names()
    if live:
        return live
    return list_bundle_module_names()


def module_size_bytes(
    name: str,
    install_mode: str = "live",
    minios_source: Optional[str] = None,
    bundles_dir: str = DEFAULT_BUNDLES_DIR,
) -> Optional[int]:
    """Return storage used by a live image or expanded native module data."""
    if install_mode == "live":
        candidates = [minios_source] if minios_source else live_minios_candidates()
        for base in candidates:
            path = module_image_paths(base).get(module_basename(name), "") if base else ""
            if os.path.isfile(path):
                return os.path.getsize(path)
        return None

    bundle = os.path.join(bundles_dir, name)
    if not os.path.isdir(bundle):
        return None
    total = 0
    try:
        for root, _, files in os.walk(bundle):
            for filename in files:
                path = os.path.join(root, filename)
                if os.path.isfile(path):
                    total += os.path.getsize(path)
    except OSError:
        return None
    return total


def calculate_module_sizes(module_names: Iterable[str], install_mode: str = "live", minios_source=None) -> dict:
    """Calculate module sizes once so callers can cache the potentially slow scan."""
    return {name: module_size_bytes(name, install_mode=install_mode, minios_source=minios_source) for name in module_names}


def selected_modules_size_bytes(selected_modules: Iterable[str], module_sizes: dict) -> Optional[int]:
    sizes = [module_sizes.get(name) for name in selected_modules]
    if any(size is None for size in sizes):
        return None
    return sum(sizes)


def payload_size_bytes(selected_modules: Iterable[str], install_mode: str = "live", minios_source=None) -> Optional[int]:
    """Measure all selected payload, including live boot and metadata assets."""
    selected = set(selected_modules)
    if install_mode != "live":
        sizes = calculate_module_sizes(selected, install_mode=install_mode)
        return selected_modules_size_bytes(selected, sizes)
    for source in ([minios_source] if minios_source else live_minios_candidates()):
        if not os.path.isdir(source):
            continue
        total = 0
        try:
            for root, dirs, files in os.walk(source):
                # Live installation copies modules and boot assets, not the
                # running session. In toram the session lives inside source
                # and can contain dangling links, sockets and changing files.
                if root == source:
                    dirs[:] = [name for name in dirs if name != "changes"]
                for name in files:
                    path = os.path.join(root, name)
                    rel = os.path.relpath(path, source)
                    if is_module_image(rel) and name not in selected:
                        continue
                    total += os.path.getsize(path)
        except OSError:
            return None
        return total
    return None


def payload_overhead_bytes(module_names: Iterable[str], install_mode: str = "live", minios_source=None) -> Optional[int]:
    """Return non-module live assets that every selected installation needs."""
    if install_mode != "live":
        return 0
    names = list(module_names)
    total = payload_size_bytes(names, install_mode=install_mode, minios_source=minios_source)
    modules = selected_modules_size_bytes(names, calculate_module_sizes(names, install_mode=install_mode, minios_source=minios_source))
    if total is None or modules is None:
        return None
    return max(0, total - modules)


def required_root_mib(module_bytes: int) -> int:
    """Selected data plus proportional working/filesystem headroom, rounded up."""
    if module_bytes is None or module_bytes < 0:
        raise ValueError("module size is unavailable")
    required_bytes = (module_bytes * INSTALL_SPACE_PERCENT + 99) // 100
    return max(1, (required_bytes + MIB - 1) // MIB)


def system_module_names(module_names: List[str], minios_source: Optional[str] = None) -> List[str]:
    """Exclude independent modules/ images from the system layer chain.

    Without a media inventory, retain the historical bundle-only behavior;
    filenames alone cannot identify where a module came from.
    """
    candidates = [minios_source] if minios_source else live_minios_candidates()
    for source in candidates:
        if not source:
            continue
        paths = module_image_paths(source)
        if paths:
            extra = {name for name, path in paths.items()
                     if os.path.dirname(os.path.relpath(path, source)) not in ('', '.')}
            return [name for name in module_names if name not in extra]
    return list(module_names)


def required_prefix_count(module_names: List[str], minios_source=None) -> int:
    module_names = system_module_names(module_names, minios_source)
    for index, name in enumerate(module_names):
        if "kernel" in name.lower():
            return index + 1
    return 1 if module_names else 0


def parse_module_list(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def normalize_selected_modules(module_names: List[str], selected_modules: Optional[Iterable[str]] = None,
                               minios_source: Optional[str] = None) -> List[str]:
    """Include lower system layers, preserving independent modules/ choices."""
    if not module_names:
        return []
    selected = [module_basename(item) for item in (selected_modules or []) if item]
    if not selected:
        return list(module_names)
    index_by_name = {name: idx for idx, name in enumerate(module_names)}
    unknown = [name for name in selected if name not in index_by_name]
    if unknown:
        raise ValueError("Unknown module(s): " + ", ".join(unknown))
    system = system_module_names(module_names, minios_source)
    selected_set = set(selected)
    highest = max((index for index, name in enumerate(system) if name in selected_set), default=-1)
    mandatory = next((index + 1 for index, name in enumerate(system)
                      if 'kernel' in name.lower()), 1 if system else 0)
    highest = max(highest, mandatory - 1)
    included = selected_set | set(system[:highest + 1])
    return [name for name in module_names if name in included]


def selected_module_set(module_names: List[str], selected_modules: Optional[Iterable[str]] = None) -> set:
    return set(normalize_selected_modules(module_names, selected_modules))
