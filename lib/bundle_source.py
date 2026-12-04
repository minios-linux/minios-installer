#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import errno
import filecmp
import gettext
import os
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Callable, Iterable, List, Optional, Tuple

from kernel_metadata import _status_stanzas
from module_selection import (
    list_live_module_names, live_minios_candidates, module_basename,
    module_image_paths, normalize_selected_modules,
)


gettext.bindtextdomain("minios-installer", "/usr/share/locale")
gettext.textdomain("minios-installer")
_ = gettext.gettext


DEFAULT_BUNDLES_DIR = "/run/initramfs/memory/bundles"
DEFAULT_CHANGES_DIR = "/run/initramfs/memory/changes"
DPKG_STATE_TOOL = "/usr/bin/minios-dpkg-state"


def find_bundle_dirs(base_dir: str = DEFAULT_BUNDLES_DIR, selected_modules: Optional[Iterable[str]] = None) -> List[str]:
    """Return mounted MiniOS bundle directories sorted in module order."""
    if not os.path.isdir(base_dir):
        raise RuntimeError(_("MiniOS bundle directory not found: {path}").format(path=base_dir))
    bundles = []
    for name in sorted(os.listdir(base_dir)):
        path = os.path.join(base_dir, name)
        if not name.endswith(".sb"):
            continue
        if os.path.islink(path):
            raise RuntimeError(_("Bundle path is a symbolic link: {path}").format(path=path))
        if os.path.isdir(path):
            bundles.append(path)
    if not bundles:
        raise RuntimeError(_("No MiniOS bundles found in {path}").format(path=base_dir))
    # Root layers load first, followed by modules/ layers even if a custom
    # filename has a lower numeric prefix. Match the live source when present.
    order = {name: index for index, name in enumerate(list_live_module_names())}
    if order:
        bundles.sort(key=lambda path: (order.get(module_basename(path), len(order)),
                                       module_basename(path)))
    if selected_modules:
        names = [module_basename(path) for path in bundles]
        selected = set(normalize_selected_modules(names, selected_modules))
        bundles = [path for path in bundles if module_basename(path) in selected]
    return bundles


def preflight_selected_bundles(base_dir: str = DEFAULT_BUNDLES_DIR, selected_modules: Optional[Iterable[str]] = None) -> int:
    """Validate and measure the exact native overlay input before partitioning."""
    total = 0
    for bundle in find_bundle_dirs(base_dir, selected_modules):
        bundle_bytes = 0
        try:
            for root, _dirs, files in os.walk(bundle):
                for name in files:
                    path = os.path.join(root, name)
                    size = os.lstat(path).st_size
                    if size < 0:
                        raise OSError("negative size")
                    bundle_bytes += max(size, 512)
        except OSError as exc:
            raise RuntimeError(_("Selected bundle cannot be measured: {path}").format(path=bundle)) from exc
        if bundle_bytes <= 0:
            raise RuntimeError(_("Selected bundle is empty: {path}").format(path=bundle))
        total += bundle_bytes
    if total <= 0:
        raise RuntimeError(_("Selected native bundle payload is absent or empty."))
    return total


def build_overlay_lowerdir(bundle_dirs: List[str]) -> str:
    """
    Build overlayfs lowerdir with highest-priority bundle first.

    Bundle names are sorted ascending for module order (00, 01, ...). overlayfs
    expects the most specific layer first, so lowerdir is reversed.
    """
    if not bundle_dirs:
        raise RuntimeError(_("No MiniOS bundles specified."))
    return ":".join(reversed(bundle_dirs))


