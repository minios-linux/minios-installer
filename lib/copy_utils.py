#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MiniOS Installer - Copy Utilities
Utilities for copying MiniOS files and EFI files.

Copyright (C) 2025 MiniOS Linux
Author: crims0n <crims0n@minios.dev>
"""

import os
import hashlib
import shutil
import gettext
import re
from typing import Iterable, Optional, Callable, Dict
from module_selection import is_module_image, list_live_module_names, live_minios_candidates, normalize_selected_modules

# Set up gettext for localization
gettext.bindtextdomain('minios-installer', '/usr/share/locale')
gettext.textdomain('minios-installer')
_ = gettext.gettext


def _single_language_boot_payload(payload: bytes, kind: str) -> bytes:
    """Remove the new menu's language action without decoding legacy fonts."""
    output = []
    grub_depth = 0
    skip_label = False
    skip_help = False
    for line in payload.decode('latin-1').splitlines(True):
        if kind == 'grub':
            if grub_depth:
                grub_depth += line.count('{') - line.count('}')
                continue
            if (re.match(r'^\s*menuentry\s', line) and
                    re.search(r'--id(?:=|\s+)minios-language(?:\s|$)', line)):
                grub_depth = line.count('{') - line.count('}')
                continue
            if re.match(r'^\s*echo\s+\$?"(?:F2|\[F2\])\s', line):
                continue
        elif kind == 'syslinux':
            label = re.match(r'^\s*LABEL\s+(\S+)', line, re.I)
            if label:
                skip_label = label.group(1).lower() == 'minios-language'
            if skip_label or re.match(
                    r'^\s*(?:MENU\s+HIDDENKEY\s+F2\s|F2\s)', line, re.I):
                continue
        elif kind == 'help':
            if line.startswith(('F2 ', '[F2] ')):
                skip_help = True
            if not line.strip() or 'Tab' in line:
                skip_help = False
            if skip_help:
                continue
        if kind in ('syslinux', 'theme'):
            line = re.sub(r'\[F2\][^"\[\r\n]*', '', line)
        output.append(line)
    if grub_depth:
        raise ValueError('Unterminated GRUB language menu entry')
    return ''.join(output).encode('latin-1')


def _make_boot_tree_single_language(directory: str, kind: str) -> None:
    """Adapt the copied tree, including localized hints and F1 help pages."""
    for root, unused_dirs, files in os.walk(directory):
        for name in files:
            payload_kind = None
            if name.endswith('.cfg'):
                payload_kind = kind
            elif name.endswith('.txt'):
                if os.path.basename(root) == 'minios-theme':
                    payload_kind = 'theme'
                elif os.path.basename(root) == 'help' and name.startswith('modes_'):
                    payload_kind = 'help'
            if payload_kind is None:
                continue
            path = os.path.join(root, name)
            with open(path, 'rb') as stream:
                original = stream.read()
            adapted = _single_language_boot_payload(original, payload_kind)
            if adapted != original:
                with open(path, 'wb') as stream:
                    stream.write(adapted)


def _digest_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.digest()


_GRUB_KERNEL = re.compile(rb"(?m)^([ \t]*linux(?:efi|16)?[ \t]+)([^\r\n]*)")
_GRUB_INITRD = re.compile(rb"(?m)^[ \t]*initrd(?:efi|16)?[ \t]+([^\r\n]*)")
_GRUB_KERNEL_SEARCH = re.compile(
    rb"(?m)^([ \t]*)search[ \t]+(?:--set(?:=root)?[ \t]+-f|"
    rb"--file[ \t]+--set=root)[ \t]+/minios/boot/vmlinuz[^ \t\r\n]*[ \t]*(?=\r?$)")
_GRUB_ARGUMENT = re.compile(rb"""[ \t]+((?:"[^"\r\n]*"|'[^'\r\n]*'|[^ \t\r\n"';])+|;)""")
_DYNAMIC_BOOTUUID = (b"$minios_bootuuid_param", b"${minios_bootuuid_param}")
_LIVE_KERNEL_PATH = re.compile(rb"/minios/boot/vmlinuz[A-Za-z0-9._+-]*")
_LIVE_INITRD_PATH = re.compile(rb"/minios/boot/initr(?:d|fs)[A-Za-z0-9._+-]*")


