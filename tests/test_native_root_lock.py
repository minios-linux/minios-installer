# -*- coding: utf-8 -*-
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import sys
import os
import tempfile
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))

from install_state import InstallState, UserConfig  # noqa: E402
from native_deploy import _apply_native_settings, _cleanup_native_live_packages, _collect_live_allowuser_groups, _generate_ssh_host_keys, _generate_ssl_snakeoil_cert, _target_service_action  # noqa: E402


def _run_apply(user_config):
    calls = []

    def fake_chroot(target, args, log_cb, dry_run=False, check=True, input_text=None):
        calls.append(list(args))

    state = InstallState(install_mode="native")
    state.user_config = user_config
    logs = []
    with patch("native_deploy._chroot", side_effect=fake_chroot), patch(
        "native_deploy.hash_system_password", return_value="$6$hash"
    ), patch("native_deploy._write_text"), patch("native_deploy._replace_hosts_hostname"), patch(
        "native_deploy._target_user_exists", return_value=False
    ), patch("native_deploy._target_groups", return_value={"sudo", "audio", "video"}), patch(
        "native_deploy._target_service_action"
    ) as svc:
        _apply_native_settings("/target", state, logs.append, dry_run=False)
    return calls, logs, svc


def test_native_backend_is_blocked_before_disk_access_without_contracts():
    import native_deploy

    state = InstallState(install_mode="native", target_device="/dev/sda")
    with patch("native_deploy.native_install_supported", return_value=False):
        with pytest.raises(RuntimeError, match="not supported by this live image"):
            native_deploy.run_native_install(state, lambda *_args: None, lambda *_args: None)


def test_native_locks_root_when_no_root_password():
    calls, logs, _svc = _run_apply(UserConfig(username="alice", password="secret", hostname="pc"))
    joined = [" ".join(c) for c in calls]
    assert any(j == "useradd -m -s /bin/bash -G sudo,audio,video alice" for j in joined), joined
    assert not any(j.startswith("usermod -l ") for j in joined), joined
    assert any(j == "usermod -L root" for j in joined), joined
    assert any(j == "usermod -p * root" for j in joined), joined
    assert any("Locking root" in line for line in logs)


def test_native_startx_keeps_selected_account_after_live_cleanup(tmp_path):
    target = str(tmp_path)
    _write(os.path.join(target, "usr/bin/start-xorg.sh"))
    _write(os.path.join(target, "usr/lib/systemd/system/xorg.service"))
    state = InstallState(install_mode="native")
    state.user_config = UserConfig(username="alice")
    with patch("native_deploy._target_user_exists", return_value=True), patch("native_deploy._chroot"):
        _apply_native_settings(target, state, lambda _: None)
        _cleanup_native_live_packages(target, lambda _: None)
    assert (tmp_path / "etc/live/config.conf.d/99-native-xorg.conf").read_text() == "LIVE_USERNAME=alice\n"
    unit = (tmp_path / "etc/systemd/system/xorg.service.d/native-session.conf").read_text().splitlines()
    assert "User=alice" in unit and "PAMName=login" in unit
    assert "ExecStartPre=+/bin/chvt 7" in unit
    assert any(line.startswith("ExecStart=/usr/bin/startx ") for line in unit)


def test_native_sets_root_password_when_provided():
    calls, logs, _svc = _run_apply(
        UserConfig(username="alice", password="secret", root_password="toor", hostname="pc")
    )
    joined = [" ".join(c) for c in calls]
    assert not any("-L" in j and "root" in j for j in joined), joined
    assert any(j == "usermod -p $6$hash root" for j in joined), joined


def test_native_uses_existing_selected_user_without_renaming_live():
    calls = []

    def fake_chroot(target, args, log_cb, dry_run=False, check=True, input_text=None):
        calls.append(list(args))

    state = InstallState(install_mode="native")
    state.user_config = UserConfig(username="alice", password="secret")
    logs = []
    with patch("native_deploy._chroot", side_effect=fake_chroot), patch(
        "native_deploy.hash_system_password", return_value="$6$hash"
    ), patch("native_deploy._target_user_exists", return_value=True):
        _apply_native_settings("/target", state, logs.append, dry_run=False)
    joined = [" ".join(c) for c in calls]
    assert not any(j.startswith("useradd ") for j in joined), joined
    assert not any(j.startswith("usermod -l ") for j in joined), joined
    assert any("Using existing user account: alice" in line for line in logs)


def test_native_prefers_user_setup_for_user_creation():
    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "usr/lib/user-setup/user-setup-apply"))
        _write(os.path.join(target, "etc/passwd"), "root:x:0:0:root:/root:/bin/bash\n")
        _write(os.path.join(target, "etc/group"), "sudo:x:27:\naudio:x:29:\ndocker:x:999:\n")
        calls = []

        def fake_chroot_returncode(target_path, args, log_cb, dry_run=False, input_text=None):
            calls.append((list(args), input_text))
            return 0

        state = InstallState(install_mode="native", security_profile="strict")
        state.user_config = UserConfig(username="alice", full_name="Alice", user_default_groups="sudo,docker,audio")
        with patch("native_deploy._chroot_returncode", side_effect=fake_chroot_returncode), patch("native_deploy._chroot") as chroot:
            _apply_native_settings(target, state, lambda line: None, dry_run=False)

        assert calls[0][0] == ["debconf-set-selections"]
        assert "passwd/username string alice" in calls[0][1]
        assert "passwd/user-fullname string Alice" in calls[0][1]
        assert "passwd/user-default-groups string sudo audio" in calls[0][1]
        assert calls[1][0] == ["/usr/lib/user-setup/user-setup-apply"]
        joined = [" ".join(call[0][1]) for call in chroot.call_args_list]
        assert not any(j.startswith("useradd ") for j in joined), joined