class BundleOverlay:
    def __init__(self, base_dir: str = DEFAULT_BUNDLES_DIR, log_cb: Optional[Callable[[str], None]] = None, selected_modules: Optional[Iterable[str]] = None):
        self.base_dir = base_dir
        self.log_cb = log_cb or (lambda _msg: None)
        self.selected_modules = list(selected_modules or [])
        self.mount_dir: Optional[str] = None
        self.scratch_dir: Optional[str] = None
        self.mounted = False

    def __enter__(self) -> str:
        bundles = find_bundle_dirs(self.base_dir, self.selected_modules)
        fragments, snapshots = _bundle_package_state(bundles)
        media_images = _media_images() if fragments or len(snapshots) > 1 else {}
        extra_snapshots = []
        if len(snapshots) > 1:
            for index, (bundle, path) in enumerate(snapshots):
                name = module_basename(bundle)
                if (name not in media_images or (index == 0 and not media_images[name])
                        or (media_images[name] and extra_snapshots)):
                    raise RuntimeError(_("Cannot combine monolithic dpkg snapshots from independent or unidentified modules: {module}").format(
                        module=name))
                if not media_images[name]:
                    extra_snapshots.append((bundle, path))
        if fragments:
            # The image's system layers are built with OverlayFS. Custom
            # exports may retain the whiteout format of their original union.
            check_whiteouts = [bundle for bundle in bundles if not media_images.get(module_basename(bundle))]
        else:
            check_whiteouts = bundles
        use_overlay = (not any(char in bundle for bundle in bundles for char in ",:\\")
                       and not _requires_copy(check_whiteouts))
        scratch_parent = _scratch_parent_for_bundles(self.base_dir)
        self.scratch_dir = tempfile.mkdtemp(prefix="minios-native-overlay-", dir=scratch_parent)
        self.mount_dir = os.path.join(self.scratch_dir, "union")
        upperdir = os.path.join(self.scratch_dir, "upper")
        workdir = os.path.join(self.scratch_dir, "work")
        try:
            os.mkdir(self.mount_dir)
            if use_overlay and not any(char in self.scratch_dir for char in ",:\\"):
                os.mkdir(upperdir)
                os.mkdir(workdir)
                # The writable directories are private and start empty.
                opts = f"lowerdir={build_overlay_lowerdir(bundles)},upperdir={upperdir},workdir={workdir}"
                cmd = ["mount", "-t", "overlay", "overlay", "-o", opts, self.mount_dir]
                self.log_cb("$ " + " ".join(cmd))
                try:
                    env = os.environ.copy()
                    env.setdefault("LIBMOUNT_FORCE_MOUNT2", "always")
                    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   universal_newlines=True, env=env)
                    self.mounted = True
                except (OSError, subprocess.CalledProcessError) as exc:
                    self.log_cb(
                        _("Overlay merge failed, materializing clean bundle root instead: {error}").format(error=exc)
                    )
            if not self.mounted:
                try:
                    materialize_bundles(bundles, self.mount_dir)
                except OSError as exc:
                    raise RuntimeError(
                        _("Failed to create clean merged root from MiniOS bundles: {error}").format(error=exc)
                    ) from exc
            _prepare_bundle_package_state(self.mount_dir, bundles, fragments, snapshots)
            if extra_snapshots:
                base_status = snapshots[-len(extra_snapshots) - 1][1]
                _check_extra_snapshots(self.mount_dir, bundles, base_status, extra_snapshots)
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self.mount_dir

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        if not self.mount_dir:
            return
        if self.mounted:
            subprocess.run(["umount", self.mount_dir], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(self.mount_dir, ignore_errors=True)
        if self.scratch_dir:
            shutil.rmtree(self.scratch_dir, ignore_errors=True)
        self.mount_dir = None
        self.scratch_dir = None
        self.mounted = False


def _package_directory(root: str, *components: str) -> Optional[str]:
    path = root
    for component in components:
        path = os.path.join(path, component)
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(mode):
            raise RuntimeError(_("Invalid dpkg database directory in the selected modules: {path}").format(path=path))
    return path


def _media_images():
    """Map known module names to whether they belong to the system chain."""
    for source in live_minios_candidates():
        inventory = module_image_paths(source)
        if inventory:
            return {name: os.path.dirname(path) == source for name, path in inventory.items()}
    return {}


def _bundle_package_state(bundles: List[str]) -> Tuple[bool, List[Tuple[str, str]]]:
    fragments = False
    snapshots = []
    for bundle in bundles:
        database = _package_directory(bundle, "var", "lib", "dpkg")
        if database is None:
            continue
        fragments |= os.path.lexists(os.path.join(database, "status.d"))
        status_path = os.path.join(database, "status")
        if not os.path.lexists(status_path):
            continue
        # A native OverlayFS whiteout can delete the lower status altogether.
        info = os.lstat(status_path)
        if _is_overlay_whiteout(status_path, info):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(_("No regular dpkg status file in the selected modules."))
        snapshots.append((bundle, status_path))
    if fragments and snapshots:
        raise RuntimeError(_("Selected modules mix monolithic and fragmented dpkg status."))
    if fragments and not (os.path.isfile(DPKG_STATE_TOOL) and os.access(DPKG_STATE_TOOL, os.X_OK)):
        raise RuntimeError(_("Native installation from fragmented package modules requires the minios-dpkg-state package (12.0.0 or newer)."))
    return fragments, snapshots


def _prepare_bundle_package_state(root, bundles, fragments, snapshots) -> None:
    if not (fragments or snapshots):
        return
    database = _package_directory(root, "var", "lib", "dpkg")
    if database is None:
        raise RuntimeError(_("No dpkg database in the selected modules."))
    status_path = os.path.join(database, "status")
    if fragments:
        subprocess.run(
            [DPKG_STATE_TOOL, "compose", status_path] + bundles,
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True)
    if os.path.islink(status_path) or not os.path.isfile(status_path):
        raise RuntimeError(_("No regular dpkg status file in the selected modules."))
    if len(snapshots) > 1:
        _check_legacy_snapshot(database, status_path, snapshots)


def _check_legacy_snapshot(database, status_path, snapshots) -> None:
    # Puzzle builds could filter even media-root layers. Check that the
    # selected package files support omissions and version changes in status.
    effective = {(fields.get("Package"), fields.get("Architecture")): fields.get("Version")
                 for fields, _text in _status_stanzas(status_path)}
    effective_info = _package_directory(database, "info")
    newer_lists = set()
    removed_lists = {}
    for _bundle, path in reversed(snapshots):
        layer_info = _package_directory(os.path.dirname(path), "info")
        for fields, _text in _status_stanzas(path):
            status = fields.get("Status", "").split()
            package = fields.get("Package", "")
            arch = fields.get("Architecture", "")
            if not status or status[-1] not in ("installed", "triggers-awaited", "triggers-pending"):
                continue
            if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", package) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", arch):
                raise RuntimeError(_("Invalid package identity in legacy dpkg status."))
            names = (package + ".list", "{}:{}.list".format(package, arch))
            instance = (package, arch)
            has_list = bool(layer_info and any(_is_package_list(os.path.join(layer_info, name)) for name in names))
            if instance in effective:
                if fields.get("Version") == effective[instance]:
                    if has_list:
                        newer_lists.add(instance)
                elif instance not in newer_lists:
                    raise RuntimeError(_("Cannot verify the selected version of {package} in the monolithic dpkg snapshots.").format(
                        package=package))
            elif effective_info and any(os.path.lexists(os.path.join(effective_info, name)) for name in names):
                raise RuntimeError(_("Cannot verify removal of {package} from the selected monolithic dpkg snapshots.").format(
                    package=package))
            else:
                removed_lists[instance] = removed_lists.get(instance, False) or has_list
    for (package, _arch), has_list in removed_lists.items():
        if not has_list:
            raise RuntimeError(_("Cannot verify removal of {package} from the selected monolithic dpkg snapshots.").format(
                package=package))