def _replace_live_kernel_location(command, argument, reject_from):
    path = command.split(None, 1)[0] if command.strip() else b""
    if not _LIVE_KERNEL_PATH.fullmatch(path):
        raise RuntimeError(_("The source has unsupported Live kernel or initrd paths."))
    rest = command[len(path):]
    pieces = [path]
    end = 0
    for match in _GRUB_ARGUMENT.finditer(rest):
        if rest[end:match.start()].strip():
            break
        token = match.group(1)
        if token.startswith(b"#"):
            return b"".join(pieces) + argument + rest[end:]
        if token == b";" or token.endswith(b"\\"):
            break
        token = token.strip(b"""'" """)
        if reject_from and token.startswith(b"from="):
            raise RuntimeError(_("The source already specifies a Live data location."))
        if token not in _DYNAMIC_BOOTUUID and not token.startswith((b"from=", b"bootuuid=")):
            pieces.append(match.group(0))
        end = match.end()
    if rest[end:].strip():
        raise RuntimeError(_("The source has unsupported Live kernel arguments."))
    return b"".join(pieces) + argument + rest[end:]


def bind_live_data(root, label="", check_only=False, source=None, directory_uuid=None):
    """Pin initrd data discovery as well as GRUB's kernel/config lookup."""
    if directory_uuid is None:
        if not re.fullmatch(r"MOS[0-9A-F]{8}", label):
            raise ValueError(_("Invalid Live filesystem label."))
        argument = b" from=/dev/disk/by-label/" + label.encode("ascii") + b"/minios"
    else:
        if not re.fullmatch(r"[0-9a-fA-F-]+", directory_uuid):
            raise ValueError(_("Unsupported filesystem UUID."))
        uuid = directory_uuid.encode("ascii")
        argument = b" bootuuid=" + uuid
    found = False
    found_initrd = False
    boot = os.path.join(source or os.path.join(root, "minios"), "boot")
    tree = os.path.join(boot, "grub")

    def has_boot_asset(path):
        file = os.path.join(boot, os.fsdecode(path.rsplit(b"/", 1)[-1]))
        return os.path.dirname(os.path.realpath(file)) == os.path.realpath(boot) and os.path.isfile(file)

    if not os.path.isfile(os.path.join(tree, "grub.cfg")):
        raise RuntimeError(_("The source has no Live GRUB menu."))
    for directory, _dirs, names in os.walk(tree):
        for name in names:
            if not name.endswith(".cfg"):
                continue
            path = os.path.join(directory, name)
            with open(path, "rb") as stream:
                data = stream.read()

            def pin(match):
                prefix, command = match.groups()
                if directory_uuid is not None:
                    pinned = _replace_live_kernel_location(command, argument, reject_from=False)
                    if not has_boot_asset(pinned.split(None, 1)[0]):
                        raise RuntimeError(_("The source has unsupported Live kernel or initrd paths."))
                    return prefix + pinned
                if not command.startswith(b"/minios/boot/vmlinuz"):
                    return match.group(0)
                return prefix + _replace_live_kernel_location(command, argument, reject_from=True)

            if directory_uuid is not None:
                for command in _GRUB_INITRD.findall(data):
                    # Generated menus load one boot initrd. Do not let GRUB
                    # load an external image whose capability was not verified.
                    relative = command.strip().split(b"#", 1)[0].rstrip()
                    if not _LIVE_INITRD_PATH.fullmatch(relative) or not has_boot_asset(relative):
                        raise RuntimeError(_("The source has unsupported Live kernel or initrd paths."))
                    found_initrd = True
                data_pinned = _GRUB_KERNEL_SEARCH.sub(
                    lambda match: match.group(1) + b"search --no-floppy --fs-uuid --set=root " + uuid, data)
                updated, count = _GRUB_KERNEL.subn(pin, data_pinned)
                found |= bool(count)
            else:
                updated = _GRUB_KERNEL.sub(pin, data)
                found |= updated != data
            if not check_only and updated != data:
                with open(path, "wb") as stream:
                    stream.write(updated)
                if _digest_file(path) != hashlib.sha256(updated).digest():
                    raise RuntimeError(_("Live menu verification failed."))
    if not found or directory_uuid is not None and not found_initrd:
        raise RuntimeError(_("No supported Live kernel entries were found."))