def test_native_falls_back_to_useradd_when_user_setup_fails():
    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "usr/lib/user-setup/user-setup-apply"))
        _write(os.path.join(target, "etc/passwd"), "root:x:0:0:root:/root:/bin/bash\n")
        _write(os.path.join(target, "etc/group"), "sudo:x:27:\n")
        calls = []

        def fake_chroot(target_path, args, log_cb, dry_run=False, check=True, input_text=None):
            calls.append(list(args))

        state = InstallState(install_mode="native")
        state.user_config = UserConfig(username="alice")
        with patch("native_deploy._chroot_returncode", return_value=1), patch("native_deploy._chroot", side_effect=fake_chroot):
            _apply_native_settings(target, state, lambda line: None, dry_run=False)

        joined = [" ".join(c) for c in calls]
        assert any(j == "useradd -m -s /bin/bash -G sudo alice" for j in joined), joined


def test_native_uses_user_created_by_partial_user_setup_failure():
    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "usr/lib/user-setup/user-setup-apply"))
        passwd_path = os.path.join(target, "etc/passwd")
        _write(passwd_path, "root:x:0:0:root:/root:/bin/bash\n")
        _write(os.path.join(target, "etc/group"), "sudo:x:27:\n")
        calls = []

        def fake_chroot_returncode(target_path, args, log_cb, dry_run=False, input_text=None):
            calls.append(list(args))
            if args == ["/usr/lib/user-setup/user-setup-apply"]:
                with open(passwd_path, "a", encoding="utf-8") as fh:
                    fh.write("alice:x:1000:1000:Alice:/home/alice:/bin/bash\n")
                return 1
            return 0

        def fake_chroot(target_path, args, log_cb, dry_run=False, check=True, input_text=None):
            calls.append(list(args))

        logs = []
        state = InstallState(install_mode="native")
        state.user_config = UserConfig(username="alice")
        with patch("native_deploy._chroot_returncode", side_effect=fake_chroot_returncode), patch("native_deploy._chroot", side_effect=fake_chroot):
            _apply_native_settings(target, state, logs.append, dry_run=False)

        joined = [" ".join(c) for c in calls]
        assert not any(j.startswith("useradd ") for j in joined), joined
        assert any("reported failure after creating alice" in line for line in logs)


def _write(path, content=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


def test_native_locale_is_generated_and_persisted_for_target():
    import native_deploy

    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "etc/locale.gen"), "# ru_RU.UTF-8 UTF-8\n# en_US.UTF-8 UTF-8\n")
        _write(os.path.join(target, "usr/sbin/locale-gen"))
        _write(os.path.join(target, "usr/sbin/update-locale"))
        calls = []

        def fake_chroot_returncode(target_path, args, log_cb, dry_run=False, input_text=None):
            calls.append(list(args))
            return 0

        with patch("native_deploy._chroot_returncode", side_effect=fake_chroot_returncode):
            native_deploy._apply_native_locale(target, "ru_RU.UTF-8,en_US.UTF-8", lambda line: None, dry_run=False)

        with open(os.path.join(target, "etc/default/locale"), "r", encoding="utf-8") as fh:
            assert fh.read() == "LANG=ru_RU.UTF-8\nLANGUAGE=ru:en\n"
        with open(os.path.join(target, "etc/locale.gen"), "r", encoding="utf-8") as fh:
            locale_gen = fh.read()
        assert "ru_RU.UTF-8 UTF-8\n" in locale_gen
        assert "en_US.UTF-8 UTF-8\n" in locale_gen
        assert ["locale-gen"] in calls
        assert ["update-locale", "LANG=ru_RU.UTF-8", "LANGUAGE=ru:en"] in calls


def test_native_requested_locale_generation_failure_is_fatal():
    import native_deploy
    import pytest

    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "usr/sbin/locale-gen"))
        with patch("native_deploy._chroot_returncode", return_value=1):
            with pytest.raises(RuntimeError, match="Locale generation failed"):
                native_deploy._apply_native_locale(target, "ru_RU.UTF-8", lambda _line: None)


