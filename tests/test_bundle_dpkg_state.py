"""Clean installation sources must materialize status before package preflight."""
import errno
import os
import shutil
import stat
import subprocess

import pytest


@pytest.fixture
def state_tool(tmp_path, monkeypatch):
    import bundle_source
    tool = tmp_path / "minios-dpkg-state"
    tool.touch()
    tool.chmod(0o755)
    monkeypatch.setattr(bundle_source, "DPKG_STATE_TOOL", str(tool))
    return str(tool)


def _record(name, version=1):
    return "Package: {}\nStatus: install ok installed\nVersion: {}\nArchitecture: all\n\n".format(name, version)


def _media(tmp_path, monkeypatch, *images):
    import bundle_source
    source = tmp_path / "minios"
    for name in images:
        image = source / name
        image.parent.mkdir(parents=True, exist_ok=True)
        image.touch()
    monkeypatch.setattr(bundle_source, "live_minios_candidates", lambda: (str(source),))


@pytest.mark.parametrize("mounted", [False, True])
def test_bundle_overlay_composes_only_selected_modules(tmp_path, monkeypatch, mounted, state_tool):
    import bundle_source
    bundles = tmp_path / "bundles"
    core = bundles / "00-core.sb"
    extra = bundles / "03-extra.sb"
    for module in (core, extra):
        (module / "var/lib/dpkg/status.d").mkdir(parents=True)
    _media(tmp_path, monkeypatch, core.name, extra.name)
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])
    monkeypatch.setattr(bundle_source, "_scratch_parent_for_bundles", lambda _base: str(tmp_path))
    walk = os.walk

    def walk_media(path, **kwargs):
        assert path == str(tmp_path / "minios/modules")
        return walk(path, **kwargs)

    monkeypatch.setattr(bundle_source.os, "walk", walk_media)
    commands = []

    def run(command, **_kwargs):
        commands.append(command)
        if command[0] == "mount":
            if not mounted:
                raise subprocess.CalledProcessError(1, command)
            os.makedirs(os.path.join(command[-1], "var/lib/dpkg/status.d"))
        if command[0] == state_tool:
            assert command[1] == "compose"
            assert command[3:] == [str(core)]
            with open(command[2], "w") as output:
                output.write("Package: core\nStatus: install ok installed\n\n")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(bundle_source.subprocess, "run", run)
    with bundle_source.BundleOverlay(str(bundles), selected_modules=["00-core.sb"]) as root:
        assert os.path.isfile(os.path.join(root, "var/lib/dpkg/status"))
    assert not os.path.exists(root)
    assert any(cmd[0] == state_tool for cmd in commands)


def test_format1_custom_aufs_module_materializes_without_scanning_system_layers(tmp_path, monkeypatch, state_tool):
    import bundle_source
    bundles = tmp_path / "bundles"
    core = bundles / "00-core.sb"
    extra = bundles / "50-custom.sb"
    (core / "var/lib/dpkg/status.d").mkdir(parents=True)
    for module, name in ((core, "removed"), (extra, ".wh.removed")):
        (module / "etc").mkdir(parents=True)
        (module / "etc" / name).touch()
    _media(tmp_path, monkeypatch, core.name, "modules/" + extra.name)
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])
    walk = os.walk

    def walk_custom(path, *args, **kwargs):
        # Python 3.6 calls os.walk recursively through the public name.
        allowed = (str(extra), str(tmp_path / "minios/modules"))
        assert any(os.path.commonpath((path, parent)) == parent for parent in allowed)
        return walk(path, *args, **kwargs)

    def run(command, **_kwargs):
        assert command[0] == state_tool
        with open(command[2], "w") as status:
            status.write(_record("core"))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(bundle_source.os, "walk", walk_custom)
    monkeypatch.setattr(bundle_source.subprocess, "run", run)
    with bundle_source.BundleOverlay(str(bundles)) as root:
        assert os.listdir(os.path.join(root, "etc")) == []


