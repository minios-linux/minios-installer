from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import copy_utils
import module_selection


def payload(path, module):
    boot = path / "boot"
    boot.mkdir(parents=True)
    (boot / "vmlinuz-test").touch()
    (boot / "initrfs-test.img").touch()
    (path / module).write_bytes(b"bundle")
    return str(path)


@pytest.mark.parametrize("status", [0, 1, 2])
def test_shared_data_path_status_sets_discovery_policy(tmp_path, monkeypatch, status):
    actual = payload(tmp_path / "memory" / "data" / "from a directory", "00-source.sb")
    default = payload(tmp_path / "memory" / "data" / "minios", "00-other.sb")
    helper = tmp_path / "helper"
    helper.touch()
    monkeypatch.setattr(module_selection, "INITRAMFS_ROOT", str(tmp_path))
    monkeypatch.setattr(module_selection, "LIVE_DATA_HELPER", str(helper))
    monkeypatch.setattr(module_selection, "LIVE_MINIOS_CANDIDATES", (default,))
    read = Mock(return_value=SimpleNamespace(returncode=status, stdout=(actual + "\n").encode()))
    monkeypatch.setattr(module_selection.subprocess, "run", read)
    assert copy_utils.find_minios_source() == {0: actual, 1: default, 2: None}[status]
    assert module_selection.list_live_module_names() == {0: ["00-source.sb"], 1: ["00-other.sb"], 2: []}[status]
    assert read.call_args[0][0] == [str(helper)]
    if status == 0:
        assert module_selection.module_size_bytes("00-source.sb") == 6


@pytest.mark.parametrize("legacy", ["previous", "/custom/nested", "../iso/minios"])
def test_old_initrd_from_log_identifies_actual_tree(tmp_path, monkeypatch, legacy):
    memory = tmp_path / "memory"
    actual = payload((memory / "data" / legacy.lstrip("/")).resolve(), "00-source.sb")
    default = payload(memory / "data" / "minios", "00-other.sb")
    monkeypatch.setattr(module_selection, "LIVE_DATA_HELPER", str(tmp_path / "missing"))
    monkeypatch.setattr(module_selection, "INITRAMFS_ROOT", str(tmp_path))
    monkeypatch.setattr(module_selection, "LIVE_MINIOS_CANDIDATES", (default,))
    monkeypatch.setattr(module_selection, "_initramfs_path_record", Mock(side_effect=[None, legacy, None]))
    assert copy_utils.find_minios_source() == actual


@pytest.mark.parametrize("bad", ["", "relative/minios", "/"])
def test_bad_record_never_chooses_conventional_source(tmp_path, monkeypatch, bad):
    default = payload(tmp_path / "minios", "00-other.sb")
    monkeypatch.setattr(module_selection, "LIVE_DATA_HELPER", str(tmp_path / "missing"))
    monkeypatch.setattr(module_selection, "LIVE_MINIOS_CANDIDATES", (default,))
    monkeypatch.setattr(module_selection, "_initramfs_path_record", Mock(return_value=bad))
    assert copy_utils.find_minios_source() is None


def test_device_record_rejects_symlink_and_multiline(tmp_path, monkeypatch):
    record = tmp_path / "minios-data-path"
    def read():
        return module_selection._initramfs_path_record(str(record), str(tmp_path))
    assert read() is None
    target = tmp_path / "target"
    target.write_text("/booted/custom\n")
    record.symlink_to(target)
    assert read() == ""
    record.unlink()
    record.write_text("/booted/custom\n")
    record.chmod(0o644)

    # Test the content validation as root without requiring pytest to run as root.
    real_fstat = module_selection.os.fstat
    def root_owned(fd):
        info = real_fstat(fd)
        return SimpleNamespace(st_uid=0, st_mode=info.st_mode)
    monkeypatch.setattr(module_selection.os, "fstat", root_owned)

    assert read() == "/booted/custom"
    record.write_text("/first\n/second\n")
    assert read() == ""
    record.write_text("/booted/custom\n")
    record.chmod(0o666)
    assert read() == ""


@pytest.mark.parametrize("state", ["escape", "symlink", "cross-scope", "not-a-dir", "conflict", "legacy-traversal"])
def test_mixed_version_fallback_rejects_invalid_names(tmp_path, monkeypatch, state):
    runtime = tmp_path / "runtime"
    data = runtime / "memory" / "data"
    outside = payload(tmp_path / "escape", "00-source.sb")
    default = payload(data / "minios", "00-other.sb")
    symlink = data / "custom"
    symlink.symlink_to(outside)
    other_scope = runtime / "memory" / "iso"
    other_scope.mkdir()
    (other_scope / "custom").symlink_to(default)
    (data / "file").touch()
    records = {
        "escape": [outside],
        "symlink": [str(symlink)],
        "cross-scope": [str(other_scope / "custom")],
        "not-a-dir": [None, "file", None],
        "conflict": [None, "minios", "custom"],
        "legacy-traversal": [None, "../iso/other", None],
    }
    monkeypatch.setattr(module_selection, "LIVE_DATA_HELPER", str(tmp_path / "missing"))
    monkeypatch.setattr(module_selection, "INITRAMFS_ROOT", str(runtime))
    monkeypatch.setattr(module_selection, "LIVE_MINIOS_CANDIDATES", (default,))
    monkeypatch.setattr(module_selection, "_initramfs_path_record", Mock(side_effect=records[state]))
    assert copy_utils.find_minios_source() is None


def test_mixed_version_fallback_can_find_toram_after_old_mount_disappears(tmp_path, monkeypatch):
    ram = payload(tmp_path / "memory" / "toram", "00-source.sb")
    monkeypatch.setattr(module_selection, "LIVE_DATA_HELPER", str(tmp_path / "missing"))
    monkeypatch.setattr(module_selection, "INITRAMFS_ROOT", str(tmp_path))
    monkeypatch.setattr(module_selection, "_initramfs_path_record", Mock(side_effect=[None, "previous", None]))
    assert copy_utils.find_minios_source() == ram