def test_native_cleanup_purges_live_packages_and_artifacts():
    with tempfile.TemporaryDirectory() as target:
        _write(
            os.path.join(target, "var/lib/dpkg/status"),
            "Package: minios-live-config\nStatus: install ok installed\n\n"
            "Package: user-setup\nStatus: install ok installed\n\n"
            "Package: minios-tools\nStatus: install ok installed\n\n"
            "Package: minios-deploy\nStatus: install ok installed\n\n"
            "Package: minios-installer\nStatus: install ok installed\n\n"
            "Package: minios-live-config-doc\nStatus: install ok installed\n\n"
            "Package: minios-live-config-systemd\nStatus: install ok installed\n\n"
            "Package: minios-live-config-sysvinit\nStatus: install ok installed\n\n"
            "Package: minios-configurator\nStatus: install ok installed\n\n"
            "Package: driveutility\nStatus: install ok installed\n\n"
            "Package: minios-gui\nStatus: install ok installed\n\n"
            "Package: minios-help\nStatus: install ok installed\n\n"
            "Package: minios-image-builder\nStatus: install ok installed\n\n"
            "Package: minios-image-compose\nStatus: install ok installed\n\n"
            "Package: minios-kernel\nStatus: install ok installed\n\n"
            "Package: minios-kernel-manager\nStatus: install ok installed\n\n"
            "Package: minios-module-manager\nStatus: install ok installed\n\n"
            "Package: minios-session\nStatus: install ok installed\n\n"
            "Package: minios-session-manager\nStatus: install ok installed\n\n"
            "Package: minios-welcome\nStatus: install ok installed\n\n"
            "Package: minios-store-gui\nStatus: install ok installed\n\n"
            "Package: minios-store\nStatus: install ok installed\n\n"
            "Package: minios-store-common\nStatus: install ok installed\n\n"
            "Package: python3-minios-gui\nStatus: install ok installed\n\n"
            "Package: minios-native-dracut\nStatus: install ok installed\nProvides: linux-initramfs-tool\n\n",
        )
        _write(os.path.join(target, "etc/systemd/system/basic.target.wants/live-config.service"))
        _write(os.path.join(target, "usr/bin/apt-get"))
        _write(os.path.join(target, "usr/bin/audio-allowuser.sh"))
        _write(os.path.join(target, "usr/bin/start-xorg.sh"))
        _write(os.path.join(target, "usr/bin/stop-xorg.sh"))
        _write(os.path.join(target, "usr/lib/systemd/system/xorg.service"))
        _write(os.path.join(target, "lib/systemd/system/lightdm.service"))
        os.makedirs(os.path.join(target, "etc/systemd/system"), exist_ok=True)
        os.symlink("/usr/lib/systemd/system/xorg.service", os.path.join(target, "etc/systemd/system/display-manager.service"))
        calls = []

        def fake_chroot(target_path, args, log_cb, dry_run=False, input_text=None):
            calls.append(list(args))
            return 0

        logs = []
        with patch("native_deploy._chroot_returncode", side_effect=fake_chroot):
            _cleanup_native_live_packages(target, logs.append, dry_run=False)

        joined = [" ".join(c) for c in calls]
        purge = next(j for j in joined if "apt-get purge -y --allow-remove-essential" in j)
        for package in (
            "driveutility", "minios-configurator", "minios-gui", "minios-help",
            "minios-image-builder", "minios-image-compose", "minios-deploy",
            "minios-installer", "minios-kernel", "minios-kernel-manager",
            "minios-live-config", "minios-live-config-doc",
            "minios-live-config-systemd", "minios-live-config-sysvinit",
            "minios-module-manager", "minios-session", "minios-session-manager",
            "minios-store", "minios-store-common",
            "minios-store-gui", "minios-tools", "minios-welcome",
            "python3-minios-gui",
        ):
            assert package in purge
        assert "minios-native-dracut" not in purge
        assert any("apt-get autoremove --purge -y" in j for j in joined), joined
        assert not os.path.exists(os.path.join(target, "etc/systemd/system/basic.target.wants/live-config.service"))
        assert not os.path.exists(os.path.join(target, "usr/bin/audio-allowuser.sh"))
        assert os.path.exists(os.path.join(target, "usr/bin/start-xorg.sh"))
        assert os.path.exists(os.path.join(target, "usr/bin/stop-xorg.sh"))
        assert os.path.exists(os.path.join(target, "usr/lib/systemd/system/xorg.service"))
        assert os.readlink(os.path.join(target, "etc/systemd/system/display-manager.service")) == "/usr/lib/systemd/system/xorg.service"
        assert any("Removing live-only packages" in line for line in logs)


def test_native_cleanup_continues_when_live_package_purge_fails():
    with tempfile.TemporaryDirectory() as target:
        _write(
            os.path.join(target, "var/lib/dpkg/status"),
            "Package: minios-live-config\nStatus: install ok installed\n\n"
            "Package: user-setup\nStatus: install ok installed\n\n",
        )
        _write(os.path.join(target, "usr/bin/audio-allowuser.sh"))
        _write(os.path.join(target, "usr/bin/apt-get"))
        calls = []

        def fake_chroot(target_path, args, log_cb, dry_run=False, input_text=None):
            calls.append(list(args))
            return 1

        logs = []
        with patch("native_deploy._chroot_returncode", side_effect=fake_chroot):
            _cleanup_native_live_packages(target, logs.append, dry_run=False)

        joined = [" ".join(c) for c in calls]
        assert any("apt-get purge -y --allow-remove-essential minios-live-config user-setup" in j for j in joined), joined
        assert any("dpkg --remove --force-depends minios-live-config user-setup" in j for j in joined), joined
        assert not os.path.exists(os.path.join(target, "usr/bin/audio-allowuser.sh"))
        assert any("continuing with artifact cleanup" in line for line in logs)