def _legacy_package_lists(path):
    """Map dpkg list filenames to the package states that own them."""
    records = {}
    conffiles = {}
    instances = set()
    for fields, _text in _status_stanzas(path):
        state = fields.get("Status", "").split()
        package = fields.get("Package", "")
        arch = fields.get("Architecture", "")
        version = fields.get("Version")
        if (len(state) != 3 or state[0] not in ("unknown", "install", "hold", "deinstall", "purge")
                or state[1] not in ("ok", "reinstreq")
                or state[-1] not in ("not-installed", "config-files", "half-installed", "unpacked",
                                     "half-configured", "triggers-awaited", "triggers-pending", "installed")
                or not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", package)
                or (arch and not re.fullmatch(r"[a-z0-9][a-z0-9-]*", arch)) or (package, arch) in instances):
            raise RuntimeError(_("Invalid package identity in legacy dpkg status."))
        instances.add((package, arch))
        if state[-1] == "not-installed":
            continue
        if not (arch and version):
            raise RuntimeError(_("Invalid package identity in legacy dpkg status."))
        prefix = package + ":" + arch if fields.get("Multi-Arch") == "same" else package
        name = prefix + ".list"
        if name in records:
            raise RuntimeError(_("Invalid package identity in legacy dpkg status."))
        records[name] = (arch, version, state[-1] == "config-files")
        conffiles[name] = set()
        for line in fields.get("Conffiles", "").splitlines():
            match = re.fullmatch(r"[ \t]+(/.+?)[ \t]+[0-9a-f]{32}(?:[ \t]+\S+)*", line)
            if match:
                conffiles[name].add(match.group(1))
    return records, conffiles


