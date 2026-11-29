#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import getpass
import gettext
import json
import os
import re
import sys
import subprocess

from copy_utils import bind_live_data, find_minios_source
from disk_utils import ensure_safe_target_device, get_device_identity
from disk_utils import find_available_disks, native_install_supported
from session_storage import (session_creation_available, validate_persistence_password,
                             runtime_dynblk_max_size_mib, persistence_initial_mib)
from install_state import InstallState, UserConfig
from live_deploy import (
    DYNBLK_COMPRESSION_CODECS, require_directory_boot_source, run_live_install,
    runtime_dynblk_compression_codecs, runtime_supports_dynblk_persistence,
    runtime_supports_luks_persistence, runtime_supports_vmdk_persistence,
)
from module_selection import (
    discover_module_names,
    list_live_module_names,
    normalize_selected_modules,
    parse_module_list,
    required_root_mib,
    payload_size_bytes,
)
from native_deploy import run_native_install
from partition_planner import build_plan
from partition_scanner import scan_disk
from minios_security.security_profiles import SECURITY_PROFILE_IDS, default_security_profile

_ = gettext.gettext

# CLI flags that map 1:1 onto UserConfig attributes (except password hashing).
# Keep in sync with minios-configurator TAB_DEFINITIONS / live-config keys.
_USER_CONFIG_CLI = (
    # (argparse dest, UserConfig attr)
    ("username", "username"),
    ("full_name", "full_name"),
    ("user_default_groups", "user_default_groups"),
    ("password", "password"),
    ("root_password", "root_password"),
    ("link_user_dirs", "link_user_dirs"),
    ("bind_user_dirs", "bind_user_dirs"),
    ("user_dirs_path", "user_dirs_path"),
    ("noroot", "noroot"),
    ("hostname", "hostname"),
    ("locale", "locale"),
    ("timezone", "timezone"),
    ("default_target", "default_target"),
    ("enable_services", "enable_services"),
    ("disable_services", "disable_services"),
    ("keyboard_model", "keyboard_model"),
    ("keyboard", "keyboard"),
    ("keyboard_options", "keyboard_options"),
    ("keyboard_variants", "keyboard_variants"),
    ("module_mode", "module_mode"),
    ("config_cmdline", "config_cmdline"),
    ("config_debug", "config_debug"),
    ("export_logs", "export_logs"),
)

# Options whose semantics exist only for the modular live installation.
# argparse defaults are None where presence itself must be distinguishable.
_LIVE_ONLY_NATIVE_REJECTIONS = (
    ("boot_menu", "--boot-menu"),
    ("persistence_mode", "--persistence-mode"),
    ("persistence_encryption", "--persistence-encryption"),
    ("persistence_compression", "--persistence-compression"),
    ("persistence_size", "--persistence-size"),
    ("persistence_password_stdin", "--persistence-password-stdin"),
    ("config_file", "--config-file"),
    ("link_user_dirs", "--link-user-dirs"),
    ("bind_user_dirs", "--bind-user-dirs"),
    ("user_dirs_path", "--user-dirs-path"),
    ("noroot", "--noroot"),
    ("module_mode", "--module-mode"),
    ("config_cmdline", "--live-config-cmdline"),
    ("config_debug", "--config-debug"),
    ("export_logs", "--export-logs"),
)


def _bool_config_value(value: str) -> str:
    """Normalize CLI boolean tokens to 'true'/'false' (configurator format)."""
    v = value.strip().lower()
    if v in ("true", "1", "yes", "on"):
        return "true"
    if v in ("false", "0", "no", "off"):
        return "false"
    raise argparse.ArgumentTypeError(
        "expected true/false (also accepts yes/no, on/off, 1/0)"
    )


def user_config_from_args(args) -> tuple:
    """
    Build UserConfig from install CLI args.

    Returns (UserConfig, customized: bool).
    """
    user = UserConfig()
    customized = False
    for dest, attr in _USER_CONFIG_CLI:
        value = getattr(args, dest, None)
        if value is None or value == "":
            continue
        setattr(user, attr, value)
        customized = True
    return user, customized