def test_native_generates_missing_ssh_host_keys():
    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "usr/sbin/sshd"))
        _write(os.path.join(target, "usr/bin/ssh-keygen"))
        calls = []

        def fake_chroot(target_path, args, log_cb, dry_run=False, check=True, input_text=None):
            calls.append(list(args))

        with patch("native_deploy._chroot", side_effect=fake_chroot):
            _generate_ssh_host_keys(target, lambda line: None, dry_run=False)

        assert calls == [["ssh-keygen", "-A"]]


def test_native_does_not_regenerate_existing_ssh_host_keys():
    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "usr/sbin/sshd"))
        _write(os.path.join(target, "usr/bin/ssh-keygen"))
        _write(os.path.join(target, "etc/ssh/ssh_host_ed25519_key"))

        with patch("native_deploy._chroot") as chroot:
            _generate_ssh_host_keys(target, lambda line: None, dry_run=False)

        chroot.assert_not_called()


def test_native_generates_missing_ssl_snakeoil_cert():
    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "usr/sbin/make-ssl-cert"))
        calls = []

        def fake_chroot(target_path, args, log_cb, dry_run=False, check=True, input_text=None):
            calls.append(list(args))

        with patch("native_deploy._chroot", side_effect=fake_chroot):
            _generate_ssl_snakeoil_cert(target, lambda line: None, dry_run=False)

        assert calls == [["make-ssl-cert", "generate-default-snakeoil", "--force-overwrite"]]


def test_native_does_not_regenerate_existing_ssl_snakeoil_cert():
    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "usr/sbin/make-ssl-cert"))
        _write(os.path.join(target, "etc/ssl/certs/ssl-cert-snakeoil.pem"))

        with patch("native_deploy._chroot") as chroot:
            _generate_ssl_snakeoil_cert(target, lambda line: None, dry_run=False)

        chroot.assert_not_called()


def test_native_collects_allowuser_groups_for_direct_user_creation():
    with tempfile.TemporaryDirectory() as target:
        _write(
            os.path.join(target, "usr/bin/virt-manager-allowuser.sh"),
            "#!/bin/sh\n"
            "if ! grep libvirt /etc/group | grep $(id -nu 1000); then\n"
            "    usermod -a -G libvirt $(id -nu 1000)\n"
            "fi\n",
        )
        _write(os.path.join(target, "etc/passwd"), "root:x:0:0:root:/root:/bin/bash\n")
        _write(os.path.join(target, "etc/group"), "sudo:x:27:\nlibvirt:x:108:\n")
        groups = _collect_live_allowuser_groups(target)
        assert groups == ["libvirt"]

        calls = []

        def fake_chroot(target_path, args, log_cb, dry_run=False, check=True, input_text=None):
            calls.append(list(args))

        state = InstallState(install_mode="native")
        state.user_config = UserConfig(username="alice")
        with patch("native_deploy._chroot", side_effect=fake_chroot):
            _apply_native_settings(target, state, lambda line: None, dry_run=False, extra_user_groups=groups)
        joined = [" ".join(c) for c in calls]
        assert any(j == "useradd -m -s /bin/bash -G sudo,libvirt alice" for j in joined), joined


def test_native_strict_filters_risky_allowuser_groups():
    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "etc/passwd"), "root:x:0:0:root:/root:/bin/bash\n")
        _write(os.path.join(target, "etc/group"), "sudo:x:27:\nlibvirt:x:108:\ndocker:x:999:\n")
        calls = []

        def fake_chroot(target_path, args, log_cb, dry_run=False, check=True, input_text=None):
            calls.append(list(args))

        state = InstallState(install_mode="native", security_profile="strict")
        state.user_config = UserConfig(username="alice", user_default_groups="sudo,docker")
        with patch("native_deploy._chroot", side_effect=fake_chroot):
            _apply_native_settings(target, state, lambda line: None, dry_run=False, extra_user_groups=["libvirt"])
        joined = [" ".join(c) for c in calls]
        assert any(j == "useradd -m -s /bin/bash -G sudo alice" for j in joined), joined


def test_native_default_remote_policy_and_generic_service_override():
    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "etc/passwd"), "root:x:0:0:root:/root:/bin/bash\n")
        _write(os.path.join(target, "etc/group"), "sudo:x:27:\n")
        calls = []

        def fake_chroot(target_path, args, log_cb, dry_run=False, check=True, input_text=None):
            calls.append(list(args))

        state = InstallState(install_mode="native")
        state.user_config = UserConfig(username="alice", enable_services="ssh,xrdp,cups")
        with patch("native_deploy._chroot", side_effect=fake_chroot), patch(
            "native_deploy._target_service_action",
            side_effect=lambda _target, action, service, *_args, **_kwargs: calls.append(["svc", action, service]),
        ):
            _apply_native_settings(target, state, lambda line: None, dry_run=False)
        joined = [" ".join(c) for c in calls]
        assert any(j == "svc enable cups" for j in joined), joined
        assert any(j == "svc enable ssh" for j in joined), joined
        assert any(j == "svc enable xrdp" for j in joined), joined
        assert not any(j == "svc disable ssh" for j in joined), joined
        assert not any(j == "svc disable xrdp" for j in joined), joined