@pytest.mark.skipif(os.geteuid() != 0, reason="preserving a foreign uid/gid requires root")
def test_legacy_copy_preserves_foreign_ownership_and_mode_bits(tmp_path, monkeypatch):
    import bundle_source
    bundles = tmp_path / "bundles"
    core = bundles / "00-core.sb"
    db = core / "var/lib/dpkg"
    db.mkdir(parents=True)
    (db / "status").write_text(_record("core"))
    directory = core / "opt/shared"
    directory.mkdir(parents=True)
    program = directory / "program"
    program.write_text("test program\n")
    link = directory / "link"
    link.symlink_to(program.name)
    metadata = (
        (directory, 1234, 2345, 0o2755),
        (program, 1234, 2345, 0o6755),
        (link, 2345, 1234, None),
    )
    for path, uid, gid, mode in metadata:
        try:
            os.chown(str(path), uid, gid, follow_symlinks=False)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.EPERM):
                raise
            pytest.skip("test environment cannot assign non-root owners")
        if mode is not None:
            path.chmod(mode)
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])

    def run(command, **_kwargs):
        assert command[0] == "mount"
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(bundle_source.subprocess, "run", run)
    with bundle_source.BundleOverlay(str(bundles)) as root:
        for path, uid, gid, mode in metadata:
            dest = os.path.join(root, str(path.relative_to(core)))
            copied = os.lstat(dest)
            assert (copied.st_uid, copied.st_gid) == (uid, gid)
            if mode is None:
                assert os.readlink(dest) == program.name
            else:
                assert stat.S_IMODE(copied.st_mode) == mode


@pytest.mark.parametrize("mounted", [False, True])
def test_legacy_bundle_overlay_uses_selected_snapshot_and_keeps_dpkg_info(tmp_path, monkeypatch, mounted):
    import bundle_source

    bundles = tmp_path / "bundles"
    core = bundles / "00-core.sb"
    desktop = bundles / "03-desktop.sb"
    extra = bundles / "04-extra.sb"
    core_db = core / "var/lib/dpkg"
    desktop_db = desktop / "var/lib/dpkg"
    (core_db / "info").mkdir(parents=True)
    (desktop_db / "info").mkdir(parents=True)
    (extra / "var/lib/dpkg/status.d").mkdir(parents=True)
    live_db = tmp_path / "changes/var/lib/dpkg"
    live_db.mkdir(parents=True)
    (live_db / "status").write_text("runtime state")
    (core_db / "status").write_text(_record("base-files"))
    snapshot = (_record("base-files") + _record("desktop")).encode("ascii")
    (desktop_db / "status").write_bytes(snapshot)
    (core_db / "info/base-files.list").write_text("/etc/os-release\n")
    (desktop_db / "info/desktop.list").write_text("/usr/bin/desktop\n")
    _media(tmp_path, monkeypatch, core.name, desktop.name)
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])
    monkeypatch.setattr(bundle_source, "DPKG_STATE_TOOL", str(tmp_path / "absent"))
    commands = []

    def run(command, **_kwargs):
        commands.append(command[0])
        if command[0] == "mount":
            if not mounted:
                raise subprocess.CalledProcessError(1, command)
            assert "lowerdir={}:{},".format(desktop, core) in command[-2]
            database = os.path.join(command[-1], "var/lib/dpkg")
            shutil.copytree(str(core_db), database)
            shutil.copyfile(str(desktop_db / "status"), os.path.join(database, "status"))
            shutil.copyfile(str(desktop_db / "info/desktop.list"), os.path.join(database, "info/desktop.list"))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(bundle_source.subprocess, "run", run)
    with bundle_source.BundleOverlay(str(bundles), selected_modules=[desktop.name]) as root:
        database = os.path.join(root, "var/lib/dpkg")
        with open(os.path.join(database, "status"), "rb") as status:
            assert status.read() == snapshot
        assert sorted(os.listdir(os.path.join(database, "info"))) == ["base-files.list", "desktop.list"]
    assert commands == (["mount", "umount"] if mounted else ["mount"])
    assert not os.path.exists(root)
    assert (live_db / "status").read_text() == "runtime state"