def _check_extra_snapshots(root, bundles, base_status, snapshots) -> None:
    # A media path supplies layer order, not a package-state contract. An
    # extra snapshot must inherit its predecessor or show the package changes.
    previous, previous_conffiles = _legacy_package_lists(base_status)
    changed_lists = {}
    removals = []
    for bundle, status_path in snapshots:
        current, conffiles = _legacy_package_lists(status_path)
        database = os.path.dirname(status_path)
        info = _package_directory(database, "info")
        for name in previous.keys() - current.keys():
            if not _hides_legacy_list(bundle, info, name):
                raise RuntimeError(_("Cannot verify removal of {package} from the selected monolithic dpkg snapshots.").format(
                    package=name[:-5]))
            changed_lists.pop(name, None)
        lower = bundles[:bundles.index(bundle)]
        for name, old_record in previous.items():
            record = current.get(name)
            if record is None or (not old_record[2] and record[2]):
                _origin, package_list = _lower_legacy_list(lower, name)
                if not package_list:
                    raise RuntimeError(_("Cannot verify removal of {package} from the selected monolithic dpkg snapshots.").format(
                        package=name[:-5]))
                removals.append((name, lower, _legacy_list_paths(package_list), previous_conffiles))
        for name, record in current.items():
            if previous.get(name) == record:
                continue
            _arch, _version, config_files = record
            package_list = os.path.join(info, name) if info else None
            if not (package_list and _is_package_list(package_list)):
                raise RuntimeError(_("Cannot verify package files for {package} in the selected monolithic dpkg snapshots.").format(
                    package=name[:-5]))
            paths = _legacy_list_paths(package_list)
            if not config_files and not any(
                    not path.startswith("/var/lib/dpkg/") and _legacy_payload_file(_legacy_payload(bundle, path)[1])
                    for path in paths):
                raise RuntimeError(_("Cannot verify package files for {package} in the selected monolithic dpkg snapshots.").format(
                    package=name[:-5]))
            changed_lists[name] = (bundle, package_list, paths)
        previous, previous_conffiles = current, conffiles

    database = _package_directory(root, "var", "lib", "dpkg")
    if not filecmp.cmp(os.path.join(database, "status"), snapshots[-1][1], shallow=False):
        raise RuntimeError(_("The selected monolithic dpkg snapshot is hidden by a later module."))
    info = _package_directory(database, "info")
    effective_lists = {name for name in os.listdir(info) if name.endswith(".list")} if info else set()
    if effective_lists != set(previous):
        raise RuntimeError(_("The selected monolithic dpkg snapshot does not match the merged package file lists."))
    for name in previous:
        effective_list = os.path.join(info, name)
        if not _is_package_list(effective_list):
            raise RuntimeError(_("The selected monolithic dpkg snapshot does not match the merged package file lists."))

    touched = set()
    for _name, _lower, paths, _conffiles in removals:
        touched.update(paths)
    for _bundle, _package_list, paths in changed_lists.values():
        touched.update(paths)
    owners = _legacy_path_owners(root, info, previous, conffiles, touched)
    for name, (bundle, package_list, paths) in changed_lists.items():
        if (not filecmp.cmp(package_list, os.path.join(info, name), shallow=False)
                or not _verify_extra_payload(root, bundle, name, previous[name][2], paths, conffiles[name], owners)):
            raise RuntimeError(_("Cannot verify package files for {package} in the selected monolithic dpkg snapshots.").format(
                package=name[:-5]))
    for name, lower, paths, old_conffiles in removals:
        for path in sorted(paths):
            relative, mode = _legacy_payload(root, path)
            if (mode and not stat.S_ISDIR(mode) and
                    not _retained_legacy_path(root, bundles, lower, relative, owners[relative], previous, old_conffiles)):
                raise RuntimeError(_("Cannot verify removal of {package}: {path} remains in the selected modules.").format(
                    package=name[:-5], path=path))