def test_native_service_action_uses_legacy_systemctl_without_minios_svc():
    calls = []

    def fake_chroot(target, args, log_cb, dry_run=False, check=True, input_text=None):
        calls.append((list(args), check))

    with tempfile.TemporaryDirectory() as target:
        _write(os.path.join(target, "bin/systemctl"))
        with patch("native_deploy._chroot", side_effect=fake_chroot):
            _target_service_action(target, "disable", "ssh", lambda line: None)
            _target_service_action(target, "default", "multi-user.target", lambda line: None)

    assert calls == [
        (["systemctl", "disable", "ssh.service"], False),
        (["systemctl", "set-default", "multi-user.target"], False),
    ]


def test_native_service_action_logs_when_no_legacy_tool_exists():
    logs = []
    with tempfile.TemporaryDirectory() as target:
        _target_service_action(target, "disable", "ssh", logs.append)
    assert any("Service action skipped" in line for line in logs)


def test_native_user_creation_happens_before_live_package_cleanup():
    import native_deploy
    from partition_models import PartitionPlan

    state = InstallState(install_mode="native", target_device="/dev/sda")
    state.user_config = UserConfig(username="alice")
    plan = PartitionPlan(device="/dev/sda", use_gpt=False, wipe_disk=True)
    events = []

    with ExitStack() as stack:
        stack.enter_context(patch("native_deploy.resolve_install_device", return_value="/dev/sda"))
        stack.enter_context(patch("native_deploy.scan_disk"))
        stack.enter_context(patch("native_deploy.build_plan", return_value=plan))
        stack.enter_context(patch("native_deploy.preflight_selected_bundles", return_value=1024))
        stack.enter_context(patch("native_deploy.preflight_package_download", return_value={
            "missing": [], "apt_available": True, "internet": True,
            "free_space_mib": 1024, "min_space_mib": 1,
        }))
        stack.enter_context(patch("native_deploy.prepare_package_cache", return_value="/cache"))
        stack.enter_context(patch("native_deploy.execute_plan", return_value=("/dev/sda1", None, "/target", None)))
        overlay = stack.enter_context(patch("native_deploy.BundleOverlay"))
        for target in (
            "_copy_native_root", "_prepare_runtime_dirs", "_patch_sysv_quiet_wrapper",
            "_mount_chroot_api", "_unmount_chroot_api",
            "_install_native_packages", "_write_fstab", "_install_native_bootloader",
            "unmount_partitions",
        ):
            stack.enter_context(patch("native_deploy." + target))
        stack.enter_context(patch("native_deploy._prepare_native_initramfs_provider", side_effect=lambda *_a, **_kw: events.append("prepare-initramfs") or True))
        stack.enter_context(patch("native_deploy._enable_native_initramfs_provider", side_effect=lambda *_a, **_kw: events.append("enable-initramfs")))
        stack.enter_context(patch("native_deploy._collect_live_allowuser_groups", return_value=[]))
        stack.enter_context(patch("native_deploy._cleanup_native_live_packages", side_effect=lambda *_a, **_kw: events.append("cleanup")))
        stack.enter_context(patch("native_deploy.apply_security_profile", side_effect=lambda *_a, **_kw: events.append("profile")))
        stack.enter_context(patch("native_deploy._apply_native_settings", side_effect=lambda *_a, **_kw: events.append("settings")))
        register = stack.enter_context(patch("native_deploy._maybe_restore_kernel_metadata"))
        selected = stack.enter_context(patch("native_deploy._validated_native_source"))
        selected.return_value.__enter__.return_value = "/source"
        overlay.return_value.__enter__.return_value = "/source"
        registration = MagicMock(kernel_version="test")
        register.return_value = (registration, "/boot/vmlinuz-test", "/boot/initrd.img-test")
        native_deploy.run_native_install(state, lambda *_: None, lambda *_: None)

    assert events == ["prepare-initramfs", "profile", "settings", "cleanup", "enable-initramfs"]


def test_native_uefi_erase_all_offline_reaches_disk_executor_without_grub_download():
    import native_deploy
    import pytest
    from partition_models import PartitionPlan

    state = InstallState(
        install_mode="native", target_device="/dev/sda", placement="erase_all",
        download_missing_packages=False,
    )
    plan = PartitionPlan(device="/dev/sda", use_gpt=True, wipe_disk=True, use_efi=True)

    with patch("native_deploy.resolve_install_device", return_value="/dev/sda"), \
         patch("native_deploy.scan_disk"), \
         patch("native_deploy.build_plan", return_value=plan), \
         patch("native_deploy._preflight_reused_efi_variables"), \
         patch("native_deploy._preflight_efi_payload_contract"), \
         patch("native_deploy._preflight_reused_efi_payload"), \
         patch("native_deploy._validated_native_source", **{"return_value.__enter__.return_value": "/source"}), \
         patch("native_deploy.native_missing_packages", return_value=["grub-common", "efibootmgr"]), \
         patch("native_deploy.preflight_package_download") as download_preflight, \
         patch("native_deploy.prepare_package_cache") as prepare_cache, \
         patch("native_deploy.preflight_selected_bundles", return_value=1024), \
         patch("native_deploy.live_boot_dir", return_value="/live/minios/boot"), \
         patch("native_deploy._regular_efi_tree_bytes", return_value=4096), \
         patch("native_deploy.execute_plan", side_effect=RuntimeError("reached executor")):
        with pytest.raises(RuntimeError, match="reached executor"):
            native_deploy.run_native_install(state, lambda *_: None, lambda *_: None)

    download_preflight.assert_not_called()
    prepare_cache.assert_not_called()