def test_invalid_fragmented_package_state_cleans_install_source(tmp_path, monkeypatch, state_tool):
    import bundle_source
    core = tmp_path / "bundles/00-core.sb/var/lib/dpkg"
    (core / "status.d").mkdir(parents=True)
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])
    monkeypatch.setattr(bundle_source, "_scratch_parent_for_bundles", lambda _base: str(tmp_path))

    def run(command, **_kwargs):
        if command[0] in ("mount", state_tool):
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(bundle_source.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        with bundle_source.BundleOverlay(str(tmp_path / "bundles")):
            pytest.fail("invalid source reached the installer")
    assert not list(tmp_path.glob("minios-native-overlay-*"))


@pytest.mark.parametrize("invalid", ["mixed", "symlink", "parent-symlink", "bundle-symlink"])
def test_invalid_legacy_package_state_cleans_install_source(tmp_path, monkeypatch, invalid):
    import bundle_source
    bundles = tmp_path / "bundles"
    core = bundles / "00-core.sb/var/lib/dpkg"
    core.mkdir(parents=True)
    if invalid == "mixed":
        (core / "status").write_text("Package: base-files\n")
        (bundles / "03-desktop.sb/var/lib/dpkg/status.d").mkdir(parents=True)
    elif invalid == "symlink":
        (core / "status").symlink_to(tmp_path / "host-status")
        (tmp_path / "host-status").write_text("Package: host\n")
    elif invalid == "parent-symlink":
        core.rmdir()
        core.symlink_to(tmp_path, target_is_directory=True)
    else:
        (bundles / "04-extra.sb").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])
    monkeypatch.setattr(bundle_source, "_scratch_parent_for_bundles", lambda _base: str(tmp_path))

    def run(command, **_kwargs):
        pytest.fail("invalid package state reached mount or compose")

    monkeypatch.setattr(bundle_source.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="mix monolithic|No regular dpkg status|Invalid dpkg database|Bundle path"):
        with bundle_source.BundleOverlay(str(bundles)):
            pytest.fail("invalid source reached the installer")
    assert not list(tmp_path.glob("minios-native-overlay-*"))


def test_fragmented_source_requires_state_tool_before_mount(tmp_path, monkeypatch):
    import bundle_source
    (tmp_path / "bundles/00-core.sb/var/lib/dpkg/status.d").mkdir(parents=True)
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])
    monkeypatch.setattr(bundle_source, "DPKG_STATE_TOOL", str(tmp_path / "absent"))
    monkeypatch.setattr(bundle_source.subprocess, "run", lambda *_args, **_kwargs: pytest.fail("unexpected mount"))

    with pytest.raises(RuntimeError, match="requires the minios-dpkg-state package"):
        with bundle_source.BundleOverlay(str(tmp_path / "bundles")):
            pytest.fail("native installation accepted absent converter")


@pytest.mark.parametrize("location", ["04-desktop.sb", "modules/extras/04-desktop.sb", None])
def test_non_cumulative_legacy_snapshots_are_rejected(tmp_path, monkeypatch, location):
    import bundle_source
    bundles = tmp_path / "bundles"
    for name, package in (("00-core.sb", "core"), ("03-tools.sb", "tools"), ("04-desktop.sb", "desktop")):
        db = bundles / name / "var/lib/dpkg"
        (db / "info").mkdir(parents=True)
        (db / "status").write_text(_record("core") + (_record(package) if package != "core" else ""))
        (db / "info" / (package + ".list")).touch()
    images = ["00-core.sb", "03-tools.sb"] + ([location] if location else [])
    _media(tmp_path, monkeypatch, *images)
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])

    def run(command, **_kwargs):
        assert location is not None
        assert command[0] == "mount"
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(bundle_source.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="independent or unidentified modules|Cannot verify removal of tools"):
        with bundle_source.BundleOverlay(str(bundles)):
            pytest.fail("non-cumulative snapshots reached the installer")


@pytest.mark.parametrize("problem", [None, "no-payload", "no-info", "wrong-version", "unselected",
                                     "no-whiteout", "missing-inherited-list", "orphan-payload"])