def copy_minios_files(src: str, dst: str, progress_cb: Callable, log_cb: Callable,
                       config_override: Optional[str] = None, boot_config_type: str = "multilang",
                       selected_modules: Optional[Iterable[str]] = None,
                       cancel_cb: Optional[Callable[[], bool]] = None,
                       config_hooks: Optional[Dict[str, str]] = None) -> None:
    """
    Copy MiniOS files from src to dst with progress reporting.
    """
    # Calculate total size for progress reporting (never zero — avoids ZeroDivisionError
    # when sources are unreadable or only synthetic entries remain).
    module_names = _module_names_in_source(src)
    selected_module_names = set(normalize_selected_modules(module_names, selected_modules, minios_source=src)) if selected_modules else set(module_names)
    total = max(_calculate_copy_size(src, selected_module_names), 1)
    copied = 0

    entries = []

    # 1) Main tree → minios/
    for root, dirs, files in os.walk(src):
        for fn in files:
            rel = os.path.relpath(os.path.join(root, fn), src)
            if rel.startswith('changes/'):
                continue
            if is_module_image(rel) and fn not in selected_module_names:
                continue
            entries.append((os.path.join('minios', rel), os.path.join(root, fn)))

    # 2) .disk/info (use a private temp to avoid /tmp races)
    import tempfile
    _info_temp = None
    fd, info_src = tempfile.mkstemp(prefix="minios-disk-info-", suffix=".txt")
    os.close(fd)
    _info_temp = info_src
    with open(info_src, 'w', encoding='utf-8') as f:
        f.write('MiniOS')
    entries.append(('.disk/info', info_src))

    # 3) config.conf
    config_dst = 'minios/config.conf'
    if config_override and os.path.exists(config_override):
        entries.append((config_dst, config_override))
    else:
        config_src = '/etc/live/config.conf'
        if os.path.exists(config_src):
            entries.append((config_dst, config_src))

    for name, hook in (config_hooks or {}).items():
        if os.path.isfile(hook):
            entries.append((os.path.join('minios', 'config-hooks', name), hook))

    for rel, path in entries:
        if cancel_cb and cancel_cb():
            log_cb(_("Installation canceled by user."))
            from install_state import InstallCanceled
            raise InstallCanceled(_("Installation canceled by user."))

        dest = os.path.join(dst, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)

        # Report copying start, then perform copy, then log completion
        size = os.path.getsize(path)
        # Calculate progress including this file
        percent = int(18 + (78 * (copied + size) / total))
        progress_cb(percent, _("Copying MiniOS files: ") + rel)
        shutil.copy2(path, dest)
        if _digest_file(path) != _digest_file(dest):
            raise RuntimeError(_("Copied file failed SHA-256 verification: {path}").format(path=rel))
        log_cb(_("Copied file: ") + path)
        copied += size

    # Clean private .disk/info temp if we created one
    if _info_temp and os.path.exists(_info_temp):
        try:
            os.unlink(_info_temp)
        except OSError:
            pass

    # Create required directories
    for sub in ('boot', 'modules', 'changes', 'scripts'):
        p = os.path.join(dst, 'minios', sub)
        os.makedirs(p, exist_ok=True)
        log_cb(_("Created directory: ") + p)

    # Handle GRUB configuration selection
    _process_grub_config(dst, boot_config_type, log_cb)

    # Handle SYSLINUX configuration selection
    _process_syslinux_config(dst, boot_config_type, log_cb)


def copy_efi_files(src: str, dst: str, log_cb: Callable) -> None:
    """
    Copy EFI files from src/boot/EFI → dst/EFI/...
    """
    efi_dir = os.path.join(src, 'boot', 'EFI')
    if not os.path.isdir(efi_dir):
        return

    for root, dirs, files in os.walk(efi_dir):
        for fn in files:
            rel = os.path.relpath(os.path.join(root, fn), efi_dir)
            src_path = os.path.join(root, fn)
            dest_path = os.path.join(dst, 'EFI', rel)
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            shutil.copy2(src_path, dest_path)
            log_cb(_("Copied EFI file: ") + src_path)


