#!/usr/bin/env python3

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))


class TestLiveDeploySafety:
    def test_runtime_luks_option_requires_versioned_initrd_marker(self, tmp_path):
        import live_deploy
        from live_deploy import runtime_supports_luks_persistence

        marker = tmp_path / 'crypt-marker'
        with patch.object(live_deploy, 'INITRD_CRYPTO_MARKER', str(marker)), \
             patch('live_deploy.shutil.which', return_value='/usr/bin/tool'):
            assert runtime_supports_luks_persistence() is False
            marker.write_text('old-capability\n', encoding='utf-8')
            assert runtime_supports_luks_persistence() is False
            marker.write_text('luks-layer-v1\n', encoding='utf-8')
            assert runtime_supports_luks_persistence() is True

    def test_luks_support_inspects_every_source_initrd(self, tmp_path):
        from live_deploy import source_supports_luks_persistence

        boot = tmp_path / 'boot'
        boot.mkdir()
        (boot / 'initrfs-a.img').write_bytes(b'first')
        (boot / 'initrd-b.img').write_bytes(b'second')
        unpacked = []
        def unpack(initrd, destination):
            unpacked.append(initrd)
            marker = os.path.join(destination, 'main', 'etc')
            os.makedirs(marker)
            with open(os.path.join(marker, 'minios-initramfs-crypt'), 'w') as stream:
                stream.write('luks-layer-v1\n')
            return True

        with patch('live_deploy._unpack_source_initrd', side_effect=unpack):
            assert source_supports_luks_persistence(str(tmp_path)) is True

        assert set(unpacked) == {
            str(boot / 'initrfs-a.img'), str(boot / 'initrd-b.img'),
        }

    def test_luks_source_without_crypto_hook_is_rejected(self, tmp_path):
        from live_deploy import source_supports_luks_persistence

        boot = tmp_path / 'boot'
        boot.mkdir()
        (boot / 'initrfs.img').write_bytes(b'initrd')
        with patch('live_deploy._unpack_source_initrd', return_value=True):
            assert source_supports_luks_persistence(str(tmp_path)) is False

    def test_source_rejects_old_unversioned_crypto_marker(self, tmp_path):
        from live_deploy import source_supports_luks_persistence

        boot = tmp_path / 'boot'
        boot.mkdir()
        (boot / 'initrfs.img').write_bytes(b'initrd')

        def unpack(_initrd, destination):
            marker = os.path.join(destination, 'etc')
            os.makedirs(marker)
            open(os.path.join(marker, 'minios-initramfs-crypt'), 'wb').close()
            return True

        with patch('live_deploy._unpack_source_initrd', side_effect=unpack):
            assert source_supports_luks_persistence(str(tmp_path)) is False

    def test_lsinitrd_reads_marker_content_instead_of_file_listing(self):
        from live_deploy import _source_marker_content

        result = MagicMock(returncode=0, stdout=b'luks-layer-v1\n')
        with patch('live_deploy.shutil.which', return_value='/usr/bin/lsinitrd'), \
             patch('live_deploy.subprocess.run', return_value=result) as run:
            assert _source_marker_content('/boot/initrd.img', 'marker') == b'luks-layer-v1\n'
        assert run.call_args[0][0] == [
            '/usr/bin/lsinitrd', '-f', 'etc/marker', '/boot/initrd.img']

    def test_luks_source_resolves_generic_initrd_symlink_once(self, tmp_path):
        from live_deploy import source_supports_luks_persistence

        boot = tmp_path / 'boot'
        boot.mkdir()
        versioned = boot / 'initrfs-6.12.img'
        versioned.write_bytes(b'initrd')
        (boot / 'initrfs.img').symlink_to(versioned.name)
        unpacked = []
        def unpack(initrd, destination):
            unpacked.append(initrd)
            marker = os.path.join(destination, 'etc')
            os.makedirs(marker)
            with open(os.path.join(marker, 'minios-initramfs-crypt'), 'w') as stream:
                stream.write('luks-layer-v1\n')
            return True

        with patch('live_deploy._unpack_source_initrd', side_effect=unpack):
            assert source_supports_luks_persistence(str(tmp_path)) is True

        assert unpacked == [str(versioned)]

    def test_luks_source_validation_does_not_collect_a_passphrase(self):
        from install_state import InstallState
        from live_deploy import _validate_persistence_settings

        state = InstallState(
            install_mode='live', persistence_mode='raw',
            persistence_encryption='luks', persistence_size_mib=2048,
        )
        with patch('live_deploy.source_supports_luks_persistence', return_value=True):
            assert _validate_persistence_settings(state, '/media/minios') is None
        with patch('live_deploy.source_supports_luks_persistence', return_value=False):
            try:
                _validate_persistence_settings(state, '/media/minios')
                assert False, 'expected cryptsetup capability failure'
            except RuntimeError as exc:
                assert 'Encrypted session storage is not supported' in str(exc)

    def test_non_encrypted_validate_persistence_settings_do_not_require_crypto(self):
        from install_state import InstallState
        from live_deploy import _validate_persistence_settings

        native = InstallState(install_mode='live', persistence_mode='native')
        dyn = InstallState(install_mode='live', persistence_mode='dynfilefs', persistence_size_mib=8000)
        raw = InstallState(install_mode='live', persistence_mode='raw', persistence_size_mib=4000)

        assert _validate_persistence_settings(native, '/media/minios') is None
        assert _validate_persistence_settings(dyn, '/media/minios') is None
        assert _validate_persistence_settings(raw, '/media/minios') is None

    def test_dynblk_codec_probe_uses_kernel_module_metadata(self, tmp_path):
        from live_deploy import _dynblk_codecs_from_initramfs_tree

        kernel = '6.12-test'
        (tmp_path / 'lib' / 'modules' / kernel).mkdir(parents=True)

        def probe(command, **_kwargs):
            return MagicMock(
                returncode=0 if command[-1] in ('crypto-lzo', 'crypto-zstd') else 1)

        with patch('live_deploy.shutil.which', return_value='/usr/sbin/modprobe'), \
             patch('live_deploy.subprocess.run', side_effect=probe) as run:
            assert _dynblk_codecs_from_initramfs_tree(str(tmp_path)) == (
                'none', 'lzo', 'zstd')

        command = run.call_args_list[0][0][0]
        assert command[1:5] == ['-d', str(tmp_path), '-S', kernel]
        assert '--ignore-install' in command
        assert '--show-depends' in command

    def test_dynblk_codec_probe_intersects_every_source_initrd(self, tmp_path):
        from live_deploy import source_dynblk_compression_codecs

        boot = tmp_path / 'boot'
        boot.mkdir()
        (boot / 'initrfs-a.img').write_bytes(b'a')
        (boot / 'initrd-b.img').write_bytes(b'b')
        with patch('live_deploy._unpack_source_initrd', return_value=True), \
             patch('live_deploy._dynblk_codecs_from_initramfs_tree', side_effect=[
                 ('none', 'lz4', 'zstd'), ('none', 'zstd')]):
            assert source_dynblk_compression_codecs(str(tmp_path)) == ('none', 'zstd')

    def test_dynblk_settings_require_source_marker(self):
        from install_state import InstallState
        from live_deploy import _validate_persistence_settings

        state = InstallState(
            install_mode='live', persistence_mode='dynblk',
            persistence_size_mib=16384)
        with patch('live_deploy.source_supports_dynblk_persistence', return_value=True):
            assert _validate_persistence_settings(state, '/media/minios') is None
        with patch('live_deploy.source_supports_dynblk_persistence', return_value=False):
            try:
                _validate_persistence_settings(state, '/media/minios')
                assert False, 'expected DynBlk capability failure'
            except RuntimeError as exc:
                assert 'DynBlk session storage is not supported' in str(exc)

    def test_dynblk_compression_is_validated_without_boot_options(self):
        from install_state import InstallState
        from live_deploy import _validate_persistence_settings

        state = InstallState(
            install_mode='live', persistence_mode='dynblk',
            persistence_size_mib=16384, persistence_compression='zstd')
        with patch('live_deploy.source_supports_dynblk_persistence', return_value=True), \
             patch('live_deploy.runtime_dynblk_compression_codecs',
                   return_value=('none', 'zstd')), \
             patch('live_deploy.source_dynblk_compression_codecs',
                   return_value=('none', 'zstd')):
            assert _validate_persistence_settings(state, '/media/minios') is None

    def test_dynblk_compression_requires_running_initrd_provider(self):
        from install_state import InstallState
        from live_deploy import _validate_persistence_settings

        state = InstallState(
            install_mode='live', persistence_mode='dynblk',
            persistence_size_mib=16384, persistence_compression='zstd')
        with patch('live_deploy.runtime_dynblk_compression_codecs',
                   return_value=('none',)), \
             patch('live_deploy.source_dynblk_compression_codecs',
                   return_value=('none', 'zstd')):
            with pytest.raises(RuntimeError, match='running kernel/initrd'):
                _validate_persistence_settings(state, '/media/minios')

    def test_dynblk_compression_is_rejected_with_luks(self):
        from install_state import InstallState
        from live_deploy import _validate_persistence_settings

        state = InstallState(
            install_mode='live', persistence_mode='dynblk',
            persistence_encryption='luks', persistence_compression='zstd',
            persistence_size_mib=16384)
        try:
            _validate_persistence_settings(state, '/media/minios')
            assert False, 'expected DynBlk compression/LUKS conflict'
        except RuntimeError as exc:
            assert 'unavailable with LUKS' in str(exc)

    def test_encryption_without_storage_fails_closed(self):
        from install_state import InstallState
        from live_deploy import _validate_persistence_settings

        state = InstallState(persistence_mode='none', persistence_encryption='luks')
        try:
            _validate_persistence_settings(state, '/media/minios')
            assert False, 'expected invalid encryption failure'
        except RuntimeError as exc:
            assert 'requires a persistence storage mode' in str(exc)

    def test_luks_source_validation_happens_before_partitioning(self):
        from install_state import InstallState
        from live_deploy import run_live_install

        state = InstallState(
            install_mode='live', target_device='/dev/sdb',
            persistence_mode='raw', persistence_encryption='luks',
            persistence_size_mib=4000,
        )
        with patch('live_deploy.resolve_install_device', return_value='/dev/sdb'), \
             patch('live_deploy.find_minios_source', return_value='/media/minios'), \
             patch('live_deploy.source_supports_luks_persistence', return_value=False), \
             patch('live_deploy.execute_plan') as execute:
            try:
                run_live_install(state, lambda *_: None, lambda *_: None)
                assert False, 'expected source initrd capability failure'
            except RuntimeError as exc:
                assert 'Encrypted session storage is not supported' in str(exc)
        assert not execute.called

    def test_run_live_install_cleans_generated_config(self, tmp_path):
        from install_state import InstallState, UserConfig
        from live_deploy import run_live_install
        from partition_models import PartitionPlan

        generated = tmp_path / "generated.conf"
        generated.write_text("LIVE_USER_PASSWORD='secret'\n", encoding="utf-8")

        stale_plan = PartitionPlan(device="/dev/sdb", use_gpt=False, wipe_disk=True)
        stale_plan.prepare_boot("live")
        fresh_plan = PartitionPlan(device="/dev/sdb", use_gpt=False, wipe_disk=True)
        state = InstallState(
            install_mode="live",
            placement="erase_all",
            target_device="sdb",
            filesystem="ext4",
            partition_plan=stale_plan,
            user_config=UserConfig(username="alice", password="secret"),
            user_config_customized=True,
        )

        with patch("live_deploy.resolve_install_device", return_value="/dev/sdb"), \
             patch("live_deploy.scan_disk", return_value=MagicMock()) as scan, \
             patch("live_deploy.build_plan", return_value=fresh_plan) as build, \
             patch("live_deploy.execute_plan", return_value=("/dev/sdb1", None, "/mnt/root", None)) as exec_plan, \
             patch("live_deploy.find_minios_source", return_value="/media/minios"), \
             patch("live_deploy.write_live_config", return_value=str(generated)) as writer, \
             patch("live_deploy.copy_minios_files"), \
             patch("live_deploy.copy_efi_files"), \
             patch("live_deploy.install_bootloader") as boot, \
             patch("live_deploy.unmount_partitions") as unmount:
            run_live_install(state, lambda *_: None, lambda *_: None)

        assert not generated.exists()
        assert state.target_device == "/dev/sdb"
        # Preview plan is ignored; install always rebuilds from current state.
        build.assert_called_once()
        scan.assert_called_once_with("/dev/sdb")
        assert state.partition_plan is fresh_plan
        # MBR plan must install BIOS bootloader; success unmount is not only in finally.
        boot.assert_called_once()
        unmount.assert_called()
        writer_kwargs = writer.call_args[1] if writer.call_args else {}
        assert "LIVE_SECURITY_PROFILE" not in writer_kwargs["extra_entries"]
        assert writer_kwargs["extra_entries"]["LIVE_SUDO_MODE"] == "passwordless"
        # Tuple access works with the Mock implementation shipped on Bionic.
        call_kwargs = exec_plan.call_args[1] if exec_plan.call_args else {}
        assert call_kwargs.get("cancel_cb") is not None

    @pytest.mark.parametrize("use_gpt, expected_calls", [(False, 1), (True, 0)])
    def test_live_uefi_installs_bios_bootloader_only_for_mbr(self, use_gpt, expected_calls):
        from install_state import InstallState
        from live_deploy import run_live_install
        from partition_models import PartitionPlan, PlannedPartition

        plan = PartitionPlan(
            device="/dev/sdb", use_gpt=use_gpt, wipe_disk=True, use_efi=True)
        plan.partitions.append(PlannedPartition(
            "create", "esp", 100, 200, "fat32",
            path="/dev/sdb2", mountpoint="/boot/efi"))
        state = InstallState(
            install_mode="live", placement="erase_all",
            target_device="/dev/sdb", filesystem="ext4")

        with patch("live_deploy.resolve_install_device", return_value="/dev/sdb"), \
             patch("live_deploy.find_minios_source", return_value="/media/minios"), \
             patch("live_deploy.scan_disk", return_value=MagicMock()), \
             patch("live_deploy.build_plan", return_value=plan), \
             patch("live_deploy.efi_payload_bytes", return_value=1024), \
             patch("live_deploy.execute_plan",
                   return_value=("/dev/sdb1", "/dev/sdb2", "/mnt/root", "/mnt/efi")), \
             patch("live_deploy.copy_minios_files"), \
             patch("live_deploy.create_live_session"), \
             patch("live_deploy.copy_efi_files"), \
             patch("live_deploy.verify_efi_payload"), \
             patch("live_deploy.install_bootloader") as boot, \
             patch("live_deploy.unmount_partitions"):
            run_live_install(state, lambda *_: None, lambda *_: None)

        assert boot.call_count == expected_calls

    def test_live_bios_esp_payload_is_preflighted_before_partitioning(self):
        from install_state import InstallState
        from live_deploy import run_live_install
        from partition_models import PartitionPlan, PlannedPartition

        plan = PartitionPlan(device='/dev/sdb', use_gpt=False, wipe_disk=True, use_efi=False)
        plan.partitions.append(PlannedPartition(
            'create', 'esp', 100, 200, 'fat32', path='/dev/sdb2', mountpoint='/boot/efi'))
        state = InstallState(
            install_mode='live', placement='erase_all', target_device='/dev/sdb', filesystem='ext4')

        with patch('live_deploy.resolve_install_device', return_value='/dev/sdb'), \
             patch('live_deploy.find_minios_source', return_value='/media/minios'), \
             patch('live_deploy.scan_disk', return_value=MagicMock()), \
             patch('live_deploy.build_plan', return_value=plan), \
             patch('live_deploy.efi_payload_bytes', side_effect=ValueError('EFI payload too large')) as measure, \
             patch('live_deploy.execute_plan') as execute:
            try:
                run_live_install(state, lambda *_: None, lambda *_: None)
                assert False, 'expected EFI payload preflight failure'
            except ValueError as exc:
                assert 'EFI payload' in str(exc)

        measure.assert_called_once_with('/media/minios')
        assert not execute.called

    def test_run_live_install_refuses_live_disk(self):
        from install_state import InstallState
        from live_deploy import run_live_install

        state = InstallState(target_device="/dev/sdb")
        with patch(
            "live_deploy.resolve_install_device",
            side_effect=RuntimeError("Refusing to install to the running live media device: /dev/sdb"),
        ):
            try:
                run_live_install(state, lambda *_: None, lambda *_: None)
                assert False, "expected RuntimeError"
            except RuntimeError as exc:
                assert "live media" in str(exc)