def _plan_dict(plan):
    return {
        "device": plan.device,
        "use_gpt": plan.use_gpt,
        "use_efi": plan.use_efi,
        "wipe_disk": plan.wipe_disk,
        "reuse_esp": plan.reuse_esp,
        "esp_path": plan.esp_path,
        "esp_partuuid": plan.esp_partuuid,
        "directory_partuuid": plan.directory_partuuid,
        "replace_existing_directory": bool(plan.previous_directory and plan.replace_directory),
        "boot_action": plan.boot_action,
        "source_iso": plan.source_iso or None,
        "modules": list(plan.modules),
        "sector_size": plan.sector_size,
        "firmware_order": list(plan.firmware_order),
        "resize": vars(plan.resize) if plan.resize else None,
        "partitions": [p.__dict__ for p in plan.partitions],
        "summary": plan.summary_lines(),
    }


def _module_space_requirement(install_mode: str, selected_value: str = "", persistence_size_mib: int = 0, source=None) -> tuple:
    available = list_live_module_names(source) if source else discover_module_names()
    requested = parse_module_list(selected_value)
    selected = normalize_selected_modules(available, requested, minios_source=source)
    if not selected:
        return selected, 0
    total = payload_size_bytes(selected, install_mode=install_mode, minios_source=source)
    if total is None:
        raise RuntimeError("Cannot calculate selected module sizes.")
    persistence_size_mib = max(0, int(persistence_size_mib or 0)) if install_mode == "live" else 0
    return selected, required_root_mib(total) + persistence_size_mib


def _nonnegative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number")
    if parsed < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return parsed