def _lower_legacy_list(bundles, name):
    """Find a visible list in a prefix of the selected layer stack."""
    for bundle in reversed(bundles):
        info = _package_directory(bundle, "var", "lib", "dpkg", "info")
        if info:
            path = os.path.join(info, name)
            if _is_package_list(path):
                return bundle, path
            if os.path.lexists(path) and not _is_overlay_whiteout(path, os.lstat(path)):
                break
        if _hides_legacy_list(bundle, info, name):
            break
    return None, None


def _hides_legacy_list(bundle, info, name) -> bool:
    if info:
        package_list = os.path.join(info, name)
        if os.path.lexists(package_list):
            return _is_overlay_whiteout(package_list, os.lstat(package_list))
    # Include whiteouts and opacity at the info directory or any ancestor.
    directory = os.path.join(bundle, "var", "lib", "dpkg", "info")
    entry = name
    while True:
        if (os.path.lexists(os.path.join(directory, ".wh." + entry))
                or os.path.lexists(os.path.join(directory, ".wh..wh..opq"))
                or any(_overlay_xattr(directory, attr) == b"y"
                       for attr in ("trusted.overlay.opaque", "user.overlay.opaque")
                       if os.path.isdir(directory))):
            return True
        if directory == bundle:
            return False
        directory, entry = os.path.split(directory)


def _legacy_list_paths(package_list):
    paths = set()
    with open(package_list, encoding="utf-8", errors="surrogateescape") as stream:
        for line in stream:
            path = line.rstrip("\n")
            if path in ("/", "/."):
                continue
            if (not path.startswith("/") or path.startswith("//") or os.path.normpath(path) != path
                    or "\0" in path):
                raise RuntimeError(_("Invalid package file list in the selected modules: {path}").format(
                    path=package_list))
            paths.add(path)
    return paths


def _legacy_payload(tree, path):
    """Look up a listed path without following its final symlink."""
    tree = os.path.realpath(tree)
    parts = path.lstrip("/").split("/")
    parent = []
    links = 0
    while len(parts) > 1:
        part = parts.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            del parent[-1:]
            continue
        candidate = os.path.join(tree, *parent, part)
        if not os.path.islink(candidate):
            parent.append(part)
            continue
        target = os.readlink(candidate)
        if target.startswith("/"):
            parent = []
        parts = target.split("/") + parts
        links += 1
        if links > 40:
            raise RuntimeError(_("Cannot resolve package payload path in the selected modules: {path}").format(path=path))
    canonical = "/" + "/".join(parent + parts)
    resolved = os.path.join(tree, canonical.lstrip("/"))
    try:
        info = os.lstat(resolved)
    except (FileNotFoundError, NotADirectoryError):
        return canonical, 0
    return canonical, 0 if _is_overlay_whiteout(resolved, info) else info.st_mode


def _legacy_payload_file(mode):
    return stat.S_ISREG(mode) or stat.S_ISLNK(mode)