def test_native_multiboot_offline_is_blocked_before_disk_changes():
    import native_deploy
    import pytest
    from partition_models import PartitionPlan

    state = InstallState(install_mode="native", target_device="/dev/sda", placement="free_space")
    plan = PartitionPlan(device="/dev/sda", use_gpt=False, wipe_disk=False, use_efi=False)

    with patch.object(plan, "prepare_boot"), \
         patch("native_deploy.resolve_install_device", return_value="/dev/sda"), \
         patch("native_deploy.scan_disk"), \
         patch("native_deploy.build_plan", return_value=plan), \
         patch("native_deploy._validated_native_source", **{"return_value.__enter__.return_value": "/source"}), \
         patch("native_deploy.native_missing_packages", return_value=["grub-pc", "os-prober"]), \
         patch("native_deploy.execute_plan") as execute:
        with pytest.raises(RuntimeError, match="requires GRUB and os-prober"):
            native_deploy.run_native_install(state, lambda *_: None, lambda *_: None)

    execute.assert_not_called()


def test_native_download_failure_is_blocked_before_disk_changes():
    import native_deploy
    import pytest
    from partition_models import PartitionPlan

    state = InstallState(
        install_mode="native",
        target_device="/dev/sda",
        placement="alongside_os",
        download_missing_packages=True,
    )
    plan = PartitionPlan(device="/dev/sda", use_gpt=False, wipe_disk=False, use_efi=False)

    with patch.object(plan, "prepare_boot"), \
         patch("native_deploy.resolve_install_device", return_value="/dev/sda"), \
         patch("native_deploy.scan_disk"), \
         patch("native_deploy.build_plan", return_value=plan), \
         patch("native_deploy._validated_native_source", **{"return_value.__enter__.return_value": "/source"}), \
         patch("native_deploy.native_missing_packages", return_value=["grub-pc"]), \
         patch("native_deploy.preflight_package_download", return_value={"missing": ["grub-pc"]}), \
         patch("native_deploy.execute_plan") as execute:
        with pytest.raises(RuntimeError, match="cannot be downloaded"):
            native_deploy.run_native_install(state, lambda *_: None, lambda *_: None)

    execute.assert_not_called()


@pytest.mark.parametrize("with_provider", [False, True])
def test_native_stages_complete_target_package_closure_before_disk_changes(tmp_path, with_provider):
    import native_deploy
    import pytest
    from partition_models import PartitionPlan

    state = InstallState(
        install_mode="native",
        target_device="/dev/sda",
        placement="erase_all",
        download_missing_packages=True,
    )
    plan = PartitionPlan(device="/dev/sda", use_gpt=False, wipe_disk=True, use_efi=False)
    generator = tmp_path / "usr/bin/dracut"
    generator.parent.mkdir(parents=True)
    generator.touch()
    if with_provider:
        status = tmp_path / "var/lib/dpkg/status"
        status.parent.mkdir(parents=True)
        status.write_text("Package: minios-native-dracut\nStatus: install ok installed\nProvides: linux-initramfs-tool\n")
    required = ["grub-pc", "grub-common"] + ([] if with_provider else ["initramfs-tools"]) + ["e2fsprogs"]

    with patch("native_deploy.resolve_install_device", return_value="/dev/sda"), \
         patch("native_deploy.scan_disk"), \
         patch("native_deploy.build_plan", return_value=plan), \
         patch("native_deploy._validated_native_source") as selected, \
         patch("package_preflight.subprocess.run", side_effect=AssertionError("queried live dpkg")), \
         patch("native_deploy.native_missing_packages", return_value=["grub-pc"]), \
         patch("native_deploy.preflight_package_download", return_value={"missing": []}), \
         patch("native_deploy.preflight_ok", return_value=True), \
         patch("native_deploy.prepare_package_cache", side_effect=RuntimeError("stop")) as stage, \
         patch("native_deploy.execute_plan") as execute:
        selected.return_value.__enter__.return_value = str(tmp_path)
        with pytest.raises(RuntimeError, match="could not be downloaded"):
            native_deploy.run_native_install(state, lambda *_: None, lambda *_: None)

    stage.assert_called_once_with(required)
    execute.assert_not_called()


def test_format1_preflight_failure_is_before_disk_executor():
    import native_deploy
    import pytest
    from partition_models import PartitionPlan

    state = InstallState(install_mode="native", target_device="/dev/sda")
    plan = PartitionPlan(device="/dev/sda", use_gpt=False, wipe_disk=True, use_efi=False)
    with patch("native_deploy.resolve_install_device", return_value="/dev/sda"), \
         patch("native_deploy.scan_disk"), \
         patch("native_deploy.build_plan", return_value=plan), \
         patch("native_deploy._validated_native_source", side_effect=RuntimeError("bad format-1")), \
         patch("native_deploy.execute_plan") as execute:
        with pytest.raises(RuntimeError, match="bad format-1"):
            native_deploy.run_native_install(state, lambda *_: None, lambda *_: None)

    execute.assert_not_called()