@pytest.mark.parametrize("keep_conffile_state", [False, True])
def test_legacy_extra_snapshot_requires_evidence_from_selected_layers(tmp_path, monkeypatch, problem,
                                                                    keep_conffile_state):
    import bundle_source

    bundles = tmp_path / "bundles"
    core, kernel, desktop, extra = (bundles / name for name in
                                    ("00-core.sb", "01-kernel.sb", "04-desktop.sb", "00-extra.sb"))
    core_db, desktop_db, extra_db = (layer / "var/lib/dpkg" for layer in (core, desktop, extra))
    for db in (core_db, desktop_db, extra_db):
        (db / "info").mkdir(parents=True)
    kernel.mkdir()
    (kernel / "kernel").touch()
    for layer, package in ((core, "obsolete"), (core, "base"), (desktop, "desktop"), (extra, "extra")):
        db = layer / "var/lib/dpkg"
        payload = layer / "usr/bin" / package
        payload.parent.mkdir(parents=True, exist_ok=True)
        payload.write_text(package)
        (db / "info" / (package + ".list")).write_text("/.\n/usr\n/usr/bin\n/usr/bin/" + package + "\n")

    base = _record("base")
    obsolete = _record("obsolete")
    (core_db / "status").write_text(base + obsolete)
    (desktop_db / "status").write_text(base + obsolete + _record("desktop"))
    held = base.replace("install ok", "hold ok").rstrip() + "\nDescription: preserved\n more metadata\n\n"
    snapshot = held + _record("extra")
    if problem == "wrong-version":
        snapshot = snapshot.replace("Version: 1", "Version: 2", 1)
    if problem == "unselected":
        snapshot += _record("desktop")
    if keep_conffile_state:
        snapshot += obsolete.replace("install ok installed", "deinstall ok config-files")
    if problem != "no-whiteout" and keep_conffile_state:
        # dpkg retains a (possibly empty) list for packages in config-files.
        (extra_db / "info/obsolete.list").touch()
    elif problem != "no-whiteout":
        (extra_db / "info/.wh.obsolete.list").touch()
    if problem != "orphan-payload":
        (extra / "usr/bin/.wh.obsolete").touch()
    if problem == "no-payload":
        (extra / "usr/bin/extra").unlink()
    elif problem == "no-info":
        (extra_db / "info/extra.list").unlink()
    elif problem == "missing-inherited-list":
        (extra_db / "info/.wh.base.list").touch()
    (extra_db / "status").write_text(snapshot)
    (extra_db / "info/extra.postinst").write_text("#!/bin/sh\n")

    _media(tmp_path, monkeypatch, core.name, kernel.name, desktop.name, "modules/" + extra.name)
    # Use the normal inventory for ordering and selection, and AUFS whiteouts
    # to exercise the copy fallback without a host mount.
    monkeypatch.setattr("module_selection.live_minios_candidates", bundle_source.live_minios_candidates)
    monkeypatch.setattr(bundle_source, "DPKG_STATE_TOOL", str(tmp_path / "absent"))
    monkeypatch.setattr(bundle_source, "_requires_copy", lambda _bundles: True)
    monkeypatch.setattr(bundle_source.subprocess, "run",
                        lambda *_args, **_kwargs: pytest.fail("unexpected mount or converter"))
    source = bundle_source.BundleOverlay(str(bundles), selected_modules=[extra.name])
    if problem:
        with pytest.raises(RuntimeError, match="Cannot verify|does not match"):
            with source:
                pytest.fail("incompatible status reached the installer")
        assert not source.scratch_dir
        return

    with source as root:
        db = os.path.join(root, "var/lib/dpkg")
        with open(os.path.join(db, "status")) as status:
            assert status.read() == snapshot
        expected_info = ["base.list", "extra.list", "extra.postinst"]
        if keep_conffile_state:
            expected_info.append("obsolete.list")
        assert sorted(os.listdir(os.path.join(db, "info"))) == expected_info
        assert sorted(os.listdir(os.path.join(root, "usr/bin"))) == ["base", "extra"]
        assert os.path.isfile(os.path.join(root, "kernel"))