def _legacy_path_owners(root, info, packages, conffiles, touched):
    """Index effective ownership only for paths involved in a change."""
    owners = {_legacy_payload(root, path)[0]: set() for path in touched}
    if not owners:
        return owners
    basenames = {os.path.basename(path) for path in owners}
    for name, (_arch, _version, config_files) in packages.items():
        paths = _legacy_list_paths(os.path.join(info, name))
        if config_files:
            paths.intersection_update(conffiles[name])
        for path in paths:
            if os.path.basename(path) in basenames:
                canonical, _mode = _legacy_payload(root, path)
                if canonical in owners:
                    owners[canonical].add(name)
    return owners


def _verify_extra_payload(root, bundle, name, config_files, paths, conffiles, owners):
    # MiniOS can filter these paths in dpkg or prune them after installation.
    prunable = ("/usr/share/doc/", "/usr/share/man/", "/usr/share/info/",
                "/usr/share/help/", "/usr/share/gnome/help/", "/usr/share/locale/",
                "/usr/share/fluxbox/nls/", "/usr/share/i18n/locales/")
    specific = False
    for path in paths:
        canonical, mode = _legacy_payload(root, path)
        if stat.S_ISDIR(mode):
            continue
        if config_files:
            if mode and path not in conffiles:
                return False
            continue
        optional = (path + "/").startswith(prunable)
        if not _legacy_payload_file(mode):
            # 05-lxqt-apps removes this launcher without updating xterm.list.
            lxqt_launcher = name == "xterm.list" and path == "/usr/share/applications/xterm.desktop"
            if not mode and (optional or lxqt_launcher):
                continue
            return False
        shared = owners[canonical] - {name}
        source_mode = _legacy_payload(bundle, path)[1]
        if not source_mode and canonical != path:
            source_mode = _legacy_payload(bundle, canonical)[1]
        supplied = stat.S_IFMT(source_mode) == stat.S_IFMT(mode)
        # Documentation and other prunable data cannot attest a separate
        # Multi-Arch: same instance, even if the other architecture pruned it.
        if (supplied and stat.S_ISREG(mode) and not shared
                and (":" not in name or not optional)
                and not canonical.startswith("/var/lib/dpkg/")):
            specific = True
        elif not (shared or supplied or optional or path in conffiles):
            return False
    return config_files or specific


def _retained_legacy_path(root, bundles, lower, path, owners, packages, old_conffiles):
    for owner in owners:
        # A residual package may retain a configuration file, not gain
        # ownership of an old executable by declaring it a conffile.
        if packages[owner][2] and not any(
                _legacy_payload(root, item)[0] == path for item in old_conffiles.get(owner, ())):
            continue
        _origin, prior_list = _lower_legacy_list(lower, owner)
        if prior_list and any(_legacy_payload(root, item)[0] == path for item in _legacy_list_paths(prior_list)):
            return True
        origin, current_list = _lower_legacy_list(bundles, owner)
        if current_list and any(
                _legacy_payload(root, item)[0] == path and
                (_legacy_payload_file(_legacy_payload(origin, item)[1])
                 or _legacy_payload_file(_legacy_payload(origin, path)[1]))
                for item in _legacy_list_paths(current_list)):
            return True
    return False


def _is_package_list(path: str) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and not _is_overlay_whiteout(path, info)


def _requires_copy(bundles: List[str]) -> bool:
    # OverlayFS doesn't interpret AUFS names. Old kernels also don't support
    # xattr whiteouts, and the default mount doesn't read user.overlay xattrs.
    def unreadable(exc):
        raise exc

    for bundle in bundles:
        for root, dirs, files in os.walk(bundle, onerror=unreadable):
            if (any(name.startswith(".wh.") for name in dirs + files) or
                    _overlay_xattr(root, "trusted.overlay.opaque") == b"x" or
                    _overlay_xattr(root, "user.overlay.opaque") in (b"x", b"y")):
                return True
    return False