def test_format1_preflight_defers_target_dependency_validation(tmp_path):
    import native_deploy

    registration = MagicMock()
    registration.native_architecture = "amd64"
    registration.manifest = {
        "kernel": {"package_architecture": "amd64"},
        "update_policy": "frozen",
    }
    registration.kernel_version = "test"
    source_root = str(tmp_path / "source")
    os.makedirs(source_root)

    with patch("native_deploy.BundleOverlay") as overlay, \
         patch("native_deploy.prepare_kernel_registration", return_value=registration) as prepare, \
         patch("native_deploy.live_boot_dir", return_value=str(tmp_path / "live/minios/boot")), \
         patch("native_deploy.native_kernel_architecture_preflight"):
        overlay.return_value.__enter__.return_value = source_root
        with native_deploy._validated_native_source(InstallState(), False, lambda *_: None) as root:
            assert root == source_root

    assert prepare.call_args[1]["verify_dependencies"] is False
    registration.close.assert_called_once_with()


def test_native_source_accepts_legacy_status_only_with_valid_kernel_metadata(tmp_path, monkeypatch):
    import subprocess

    import bundle_source
    import native_deploy
    from kernel_metadata import KernelMetadataError
    from tests.test_kernel_metadata import write_format1_fixture

    bundles = tmp_path / "bundles"
    core = bundles / "00-core.sb"
    write_format1_fixture(core)
    monkeypatch.setattr(bundle_source, "list_live_module_names", lambda: [])
    monkeypatch.setattr(native_deploy, "BundleOverlay", lambda **kwargs: bundle_source.BundleOverlay(
        str(bundles), **kwargs))
    monkeypatch.setattr(native_deploy, "live_boot_dir", lambda: str(tmp_path / "live/minios/boot"))

    run = subprocess.run

    def run_without_overlay(command, **kwargs):
        if command[0] == "mount":
            raise subprocess.CalledProcessError(1, command)
        assert command[0] != "/usr/bin/minios-dpkg-state"
        return run(command, **kwargs)

    monkeypatch.setattr(bundle_source.subprocess, "run", run_without_overlay)
    state = InstallState()
    logs = []
    with native_deploy._validated_native_source(state, False, logs.append):
        assert any("Validated format-1 kernel" in line for line in logs)

    (core / "usr/share/minios/kernel-dpkg/manifest.json").unlink()
    with pytest.raises(KernelMetadataError, match="kernel manifest"):
        with native_deploy._validated_native_source(state, False, logs.append):
            pytest.fail("native installation accepted absent kernel metadata")


@pytest.mark.parametrize("placement", ["erase_all", "manual"])
@pytest.mark.parametrize("compatible", [False, True])
def test_native_entry_point_validates_legacy_extra_before_disk_writes(tmp_path, monkeypatch, placement, compatible):
    import bundle_source
    import native_deploy
    from partition_models import PartitionPlan
    from tests.test_kernel_metadata import write_format1_fixture

    bundles = tmp_path / "bundles"
    core, extra = bundles / "00-core.sb", bundles / "00-extra.sb"
    write_format1_fixture(core)
    core_db = core / "var/lib/dpkg"
    (core_db / "info").mkdir()
    (core_db / "info/base-files.list").write_text("/etc/os-release\n")
    (core_db / "info/kmod.list").write_text("/usr/bin/kmod\n")
    extra_db = extra / "var/lib/dpkg"
    (extra_db / "info").mkdir(parents=True)
    (extra / "usr/bin").mkdir(parents=True)
    if compatible:
        (extra / "usr/bin/demo").write_text("extra package payload")
    (extra_db / "info/demo.list").write_text("/usr/bin/demo\n")
    snapshot = (core_db / "status").read_text().rstrip() + (
        "\n\nPackage: demo\nStatus: install ok installed\nVersion: 1\nArchitecture: all\n\n")
    (extra_db / "status").write_text(snapshot)
    media = tmp_path / "live/minios"
    (media / "modules").mkdir(parents=True)
    (media / core.name).touch()
    (media / "modules" / extra.name).touch()
    monkeypatch.setattr(bundle_source, "live_minios_candidates", lambda: (str(media),))
    monkeypatch.setattr("module_selection.live_minios_candidates", bundle_source.live_minios_candidates)
    monkeypatch.setattr(bundle_source, "DPKG_STATE_TOOL", str(tmp_path / "absent"))
    monkeypatch.setattr(bundle_source, "_requires_copy", lambda _bundles: True)
    monkeypatch.setattr(native_deploy, "BundleOverlay", lambda **kwargs: bundle_source.BundleOverlay(
        str(bundles), **kwargs))

    state = InstallState(install_mode="native", target_device="/dev/sda", placement=placement,
                         selected_modules=[extra.name])
    state.manual_partition_plan = type("ManualTestPlan", (), {"use_efi": False})()
    plan = PartitionPlan(device="/dev/sda", use_gpt=False, wipe_disk=True, use_efi=False)
    with ExitStack() as stack:
        for name, result in {
            "native_install_supported": True, "resolve_install_device": "/dev/sda",
            "build_plan": plan, "live_boot_dir": str(media / "boot"),
            "preflight_selected_bundles": 1024, "scan_disk": None,
            "native_missing_packages": [],
            "_preflight_manual_native": None, "_preflight_efi_payload_contract": None,
        }.items():
            stack.enter_context(patch("native_deploy." + name, return_value=result))
        automatic = stack.enter_context(patch("native_deploy.execute_plan", side_effect=RuntimeError("disk executor")))
        manual = stack.enter_context(patch("native_deploy.execute_manual_plan", side_effect=RuntimeError("disk executor")))
        expected = "disk executor" if compatible else "Cannot verify package files for demo"
        with pytest.raises(RuntimeError, match=expected):
            native_deploy.run_native_install(state, lambda *_: None, lambda *_: None)
    assert automatic.called == (compatible and placement != "manual")
    assert manual.called == (compatible and placement == "manual")