def efi_payload_bytes(src: str) -> int:
    """Require a measurable non-empty fallback EFI tree before partitioning."""
    efi_dir = os.path.join(src, "boot", "EFI")
    machine = os.uname().machine.lower()
    fallback_name = {
        "x86_64": "BOOTX64.EFI",
        "amd64": "BOOTX64.EFI",
        "aarch64": "BOOTAA64.EFI",
        "arm64": "BOOTAA64.EFI",
        "i386": "BOOTIA32.EFI",
        "i686": "BOOTIA32.EFI",
    }.get(machine)
    if not fallback_name:
        raise RuntimeError(
            _("EFI fallback payload is not supported for this architecture: {architecture}").format(
                architecture=machine
            )
        )
    fallback = None
    try:
        boot_dir_name = next(name for name in os.listdir(efi_dir) if name.lower() == "boot")
        boot_dir = os.path.join(efi_dir, boot_dir_name)
        loader_name = next(name for name in os.listdir(boot_dir) if name.lower() == fallback_name.lower())
        fallback = os.path.join(boot_dir, loader_name)
    except (OSError, StopIteration):
        pass
    if not fallback or not os.path.isfile(fallback) or os.path.getsize(fallback) <= 0:
        raise RuntimeError(
            _("EFI fallback loader is missing or empty: EFI/BOOT/{loader}").format(loader=fallback_name)
        )
    total = 0
    try:
        for root, _dirs, files in os.walk(efi_dir):
            for name in files:
                size = os.path.getsize(os.path.join(root, name))
                if size <= 0:
                    raise RuntimeError(_("EFI fallback payload contains an empty file."))
                total += size
    except OSError as exc:
        raise RuntimeError(_("EFI fallback payload cannot be measured.")) from exc
    if total <= 0:
        raise RuntimeError(_("EFI fallback payload is absent or empty."))
    return total


def verify_efi_payload(src: str, dst: str) -> None:
    """Every source EFI file must exist at the destination with its full size."""
    efi_dir = os.path.join(src, "boot", "EFI")
    for root, _dirs, files in os.walk(efi_dir):
        for name in files:
            source = os.path.join(root, name)
            target = os.path.join(dst, "EFI", os.path.relpath(source, efi_dir))
            if not os.path.isfile(target) or _digest_file(target) != _digest_file(source):
                raise RuntimeError(_("EFI fallback payload copy verification failed."))


def find_minios_source() -> Optional[str]:
    """Find the booted source tree with the boot assets needed for installation."""
    for candidate in live_minios_candidates():
        try:
            boot_dir = os.path.join(candidate, "boot")
            boot_files = [name for name in os.listdir(boot_dir) if os.path.isfile(os.path.join(boot_dir, name))]
        except OSError:
            continue
        if (any(name.startswith("vmlinuz") for name in boot_files) and
                any(name.startswith(("initrfs", "initrd")) for name in boot_files)):
            return candidate
    return None


def _module_names_in_source(src: str) -> list:
    return list_live_module_names(src)


def live_boot_dir() -> str:
    tree = find_minios_source()
    if not tree:
        raise RuntimeError(_("MiniOS source directory not found."))
    return os.path.join(tree, "boot")


def _calculate_copy_size(src: str, selected_module_names: Optional[set] = None) -> int:
    """
    Calculate total size of files to be copied.
    """
    total = 0
    for root, dirs, files in os.walk(src):
        for fn in files:
            rel = os.path.relpath(os.path.join(root, fn), src)
            if rel.startswith('changes/'):
                continue
            if selected_module_names is not None and is_module_image(rel) and fn not in selected_module_names:
                continue
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except (OSError, IOError):
                pass
    return total


def _remove_live_config_params(content: str) -> str:
    """
    Remove live-config parameters (locales, timezone, keyboard-layouts) from boot config.
    These parameters should be in minios/config.conf instead of boot loader configs
    when installing to disk.
    """
    # Remove locales parameter
    content = re.sub(r'\s+locales=[^\s]+', '', content)
    # Remove timezone parameter
    content = re.sub(r'\s+timezone=[^\s]+', '', content)
    # Remove keyboard-layouts parameter
    content = re.sub(r'\s+keyboard-layouts=[^\s]+', '', content)
    return content


def _remove_live_config_params_bytes(content: bytes) -> bytes:
    """
    Remove live-config parameters from boot config bytes without decoding.
    This preserves original file encodings (e.g. CP866, ISO-8859-1).
    """
    content = re.sub(rb'\s+locales=[^\s]+', b'', content)
    content = re.sub(rb'\s+timezone=[^\s]+', b'', content)
    content = re.sub(rb'\s+keyboard-layouts=[^\s]+', b'', content)
    return content