def _scratch_parent_for_bundles(base_dir: str) -> Optional[str]:
    if base_dir == DEFAULT_BUNDLES_DIR:
        parent = os.path.join(DEFAULT_CHANGES_DIR, "tmp")
    elif base_dir.endswith("/bundles"):
        parent = os.path.join(os.path.dirname(base_dir), "changes", "tmp")
    else:
        parent = tempfile.gettempdir()
    try:
        if os.path.realpath(parent) != os.path.abspath(parent):
            return None
        os.makedirs(parent, exist_ok=True)
        return parent
    except OSError:
        return None


def materialize_bundles(bundle_dirs: List[str], target_dir: str) -> None:
    """Create a clean merged root by copying bundle layers in module order."""
    for bundle_dir in bundle_dirs:
        _copy_layer(bundle_dir, target_dir)


def _copy_layer(source_dir: str, target_dir: str) -> None:
    _copy_tree_no_follow(source_dir, target_dir)


def _copy_tree_no_follow(source_dir: str, target_dir: str) -> None:
    if os.path.islink(target_dir):
        raise RuntimeError(_("Cannot materialize bundles through a symbolic link: {path}").format(path=target_dir))
    os.makedirs(target_dir, exist_ok=True)
    opaque = tuple(_overlay_xattr(source_dir, name + ".opaque")
                   for name in ("trusted.overlay", "user.overlay"))
    if b"y" in opaque:
        _apply_whiteout(target_dir, ".wh..wh..opq")
    with os.scandir(source_dir) as entries:
        layer_entries = list(entries)
    # Whiteouts only hide the lower layers, irrespective of directory order.
    for entry in layer_entries:
        if entry.name.startswith(".wh."):
            _apply_whiteout(target_dir, entry.name)
    for entry in layer_entries:
        if entry.name.startswith(".wh."):
            continue
        dest = os.path.join(target_dir, entry.name)
        if entry.is_dir(follow_symlinks=False):
            if os.path.islink(dest) or not os.path.isdir(dest):
                _remove_path(dest)
            _copy_tree_no_follow(entry.path, dest)
        else:
            _copy_entry(entry.path, dest, b"x" in opaque)
    _copy_metadata(source_dir, target_dir, os.lstat(source_dir))


def _overlay_xattr(path: str, name: str) -> Optional[bytes]:
    try:
        return os.getxattr(path, name, follow_symlinks=False)
    except OSError as exc:
        if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
            raise
        return None


def _is_overlay_whiteout(path, info, check_xattr=True) -> bool:
    if stat.S_ISCHR(info.st_mode):
        # Older OverlayFS layers store whiteouts as 0:0 devices.
        return info.st_rdev == 0
    return (check_xattr and stat.S_ISREG(info.st_mode) and info.st_size == 0 and
            any(_overlay_xattr(path, name) is not None
                for name in ("trusted.overlay.whiteout", "user.overlay.whiteout")))


def _apply_whiteout(dest_root: str, name: str) -> None:
    if name == ".wh..wh..opq":
        for entry in os.listdir(dest_root):
            _remove_path(os.path.join(dest_root, entry))
        return
    target = name[4:]
    if not target or target in (".", "..") or os.path.sep in target:
        return
    _remove_path(os.path.join(dest_root, target))


def _copy_entry(src: str, dest: str, check_xattr: bool) -> None:
    _remove_path(dest)
    src_stat = os.lstat(src)
    if _is_overlay_whiteout(src, src_stat, check_xattr):
        return
    if stat.S_ISLNK(src_stat.st_mode):
        os.symlink(os.readlink(src), dest)
    elif stat.S_ISREG(src_stat.st_mode):
        shutil.copyfile(src, dest, follow_symlinks=False)
    else:
        os.mknod(dest, src_stat.st_mode, src_stat.st_rdev)
    _copy_metadata(src, dest, src_stat)


def _copy_metadata(src: str, dest: str, src_stat: os.stat_result) -> None:
    # chown can clear setuid/setgid and file capabilities. Restore them after
    # setting the owner, and never follow a symlink to change its referent.
    os.chown(dest, src_stat.st_uid, src_stat.st_gid, follow_symlinks=False)
    shutil.copystat(src, dest, follow_symlinks=False)


def _remove_path(path: str) -> None:
    if os.path.lexists(path):
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)