@pytest.mark.parametrize("foreign_payload", ["complete", "missing", "partial", "shared-only", "masked"])
def test_legacy_extra_multiarch_requires_its_own_payload(tmp_path, monkeypatch, foreign_payload):
    import bundle_source

    bundles = tmp_path / "bundles"
    core, extra = bundles / "00-core.sb", bundles / "06-libs.sb"
    for module, arch, triplet in ((core, "amd64", "x86_64-linux-gnu"), (extra, "i386", "i386-linux-gnu")):
        db = module / "var/lib/dpkg"
        (db / "info").mkdir(parents=True)
        copyright_path = "/usr/share/doc/libzstd1/copyright"
        library_path = "/usr/lib/" + triplet + "/libzstd.so.1"
        library_target = library_path + ".5"
        paths = ["/.", "/usr", "/usr/share", "/usr/share/doc", "/usr/share/doc/libzstd1", copyright_path]
        if arch == "amd64" or foreign_payload != "shared-only":
            paths.extend(["/usr/lib", os.path.dirname(library_path), library_path, library_target])
        (db / "info" / ("libzstd1:" + arch + ".list")).write_text("\n".join(paths) + "\n")
        for path in (copyright_path, library_target):
            payload = module / path.lstrip("/")
            if arch == "amd64" or path == copyright_path or foreign_payload in ("complete", "masked"):
                payload.parent.mkdir(parents=True, exist_ok=True)
                payload.write_text(path)
        if arch == "amd64" or foreign_payload in ("complete", "partial", "masked"):
            path = module / library_path.lstrip("/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(os.path.basename(library_target))

        record = _record("libzstd1").replace("Architecture: all\n", "Architecture: " + arch + "\nMulti-Arch: same\n")
        if module == extra:
            record = (core / "var/lib/dpkg/status").read_text() + record
        (db / "status").write_text(record)

    images = [core.name, "modules/" + extra.name]
    selection = [extra.name]
    if foreign_payload == "masked":
        mask = bundles / "07-mask.sb"
        removed = mask / "usr/lib/i386-linux-gnu/.wh.libzstd.so.1.5"
        removed.parent.mkdir(parents=True)
        removed.touch()
        images.append("modules/" + mask.name)
        selection.append(mask.name)
    _media(tmp_path, monkeypatch, *images)
    monkeypatch.setattr("module_selection.live_minios_candidates", bundle_source.live_minios_candidates)
    monkeypatch.setattr(bundle_source, "_requires_copy", lambda _bundles: True)
    monkeypatch.setattr(bundle_source.subprocess, "run",
                        lambda *_args, **_kwargs: pytest.fail("unexpected mount or converter"))
    source = bundle_source.BundleOverlay(str(bundles), selected_modules=selection)
    if foreign_payload != "complete":
        with pytest.raises(RuntimeError, match="Cannot verify package files for libzstd1:i386"):
            with source:
                pytest.fail("unproven foreign-architecture status reached the installer")
        return

    with source as root:
        assert os.path.isfile(os.path.join(root, "usr/lib/i386-linux-gnu/libzstd.so.1"))


@pytest.mark.parametrize("retention", ["shared", "transferred", "conffile", "unproven-transfer", "bogus-conffile"])
def test_legacy_extra_requires_evidence_for_retained_paths_after_removal(tmp_path, monkeypatch, retention):
    import bundle_source

    bundles = tmp_path / "bundles"
    core, extra = bundles / "00-core.sb", bundles / "06-extra.sb"
    core_db, extra_db = (module / "var/lib/dpkg" for module in (core, extra))
    for db in (core_db, extra_db):
        (db / "info").mkdir(parents=True)
    base = _record("base")
    obsolete = _record("obsolete")
    retained = "/etc/obsolete.conf" if retention == "conffile" else "/usr/bin/obsolete"
    payload = core / retained.lstrip("/")
    payload.parent.mkdir(parents=True)
    payload.write_text("retained")
    # A shared file can be listed under a different name for the same
    # merged-/usr path.
    base_paths = "/usr/bin/base\n"
    if retention == "shared":
        (core / "bin").symlink_to("/usr/bin")
        base_paths += "/bin/obsolete\n"
    (core_db / "info/base.list").write_text(base_paths)
    (core_db / "info/obsolete.list").write_text(retained + "\n")
    if retention == "conffile":
        obsolete = obsolete.rstrip() + "\nConffiles:\n " + retained + " " + "1" * 32 + "\n\n"
    (core_db / "status").write_text(base + obsolete)

    snapshot = base
    if retention in ("conffile", "bogus-conffile"):
        snapshot += obsolete.replace("install ok installed", "deinstall ok config-files")
        if retention == "bogus-conffile":
            snapshot = snapshot.rstrip() + "\nConffiles:\n " + retained + " " + "1" * 32 + "\n\n"
        (extra_db / "info/obsolete.list").write_text(retained + "\n")
    else:
        (extra_db / "info/.wh.obsolete.list").touch()
    if retention in ("transferred", "unproven-transfer"):
        snapshot += _record("adopter")
        (extra_db / "info/adopter.list").write_text(
            "/usr/bin/adopter\n" + retained + "\n/usr/share/man/man1/adopter.1.gz\n")
        (extra / "usr/bin").mkdir(parents=True)
        (extra / "usr/bin/adopter").write_text("new executable")
        if retention == "transferred":
            (extra / retained.lstrip("/")).write_text("transferred payload")
    (extra_db / "status").write_text(snapshot)

    _media(tmp_path, monkeypatch, core.name, "modules/" + extra.name)
    monkeypatch.setattr("module_selection.live_minios_candidates", bundle_source.live_minios_candidates)
    monkeypatch.setattr(bundle_source, "_requires_copy", lambda _bundles: True)
    monkeypatch.setattr(bundle_source.subprocess, "run",
                        lambda *_args, **_kwargs: pytest.fail("unexpected mount or converter"))
    source = bundle_source.BundleOverlay(str(bundles), selected_modules=[extra.name])
    if retention in ("unproven-transfer", "bogus-conffile"):
        with pytest.raises(RuntimeError, match="Cannot verify"):
            with source:
                pytest.fail("unproven retained payload reached the installer")
        return

    with source as root:
        assert os.path.isfile(os.path.join(root, retained.lstrip("/")))


@pytest.mark.parametrize("upgrade", [False, True])
@pytest.mark.parametrize("missing", [None, "usr/bin/xterm", "usr/share/applications/uxterm.desktop"])
def test_legacy_extra_accepts_lxqt_pruning_only_for_xterm_launcher(tmp_path, monkeypatch, upgrade, missing):
    import bundle_source

    bundles = tmp_path / "bundles"
    core, extra = bundles / "00-core.sb", bundles / "05-lxqt-apps.sb"
    core_db, extra_db = (module / "var/lib/dpkg" for module in (core, extra))
    for db in (core_db, extra_db):
        (db / "info").mkdir(parents=True)
    launcher = "usr/share/applications/xterm.desktop"
    paths = ("usr/bin/xterm", "usr/bin/uxterm", launcher, "usr/share/applications/uxterm.desktop")
    file_list = "".join("/" + path + "\n" for path in paths)
    base = _record("base")
    base_file = core / "etc/os-release"
    base_file.parent.mkdir()
    base_file.write_text("ID=debian\n")
    (core_db / "info/base.list").write_text("/etc/os-release\n")
    (core_db / "status").write_text(base + (_record("xterm") if upgrade else ""))
    if upgrade:
        (core_db / "info/xterm.list").write_text(file_list)
        for path in paths:
            payload = core / path
            payload.parent.mkdir(parents=True, exist_ok=True)
            payload.write_text("before upgrade")
    snapshot = base + _record("xterm", 2 if upgrade else 1)
    (extra_db / "status").write_text(snapshot)
    (extra_db / "info/xterm.list").write_text(file_list)
    for path in paths:
        payload = extra / path
        payload.parent.mkdir(parents=True, exist_ok=True)
        if path not in (launcher, missing):
            payload.write_text("selected xterm payload")
        elif upgrade:
            payload.with_name(".wh." + payload.name).touch()

    _media(tmp_path, monkeypatch, core.name, "modules/" + extra.name)
    monkeypatch.setattr("module_selection.live_minios_candidates", bundle_source.live_minios_candidates)
    monkeypatch.setattr(bundle_source, "_requires_copy", lambda _bundles: True)
    monkeypatch.setattr(bundle_source.subprocess, "run",
                        lambda *_args, **_kwargs: pytest.fail("unexpected mount or converter"))
    source = bundle_source.BundleOverlay(str(bundles), selected_modules=[extra.name])
    if missing:
        with pytest.raises(RuntimeError, match="Cannot verify package files for xterm"):
            with source:
                pytest.fail("a missing required xterm file reached the installer")
        return
    with source as root:
        assert not os.path.exists(os.path.join(root, launcher))
        with open(os.path.join(root, "usr/bin/xterm")) as payload:
            assert payload.read() == "selected xterm payload"
        with open(os.path.join(root, "var/lib/dpkg/status")) as status:
            assert status.read() == snapshot


@pytest.mark.parametrize("whiteout", ["aufs", "xattr"])
def test_legacy_snapshot_can_remove_packages_and_honor_whiteouts(tmp_path, monkeypatch, whiteout):
    import bundle_source
    bundles = tmp_path / "bundles"
    lower = bundles / "00-core.sb/var/lib/dpkg"
    upper = bundles / "04-desktop.sb/var/lib/dpkg"
    for db in (lower, upper):
        (db / "info").mkdir(parents=True)
    (lower / "status").write_text(_record("core") + _record("removed"))
    (lower / "info/core.list").touch()
    (lower / "info/removed.list").touch()
    middle = bundles / "03-tools.sb/var/lib/dpkg"
    middle.mkdir(parents=True)
    (middle / "status").write_bytes((lower / "status").read_bytes())
    (upper / "status").write_text(_record("core") + _record("desktop"))
    (upper / "info/desktop.list").touch()
    if whiteout == "aufs":
        (upper / "info/.wh.removed.list").touch()
    else:
        marker = upper / "info/removed.list"
        marker.touch()
        try:
            os.setxattr(str(marker), "user.overlay.whiteout", b"y")
            os.setxattr(str(marker.parent), "user.overlay.opaque", b"x")
        except OSError as exc:
            if exc.errno not in (errno.ENOTSUP, errno.EPERM):
                raise
            pytest.skip("test filesystem does not support user xattrs")

    _media(tmp_path, monkeypatch, "00-core.sb", "03-tools.sb", "04-desktop.sb")
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])
    monkeypatch.setattr(bundle_source.subprocess, "run",
                        lambda *_args, **_kwargs: pytest.fail("whiteouts reached the host overlay"))
    with bundle_source.BundleOverlay(str(bundles)) as root:
        db = os.path.join(root, "var/lib/dpkg")
        with open(os.path.join(db, "status")) as status:
            assert status.read() == _record("core") + _record("desktop")
        assert sorted(os.listdir(os.path.join(db, "info"))) == ["core.list", "desktop.list"]


@pytest.mark.parametrize("updated_files", [False, True])
def test_legacy_snapshot_version_change_requires_package_files(tmp_path, monkeypatch, updated_files):
    import bundle_source
    bundles = tmp_path / "bundles"
    for name, version in (("00-core.sb", 2), ("04-desktop.sb", 1)):
        db = bundles / name / "var/lib/dpkg"
        (db / "info").mkdir(parents=True)
        (db / "status").write_text(_record("core", version))
        if version == 2 or updated_files:
            (db / "info/core.list").write_text("/etc/core-version-{}\n".format(version))
    _media(tmp_path, monkeypatch, "00-core.sb", "04-desktop.sb")
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])

    def run(command, **_kwargs):
        assert command[0] == "mount"
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(bundle_source.subprocess, "run", run)
    source = bundle_source.BundleOverlay(str(bundles))
    if updated_files:
        with source as root:
            with open(os.path.join(root, "var/lib/dpkg/info/core.list")) as package_list:
                assert package_list.read() == "/etc/core-version-1\n"
    else:
        with pytest.raises(RuntimeError, match="Cannot verify the selected version of core"):
            with source:
                pytest.fail("unproven version change reached the installer")