def _validate_cli_inputs(args) -> None:
    """Reject unsafe, malformed, or mode-inapplicable CLI values."""
    install_mode = getattr(args, "mode", "live") or "live"
    if getattr(args, "placement", "") == "directory":
        if install_mode != "live" or not getattr(args, "data_partuuid", None):
            raise ValueError(_("{placement} requires {mode} and {partition}").format(
                placement="--placement directory", mode="--mode live", partition="--data-partuuid"))
    elif getattr(args, "replace_directory", False) or getattr(args, "data_partuuid", None):
        raise ValueError(_("{partition} and {replace} require {placement}").format(
            partition="--data-partuuid", replace="--replace-directory", placement="--placement directory"))
    if install_mode == "native" and not native_install_supported():
        raise ValueError("This live image supports only live installation; use --mode live")
    if install_mode == "native":
        for dest, option in _LIVE_ONLY_NATIVE_REJECTIONS:
            if getattr(args, dest, None) is not None:
                raise ValueError("{0} is available only with --mode live".format(option))
    else:
        if getattr(args, "swap_size", None) is not None:
            raise ValueError("--swap-size is available only with --mode native")
        if bool(getattr(args, "download_packages", False)):
            raise ValueError("--download-packages is available only with --mode native")
    user, _customized = user_config_from_args(args)
    checks = (
        ("username", user.username, r"[a-z_][a-z0-9_-]{0,31}"),
        ("hostname", user.hostname, r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"),
        ("locale", user.locale, r"[A-Za-z0-9_.@-]+(?:,[A-Za-z0-9_.@-]+)*"),
        ("timezone", user.timezone, r"[A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)+"),
    )
    for name, value, pattern in checks:
        if value and not re.fullmatch(pattern, value):
            raise ValueError("invalid --{0} value".format(name))
    for name in ("full_name", "keyboard", "keyboard_model", "keyboard_options", "keyboard_variants",
                 "enable_services", "disable_services", "config_cmdline"):
        value = getattr(user, name, "")
        if value and (len(value) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError("invalid --{0} value".format(name.replace("_", "-")))
    persistence_mode = getattr(args, "persistence_mode", None) or "none"
    persistence_encryption = getattr(args, "persistence_encryption", None) or "none"
    persistence_compression = getattr(args, "persistence_compression", None) or "none"
    if getattr(args, "persistence_password_stdin", False) and persistence_encryption != "luks":
        raise ValueError("--persistence-password-stdin requires --persistence-encryption luks")
    if persistence_mode != "none":
        if getattr(args, "mode", "live") != "live":
            raise ValueError("--persistence-mode is available only with --mode live")
        size = int(getattr(args, "persistence_size", 0) or 0)
        if persistence_mode == "native" and size:
            raise ValueError("--persistence-size applies only to dynfilefs, dynblk, and raw modes")
        if persistence_encryption == "luks":
            if persistence_mode not in ("dynfilefs", "dynblk", "vmdk", "raw"):
                raise ValueError("--persistence-encryption luks requires dynfilefs, dynblk, or raw mode")
            if not runtime_supports_luks_persistence(persistence_mode):
                raise ValueError("LUKS encryption is unavailable for the selected persistence mode")
        if persistence_mode == "native" and getattr(args, "filesystem", "ext4") in ("fat32", "ntfs"):
            raise ValueError("--persistence-mode native requires a POSIX-compatible target filesystem")
        if size < 0 or (persistence_mode not in ("dynblk", "vmdk") and size > 1000000):
            raise ValueError("--persistence-size must be 0 (default) or at most 1000000 MiB")
        if persistence_mode in ("dynblk", "vmdk"):
            if not (runtime_supports_vmdk_persistence() if persistence_mode == "vmdk" else runtime_supports_dynblk_persistence()):
                raise ValueError("DynBlk persistence is unavailable in this MiniOS image")
            if persistence_mode == "vmdk" and persistence_compression != "none":
                raise ValueError("VMDK sessions do not support compression")
            maximum = runtime_dynblk_max_size_mib(persistence_mode)
            if size > maximum:
                raise ValueError("--persistence-size must not exceed {} MiB for this DynBlk backend".format(maximum))
            if persistence_encryption == "luks" and persistence_compression != "none":
                raise ValueError("--persistence-compression is unavailable with LUKS encryption")
        elif persistence_compression != "none":
            raise ValueError("--persistence-compression applies only to DynBlk mode")
        if persistence_mode == "raw" and getattr(args, "filesystem", "ext4") == "fat32" and size > 4000:
            raise ValueError("--persistence-size must not exceed 4000 MiB on FAT32")
    else:
        if persistence_encryption != "none":
            raise ValueError("--persistence-encryption requires --persistence-mode")
        if persistence_compression != "none":
            raise ValueError("--persistence-compression requires --persistence-mode dynblk")
    if persistence_mode != "none" and not session_creation_available():
        raise ValueError("Install minios-session to create session storage.")


def _effective_persistence_size(args) -> int:
    persistence_mode = getattr(args, "persistence_mode", None) or "none"
    if persistence_mode not in ("dynfilefs", "dynblk", "vmdk", "raw"):
        return 0
    default_size = 16384 if persistence_mode in ("dynblk", "vmdk") else 4000
    return int(getattr(args, "persistence_size", None) or default_size)


def _persistence_space_requirement(args) -> int:
    size = _effective_persistence_size(args)
    mode = getattr(args, "persistence_mode", None) or "none"
    return persistence_initial_mib(mode, size)


def cmd_list_disks(args):
    disks = find_available_disks()
    if args.json:
        print(json.dumps(disks, indent=2))
        return 0
    for disk in disks:
        print(f"{disk['name']:12} {disk['size']:>10}  {disk.get('model', '')}")
    return 0


def cmd_plan(args):
    _validate_cli_inputs(args)
    iso = getattr(args, "live_iso", None)
    source = iso.source if iso else None
    if args.placement == "directory":
        source = source or find_minios_source()
        require_directory_boot_source(source)
    layout = scan_disk(ensure_safe_target_device(args.device))
    install_mode = getattr(args, "mode", "live") or "live"
    _selected, root_mib = _module_space_requirement(
        install_mode, getattr(args, "modules", ""), _persistence_space_requirement(args),
        source,
    )
    plan = build_plan(
        layout,
        args.placement,
        args.filesystem,
        install_mode=install_mode,
        swap_size_mib=getattr(args, "swap_size", None) or 0,
        boot_layout=getattr(args, "boot_layout", "auto"),
        alongside_size_mib=getattr(args, "alongside_size", 0),
        required_root_mib=root_mib,
        **(dict(directory_partuuid=args.data_partuuid, replace_directory=args.replace_directory)
           if args.placement == "directory" else {})
    )
    if args.placement == "directory":
        bind_live_data("", check_only=True, source=source, directory_uuid=plan.directory_uuid)
    plan.prepare_boot(install_mode)
    plan.bind_source(iso, _selected)
    if args.json:
        print(json.dumps(_plan_dict(plan), indent=2))
        return 0
    for line in plan.summary_lines():
        print(line)
    return 0



def _read_persistence_password(args) -> str:
    if getattr(args, "persistence_encryption", None) != "luks" or args.dry_run:
        return ""
    if getattr(args, "persistence_password_stdin", False):
        password = sys.stdin.buffer.readline().rstrip(b"\r\n").decode("utf-8")
        confirmation = sys.stdin.buffer.readline().rstrip(b"\r\n").decode("utf-8")
    else:
        if not sys.stdin.isatty():
            raise ValueError("Use --persistence-password-stdin for unattended encrypted installation")
        password = getpass.getpass("Session LUKS password: ")
        confirmation = getpass.getpass("Confirm session LUKS password: ")
    validate_persistence_password(password)
    if password != confirmation:
        raise ValueError("Session LUKS passwords do not match")
    return password


def cmd_install(args):
    if not args.yes and not args.dry_run:
        print("Refusing to install without --yes. Use --dry-run to preview commands.", file=sys.stderr)
        return 2
    if os.geteuid() != 0:
        print("minios-deploy install must be run as root.", file=sys.stderr)
        return 2

    _validate_cli_inputs(args)

    user, customized = user_config_from_args(args)
    config_override = None
    if getattr(args, "config_file", None):
        config_override = args.config_file
        if not os.path.isfile(config_override):
            print(f"minios-deploy: config file not found: {config_override}", file=sys.stderr)
            return 2

    target_device = ensure_safe_target_device(args.device)
    persistence_mode = getattr(args, "persistence_mode", None) or "none"
    persistence_size = _effective_persistence_size(args)
    selected_modules, root_mib = _module_space_requirement(
        args.mode, getattr(args, "modules", ""), _persistence_space_requirement(args),
        args.live_iso.source if getattr(args, "live_iso", None) else None)
    state = InstallState(
        live_iso=getattr(args, "live_iso", None),
        install_mode=args.mode,
        persistence_mode=persistence_mode,
        persistence_encryption=getattr(args, "persistence_encryption", None) or "none",
        persistence_compression=getattr(args, "persistence_compression", None) or "none",
        persistence_size_mib=persistence_size,
        persistence_password=_read_persistence_password(args),
        placement=args.placement,
        directory_partuuid=getattr(args, "data_partuuid", "") or "",
        replace_directory=bool(getattr(args, "replace_directory", False)),
        target_device=target_device,
        target_device_identity=get_device_identity(target_device),
        filesystem=args.filesystem,
        swap_size_mib=max(0, int(getattr(args, "swap_size", 0) or 0)),
        alongside_size_mib=max(0, int(getattr(args, "alongside_size", 0) or 0)),
        required_root_mib=root_mib,
        boot_layout=getattr(args, "boot_layout", "auto"),
        boot_config_type=getattr(args, "boot_menu", None) or "multilang",
        security_profile=args.security_profile or default_security_profile(args.mode),
        selected_modules=selected_modules,
        download_missing_packages=bool(getattr(args, "download_packages", False)),
        user_config=user,
        user_config_customized=customized,
        config_override_path=config_override,
    )

    def progress(percent, message):
        print(f"P: {percent:3d}% {message}", flush=True)

    def log(message):
        print(f"I: {message}", flush=True)

    if args.mode == "native":
        run_native_install(state, progress, log, dry_run=args.dry_run)
    else:
        run_live_install(state, progress, log, dry_run=args.dry_run)
    return 0


def _add_user_config_arguments(parser):
    """Installed-system settings shared with minios-configurator where applicable."""
    g = parser.add_argument_group(
        "system configuration",
        "Account/system settings; live mode writes matching minios-configurator keys to minios/config.conf",
    )
    g.add_argument("--config-file", metavar="PATH",
                   help="live only: base config.conf to copy/merge (default: /etc/live/config.conf when overrides are set)")
    # User
    g.add_argument("--username", help="LIVE_USERNAME")
    g.add_argument("--full-name", dest="full_name", help="LIVE_USER_FULLNAME")
    g.add_argument("--user-groups", dest="user_default_groups",
                   help="LIVE_USER_DEFAULT_GROUPS (comma/space separated)")
    g.add_argument("--password", help="user password (stored as LIVE_USER_PASSWORD_CRYPTED)")
    g.add_argument("--root-password", dest="root_password",
                   help="root password (stored as LIVE_ROOT_PASSWORD_CRYPTED)")
    g.add_argument("--link-user-dirs", type=_bool_config_value, metavar="BOOL",
                   help="live only: LIVE_LINK_USER_DIRS (true/false)")
    g.add_argument("--bind-user-dirs", type=_bool_config_value, metavar="BOOL",
                   help="live only: LIVE_BIND_USER_DIRS (true/false)")
    g.add_argument("--user-dirs-path", dest="user_dirs_path",
                   help="live only: LIVE_USER_DIRS_PATH")
    # System
    g.add_argument("--noroot", type=_bool_config_value, metavar="BOOL",
                   help="live only: LIVE_CONFIG_NOROOT (true/false)")
    g.add_argument("--hostname", help="LIVE_HOSTNAME")
    g.add_argument("--locale", "--locales", dest="locale",
                   help="LIVE_LOCALES (comma-separated, first is default)")
    g.add_argument("--timezone", help="LIVE_TIMEZONE")
    g.add_argument("--default-target", dest="default_target",
                   help="DEFAULT_TARGET (graphical[.target]|multi-user[.target]|rescue[.target])")
    g.add_argument("--enable-services", dest="enable_services",
                   help="ENABLE_SERVICES (comma-separated)")
    g.add_argument("--disable-services", dest="disable_services",
                   help="DISABLE_SERVICES (comma-separated)")
    # Keyboard
    g.add_argument("--keyboard-model", dest="keyboard_model",
                   help="LIVE_KEYBOARD_MODEL (e.g. pc105)")
    g.add_argument("--keyboard", "--keyboard-layouts", dest="keyboard",
                   help="LIVE_KEYBOARD_LAYOUTS (e.g. us,ru)")
    g.add_argument("--keyboard-options", dest="keyboard_options",
                   help="LIVE_KEYBOARD_OPTIONS (e.g. grp:alt_shift_toggle)")
    g.add_argument("--keyboard-variants", dest="keyboard_variants",
                   help="LIVE_KEYBOARD_VARIANTS")
    # Advanced
    g.add_argument("--module-mode", dest="module_mode", choices=["simple", "merged"],
                   help="live only: LIVE_MODULE_MODE")
    g.add_argument("--live-config-cmdline", dest="config_cmdline",
                   help="live only: LIVE_CONFIG_CMDLINE (extra live-config boot params)")
    g.add_argument("--config-debug", type=_bool_config_value, metavar="BOOL",
                   help="live only: LIVE_CONFIG_DEBUG (true/false)")
    g.add_argument("--export-logs", type=_bool_config_value, metavar="BOOL",
                   help="live only: EXPORT_LOGS (true/false)")


def build_parser(luks_available=None, dynblk_available=None, session_available=None,
                 dynblk_compression_codecs=None, vmdk_available=None):
    if session_available is None:
        session_available = session_creation_available()
    if dynblk_compression_codecs is None:
        dynblk_compression_codecs = DYNBLK_COMPRESSION_CODECS

    def add_persistence_argument(parser, *args, **kwargs):
        # Parse explicit requests for useful validation errors, but do not
        # advertise unavailable optional features in help or usage.
        if not session_available:
            kwargs["help"] = argparse.SUPPRESS
        parser.add_argument(*args, **kwargs)

    if luks_available is None:
        luks_available = any(runtime_supports_luks_persistence(mode) for mode in
                             ("raw", "dynfilefs", "dynblk", "vmdk"))
    if dynblk_available is None:
        dynblk_available = runtime_supports_dynblk_persistence()
    persistence_modes = ["none", "native", "dynfilefs"]
    if dynblk_available:
        persistence_modes.append("dynblk")
    if vmdk_available is None:
        vmdk_available = runtime_supports_vmdk_persistence()
    if vmdk_available:
        persistence_modes.append("vmdk")
    persistence_modes.append("raw")
    persistence_encryptions = ["none", "luks"] if luks_available else ["none"]
    install_modes = ["live", "native"] if native_install_supported() else ["live"]
    parser = argparse.ArgumentParser(
        prog="minios-deploy",
        description="MiniOS installer command-line interface",
    )
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("list-disks", help="list installable disks")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list_disks)

    p = sub.add_parser("plan", help="print the partition plan")
    p.add_argument("device")
    p.add_argument("--filesystem", default="ext4")
    p.add_argument("--placement", default="erase_all", choices=["erase_all", "free_space", "alongside_os", "directory"])
    p.add_argument("--data-partuuid", help=_("existing partition for /minios"))
    p.add_argument("--replace-directory", action="store_true", help=_("completely delete and replace an existing /minios"))
    p.add_argument("--alongside-size", type=_nonnegative_int, default=0, help="space to create for MiniOS when resizing, in MiB (default: calculated requirement)")
    p.add_argument("--mode", default="live", choices=install_modes)
    p.add_argument("--swap-size", type=_nonnegative_int, default=None, help="native only: swap size in MiB")
    p.add_argument("--modules", default="", help="comma-separated .sb modules used for the space calculation")
    add_persistence_argument(p, "--persistence-mode", default=None, choices=persistence_modes, help="live session persistence mode")
    add_persistence_argument(p, "--persistence-encryption", default=None, choices=persistence_encryptions,
                   help="optional live session encryption layer")
    add_persistence_argument(p, "--persistence-compression", default=None, choices=dynblk_compression_codecs,
                   help="DynBlk compression codec (non-LUKS DynBlk only; default: none)")
    add_persistence_argument(p, "--persistence-size", type=_nonnegative_int, default=None, metavar="MIB", help="container persistence size in MiB (default: 4000)")
    p.add_argument("--boot-layout", default="auto", choices=["auto", "bios_mbr", "uefi_mbr", "uefi_gpt"])
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_plan)
    p.add_argument("--source", metavar="ISO", help=_("use a separate MiniOS ISO for live installation"))

    p = sub.add_parser("install", help="perform an install")
    p.add_argument("device")
    p.add_argument("--mode", default="live", choices=install_modes,
                   help="install live modules layout or a regular native system")
    p.add_argument("--security-profile", choices=SECURITY_PROFILE_IDS,
                   help="security profile preset (default: convenient for live, balanced for native)")
    p.add_argument("--filesystem", default="ext4")
    p.add_argument("--placement", default="erase_all", choices=["erase_all", "free_space", "alongside_os", "directory"])
    p.add_argument("--data-partuuid", help=_("existing partition for /minios"))
    p.add_argument("--replace-directory", action="store_true", help=_("completely delete and replace an existing /minios"))
    p.add_argument("--alongside-size", type=_nonnegative_int, default=0, help="space to create for MiniOS when resizing, in MiB (default: calculated requirement)")
    p.add_argument("--swap-size", type=_nonnegative_int, default=None, help="native only: swap size in MiB")
    p.add_argument("--boot-layout", default="auto", choices=["auto", "bios_mbr", "uefi_mbr", "uefi_gpt"],
                   help="native boot layout: auto, bios_mbr, uefi_mbr, or uefi_gpt")
    p.add_argument("--boot-menu", default=None,
                   help="live boot menu language code or 'multilang' (default: multilang)")
    p.add_argument("--modules", default="",
                    help="comma-separated .sb modules to install; selecting a higher module includes lower modules")
    add_persistence_argument(p, "--persistence-mode", default=None, choices=persistence_modes,
                    help="create and activate session storage on the installation target")
    add_persistence_argument(p, "--persistence-encryption", default=None, choices=persistence_encryptions,
                   help="optional live session encryption layer")
    add_persistence_argument(p, "--persistence-compression", default=None, choices=dynblk_compression_codecs,
                   help="DynBlk compression codec (non-LUKS DynBlk only; default: none)")
    add_persistence_argument(p, "--persistence-size", type=_nonnegative_int, default=None, metavar="MIB",
                    help="live container persistence size in MiB (default: 4000)")
    add_persistence_argument(p, "--persistence-password-stdin", action="store_true", default=None,
                   help="read the LUKS password and confirmation from two stdin lines")
    p.add_argument("--download-packages", action="store_true",
                   help="native only: download missing packages for standard installation")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", action="store_true",
                   help="confirm destructive install (required unless --dry-run)")
    _add_user_config_arguments(p)
    p.set_defaults(func=cmd_install)
    p.add_argument("--source", metavar="ISO", help=_("use a separate MiniOS ISO for live installation"))
    return parser


def main(argv=None):
    gettext.bindtextdomain("minios-installer", "/usr/share/locale")
    gettext.textdomain("minios-installer")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    compression_codecs = (
        runtime_dynblk_compression_codecs()
        if any(item in ("plan", "install") for item in raw_argv)
        else DYNBLK_COMPRESSION_CODECS
    )
    parser = build_parser(dynblk_compression_codecs=compression_codecs)
    args = parser.parse_args(raw_argv)
    if not getattr(args, "command", None):
        parser.print_help(sys.stderr)
        return 2
    try:
        if getattr(args, "source", None):
            from live_iso import LiveISO
            if args.mode != "live":
                raise ValueError(_("{option} is available only for live installation").format(option="--source"))
            args.live_iso = LiveISO(args.source)
            try:
                args.live_iso.check_target(ensure_safe_target_device(args.device))
                return args.func(args)
            finally:
                args.live_iso.close()
        return args.func(args)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        print(f"minios-deploy: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