def _parse_po_file(po_path: str) -> Dict[str, str]:
    """
    Parse a .po file and return a dictionary of msgid -> msgstr mappings.
    """
    translations = {}

    if not os.path.exists(po_path):
        return translations

    try:
        with open(po_path, 'r', encoding='utf-8') as f:
            content = f.read()

        # Find all msgid/msgstr pairs using regex
        pattern = r'msgid\s+"([^"]*(?:\\.[^"]*)*?)"\s*msgstr\s+"([^"]*(?:\\.[^"]*)*?)"'
        matches = re.findall(pattern, content, re.MULTILINE | re.DOTALL)

        for msgid, msgstr in matches:
            if msgid and msgstr:  # Skip empty translations
                # Unescape the strings
                msgid = msgid.replace('\\"', '"').replace('\\n', '\n')
                msgstr = msgstr.replace('\\"', '"').replace('\\n', '\n')
                translations[msgid] = msgstr

    except Exception:
        pass  # Return empty dict on error

    return translations


def _generate_localized_grub_config(grub_dir: str, lang_code: str, grub_cfg_path: str, log_cb: Callable) -> bool:
    """
    Generate a localized GRUB configuration using po files.
    Removes live-config parameters (locales/timezone/keyboard-layouts)
    as they will be in minios/config.conf instead.
    Writes directly to grub.cfg. Returns True if successful.
    """
    # Parse po file for the language
    po_path = os.path.join(grub_dir, 'po', f'{lang_code}.po')
    translations = _parse_po_file(po_path)

    if not translations:
        log_cb(_("Warning: No translations found for {lang}, using English fallback").format(lang=lang_code))
        return False

    # Get template from english config (has the structure we want)
    template_cfg_path = os.path.join(grub_dir, 'grub.template.cfg')
    if not os.path.exists(template_cfg_path):
        log_cb(_("Error: grub.template.cfg template not found"))
        return False

    try:
        with open(template_cfg_path, 'r', encoding='utf-8') as f:
            template_content = f.read()

        # Apply translations to the template
        localized_content = template_content

        # Define the menu entries to translate
        menu_entries = {
            "Start MiniOS": "resume",
            "Start a new session": "newsession",
            "Choose a saved session": "choosesession",
            "Start without saving": "freshstart",
            "Run from RAM": "copyram",
            "Loading kernel and ramdisk...": "loading",
            "MiniOS": "OS"
        }

        # Replace English menu text with localized versions
        for english_text, var_name in menu_entries.items():
            if english_text in translations:
                localized_text = translations[english_text]
                # Replace the menuentry labels
                localized_content = localized_content.replace(f'menuentry "{english_text}"', f'menuentry "{localized_text}"')
                # Replace variable assignments if they exist
                localized_content = re.sub(f'set {var_name}="{re.escape(english_text)}"',
                                         f'set {var_name}="{localized_text}"', localized_content)

        # Set localized theme if available
        theme_path = f'/minios/boot/grub/minios-theme/theme_{lang_code}.txt'
        if os.path.exists(os.path.join(grub_dir, 'minios-theme', f'theme_{lang_code}.txt')):
            # Replace theme setting with localized version
            localized_content = re.sub(
                r'set theme=/minios/boot/grub/minios-theme/theme\.txt',
                f'set theme={theme_path}',
                localized_content
            )
            log_cb(_("Using localized theme: {theme}").format(theme=f'theme_{lang_code}.txt'))
        else:
            log_cb(_("Localized theme not found for {lang}, using default").format(lang=lang_code))

        # Remove live-config parameters (will be in minios/config.conf)
        localized_content = _remove_live_config_params(localized_content)
        # The shared F1 help uses gettext, independently of the static titles.
        localized_content = 'set lang={}\nexport lang\n{}'.format(
            lang_code, localized_content)
        localized_content = _single_language_boot_payload(
            localized_content.encode('utf-8'), 'grub').decode('utf-8')

        # Write localized config directly to grub.cfg
        with open(grub_cfg_path, 'w', encoding='utf-8') as f:
            f.write(localized_content)

        log_cb(_("Generated localized GRUB config for {lang}").format(lang=lang_code))
        return True

    except Exception as e:
        log_cb(_("Error generating localized GRUB config: {error}").format(error=str(e)))
        return False