def test_native_kernel_copy_only_publishes_bootable_kernel(tmp_path):
    import native_deploy

    version = "6.1-test"
    live = tmp_path / "live"
    boot = live / "minios/boot"
    boot.mkdir(parents=True)
    (boot / ("vmlinuz-" + version)).write_text("vmlinuz-", encoding="utf-8")
    target = tmp_path / "target"

    with patch("native_deploy.live_boot_dir", return_value=str(live / "minios/boot")):
        assert native_deploy._copy_native_kernel(
            str(target), version, False, lambda *_: None
        ) == "/boot/vmlinuz-{}".format(version)

    assert (target / "boot" / ("vmlinuz-" + version)).read_text(encoding="utf-8") == "vmlinuz-"
    assert not (target / "boot" / ("config-" + version)).exists()
    assert not (target / "boot" / ("System.map-" + version)).exists()


def test_kernel_integration_failure_rolls_back_before_boot_publication():
    import native_deploy
    import pytest

    registration = MagicMock(kernel_version="test", applied=True)
    registration.packages = []
    with patch("native_deploy.prepare_kernel_registration", return_value=registration), \
         patch("native_deploy.live_boot_dir", return_value="/live/minios/boot"), \
         patch("native_deploy._copy_native_kernel", return_value="/boot/vmlinuz-test"), \
         patch("native_deploy._target_has_executable", return_value=False):
        with pytest.raises(RuntimeError, match="depmod"):
            native_deploy._maybe_restore_kernel_metadata("/target", lambda *_: None)

    registration.rollback.assert_called_once()
    registration.close.assert_called_once()


def test_registered_foreign_package_marks_use_canonical_instance():
    import native_deploy

    registration = MagicMock()
    registration.packages = [{
        "name": "linux-image-test",
        "dpkg_instance": "linux-image-test:amd64",
        "version": "1",
        "registration": "synthetic-installed",
        "role": "image",
        "apt_mark": "manual",
        "hold": False,
        "payload_entries": [],
    }]

    def capture(_target, command, _log_cb):
        result = MagicMock(returncode=0, stdout="")
        if command[0] == "dpkg-query" and command[1] == "-W":
            result.stdout = "1\tii \n"
        elif command == ["apt-mark", "showmanual"]:
            result.stdout = "linux-image-test:amd64\n"
        return result

    with patch("native_deploy._chroot_capture", side_effect=capture):
        native_deploy._verify_registered_kernel("/target", registration, lambda *_: None)


def test_nonempty_dpkg_audit_output_fails_registration_verification():
    import native_deploy
    import pytest

    registration = MagicMock(packages=[])
    result = MagicMock(returncode=0, stdout="package is only half configured\n")
    with patch("native_deploy._chroot_capture", return_value=result):
        with pytest.raises(RuntimeError, match="inconsistent dpkg database"):
            native_deploy._verify_registered_kernel("/target", registration, lambda *_: None)


def test_registered_payload_ownership_reads_one_trusted_dpkg_list(tmp_path):
    import native_deploy

    target = tmp_path / "target"
    info = target / "var/lib/dpkg/info"
    info.mkdir(parents=True)
    (info / "linux-image-test.list").write_text(
        "/.\n/boot/vmlinuz-test\n/usr/lib/modules/test/core.ko\n",
        encoding="utf-8",
    )
    registration = MagicMock(packages=[{
        "name": "linux-image-test",
        "dpkg_instance": "linux-image-test",
        "version": "1",
        "registration": "synthetic-installed",
        "role": "image",
        "apt_mark": "manual",
        "hold": True,
        "payload_entries": [
            {"path": "/boot/vmlinuz-test"},
            {"path": "/usr/lib/modules/test/core.ko"},
        ],
    }])
    commands = []

    def capture(_target, command, _log_cb):
        commands.append(command)
        result = MagicMock(returncode=0, stdout="")
        if command[:2] == ["dpkg-query", "-W"]:
            result.stdout = "1\thi \n"
        elif command == ["apt-mark", "showmanual"]:
            result.stdout = "linux-image-test\n"
        elif command == ["apt-mark", "showhold"]:
            result.stdout = "linux-image-test\n"
        return result

    with patch("native_deploy._chroot_capture", side_effect=capture):
        native_deploy._verify_registered_kernel(
            str(target), registration, lambda *_: None)

    assert not any(command[:2] == ["dpkg-query", "-S"] for command in commands)