def _process_syslinux_config(dst: str, config_type: str, log_cb: Callable) -> None:
    """
    Process SYSLINUX boot configuration:
    - For multilang: Keep default syslinux.cfg (multilingual support)
    - For specific language: Use localized config from lang/ directory,
      removing live-config parameters (locales/timezone/keyboard-layouts)
      as they will be in minios/config.conf instead
    """
    boot_dir = os.path.join(dst, 'minios', 'boot')
    syslinux_dir = os.path.join(boot_dir, 'syslinux')
    syslinux_cfg_path = os.path.join(syslinux_dir, 'syslinux.cfg')

    if not os.path.exists(syslinux_dir):
        log_cb(_("SYSLINUX directory not found, skipping SYSLINUX configuration"))
        return

    if config_type == "multilang":
        # Use multilingual configuration if available
        multilang_cfg = os.path.join(syslinux_dir, 'syslinux.multilang.cfg')
        if os.path.exists(multilang_cfg):
            try:
                shutil.copy2(multilang_cfg, syslinux_cfg_path)
                log_cb(_("Using multilingual SYSLINUX menu"))
            except Exception as e:
                log_cb(_("Error copying multilingual SYSLINUX config: ") + str(e))
        else:
            log_cb(_("Using multilingual SYSLINUX menu"))
        return

    # For specific language codes, try to use localized configuration
    lang_dir = os.path.join(syslinux_dir, 'lang')
    if os.path.exists(lang_dir):
        localized_cfg = os.path.join(lang_dir, f"{config_type}.cfg")

        if os.path.exists(localized_cfg):
            # Read, clean, and write localized version preserving original encoding
            try:
                with open(localized_cfg, 'rb') as f:
                    content = f.read()

                # Remove live-config parameters (will be in minios/config.conf)
                content = _remove_live_config_params_bytes(content)

                with open(syslinux_cfg_path, 'wb') as f:
                    f.write(content)

                log_cb(_("Using localized SYSLINUX configuration for: ") + config_type)
            except Exception as e:
                log_cb(_("Error processing localized SYSLINUX config: ") + str(e))
        else:
            # Fallback to English if localized version not found
            english_cfg = os.path.join(lang_dir, "en_US.cfg")
            if os.path.exists(english_cfg):
                try:
                    with open(english_cfg, 'rb') as f:
                        content = f.read()

                    # Remove live-config parameters (will be in minios/config.conf)
                    content = _remove_live_config_params_bytes(content)

                    with open(syslinux_cfg_path, 'wb') as f:
                        f.write(content)

                    log_cb(_("Localized SYSLINUX config not found for ") + config_type + _(", using English"))
                except Exception as e:
                    log_cb(_("Error processing English SYSLINUX config: ") + str(e))
            else:
                log_cb(_("Warning: No localized SYSLINUX configurations found"))
    else:
        log_cb(_("SYSLINUX lang directory not found, keeping default configuration"))

    _make_boot_tree_single_language(syslinux_dir, 'syslinux')


def _process_grub_config(dst: str, config_type: str, log_cb: Callable) -> None:
    """
    Process GRUB boot menu language selection:
    - For multilang: Copy grub.multilang.cfg to grub.cfg
    - For specific language: Generate localized config and copy to grub.cfg
    """
    grub_dir = os.path.join(dst, 'minios', 'boot', 'grub')

    if not os.path.exists(grub_dir):
        log_cb(_("GRUB directory not found, skipping GRUB boot menu configuration"))
        return

    grub_cfg_path = os.path.join(grub_dir, 'grub.cfg')

    if config_type == "multilang":
        # Use multilingual config
        source_cfg_path = os.path.join(grub_dir, 'grub.multilang.cfg')
        config_name = _("multilingual menu")

        if os.path.exists(source_cfg_path):
            shutil.copy2(source_cfg_path, grub_cfg_path)
            log_cb(_("Applied {config} GRUB boot menu from {source}").format(
                config=config_name, source=os.path.basename(source_cfg_path)))
        else:
            log_cb(_("Warning: {config} configuration file not found, keeping original grub.cfg").format(
                config=config_name))

    else:
        # Generate localized config for specific language
        lang_code = config_type
        log_cb(_("Generating localized GRUB menu for language: {lang}").format(lang=lang_code))

        if _generate_localized_grub_config(grub_dir, lang_code, grub_cfg_path, log_cb):
            log_cb(_("Applied {lang} GRUB boot menu").format(lang=lang_code))
        else:
            # Fallback to template if localized generation failed
            log_cb(_("Failed to generate {lang} config, falling back to template").format(lang=lang_code))
            template_cfg_path = os.path.join(grub_dir, 'grub.template.cfg')
            if os.path.exists(template_cfg_path):
                shutil.copy2(template_cfg_path, grub_cfg_path)
                log_cb(_("Applied template GRUB boot menu as fallback"))
            else:
                log_cb(_("Warning: No fallback configuration available, keeping original grub.cfg"))

        _make_boot_tree_single_language(grub_dir, 'grub')
