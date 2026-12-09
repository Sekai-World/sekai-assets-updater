from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import shlex
import shutil
import subprocess
import tempfile
import traceback
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from updater import model3d_rclone as rclone_module
from updater.model3d_rclone import (
    Model3DRcloneError,
    OwnerNamespaceAttestation,
    RcloneExactKeyWriter,
    RcloneExecutionBinding,
    ensure_non_overlapping_namespaces,
    namespaces_overlap,
)

_REMOTE = "target"
_SECRET = "test-only-secret-must-not-be-logged"


_TEST_TEMP_BASE = Path(__file__).resolve().parents[1] / ".pytest-model3d-tmp"


@pytest.fixture(scope="module")
def _private_temp_base() -> Iterator[Path]:
    """One private base directory below the checkout, removed after the module.

    The writer rejects any temp root that has a group- or world-writable ancestor.
    pytest's default base lives under ``/tmp``, which is mode 1777 on Linux (and so
    on CI runners), so every test would be refused there. Removal is deferred to
    module teardown because some tests fake ``os.lstat``, which would break
    ``shutil.rmtree`` if it ran while their monkeypatch was still active.
    """
    _TEST_TEMP_BASE.mkdir(mode=0o700, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="run-", dir=_TEST_TEMP_BASE))
    yield base
    shutil.rmtree(base, ignore_errors=True)
    with contextlib.suppress(OSError):
        _TEST_TEMP_BASE.rmdir()


@pytest.fixture
def tmp_path(_private_temp_base: Path) -> Path:
    """A private per-test directory that replaces pytest's default ``tmp_path``."""
    return Path(tempfile.mkdtemp(prefix="t-", dir=_private_temp_base))


@pytest.fixture(autouse=True)
def _hermetic_rclone_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the host's own cloud variables out of every test.

    The writer correctly refuses to start while any ``RCLONE_*`` or cloud-prefixed
    variable is set, and hosted CI runners export some (for example
    ``AZURE_EXTENSION_DIR``). Tests that exercise that refusal set their own
    variables after this fixture has run.
    """
    for name in list(os.environ):
        upper = name.upper()
        if upper.startswith("RCLONE_") or upper.startswith(rclone_module._CLOUD_ENV_PREFIXES):
            monkeypatch.delenv(name)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _attestation(
    *,
    authority: str = "s3.us-east-1.example.test",
    container: str = "bucket",
    prefix: str = "model3d",
) -> OwnerNamespaceAttestation:
    return OwnerNamespaceAttestation(
        authority=authority,
        container=container,
        prefix=prefix,
        backend="s3",
        attested_by="test-owner",
        owner_attested=True,
    )


def _valid_config(
    remote_name: str = _REMOTE,
    *,
    provider: str = "Other",
    env_auth: str = "false",
    access_key_id: str = "test-access-key",
    secret_access_key: str = "test-secret-key",
    endpoint: str = "https://s3.us-east-1.example.test",
    encoding: str = "Slash,InvalidUtf8,Dot",
    directory_markers: str = "false",
    no_check_bucket: str = "true",
    extra_options: str = "",
) -> str:
    return (
        f"[{remote_name}]\n"
        "type = s3\n"
        f"provider = {provider}\n"
        f"env_auth = {env_auth}\n"
        f"access_key_id = {access_key_id}\n"
        f"secret_access_key = {secret_access_key}\n"
        "region = us-east-1\n"
        f"endpoint = {endpoint}\n"
        f"encoding = {encoding}\n"
        f"directory_markers = {directory_markers}\n"
        f"no_check_bucket = {no_check_bucket}\n"
        "force_path_style = true\n"
        f"{extra_options}"
    )


def _copy_stub(store_root: Path, temp_root: Path, remote_base: str, object_root: Path) -> str:
    quoted_store_root = shlex.quote(os.fspath(store_root))
    quoted_temp_root = shlex.quote(os.fspath(temp_root))
    quoted_remote_base = shlex.quote(remote_base)
    quoted_object_root = shlex.quote(os.fspath(object_root))
    return (
        "\n".join(
            (
                "#!/bin/sh",
                "set -eu",
                'if [ "${MODEL3D_STUB_SENTINEL:-}" != "" ]; then exit 73; fi',
                f"snapshot_root={quoted_temp_root}",
                'case "$0" in',
                '  "$snapshot_root"/model3d-rclone-*/rclone) ;;',
                "  *) echo 'not the pinned executable snapshot' >&2; exit 74 ;;",
                "esac",
                'if [ "$#" -ne 12 ] || [ "$1" != "--config" ] || [ "$3" != "--ask-password=false" ] || [ "$4" != "--s3-no-check-bucket=true" ] || [ "$5" != "--s3-directory-markers=false" ] || [ "$6" != "--s3-force-path-style=true" ] || [ "$7" != "--s3-encoding=Slash,InvalidUtf8,Dot" ] || [ "$8" != "copyto" ] || [ "$9" != "--ignore-times" ] || [ "${10}" != "--" ]; then',
                "    echo 'unexpected exact-key command' >&2",
                "    exit 71",
                "fi",
                "shift 10",
                "src=$1",
                "dst=$2",
                'case "$dst" in',
                f"  {quoted_remote_base}/*) key=${{dst#{quoted_remote_base}/}} ;;",
                "  *) echo 'unexpected destination' >&2; exit 72 ;;",
                "esac",
                f"store_root={quoted_store_root}",
                f"object_root={quoted_object_root}",
                'target="$object_root/$key"',
                'parent=$(/usr/bin/dirname "$target")',
                '/bin/mkdir -p "$parent"',
                '/bin/cp "$src" "$target"',
            )
        )
        + "\n"
    )


def _test_writer(
    directory: Path,
    *,
    script: str | None = None,
    timeout_seconds: float = 10.0,
    config_text: str | None = None,
    remote_name: str = _REMOTE,
    container: str = "bucket",
    prefix: str = "model3d",
) -> RcloneExactKeyWriter:
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / "rclone.conf"
    if config_text is None:
        config_text = _valid_config(remote_name)
    config.write_text(config_text, encoding="utf-8")
    config.chmod(0o600)
    temp_root = directory / "private-temp-root"
    temp_root.mkdir(mode=0o700)
    temp_root.chmod(0o700)
    attestation = _attestation(container=container, prefix=prefix)
    remote_base = f"{remote_name}:{attestation.container}" + (
        f"/{attestation.prefix}" if attestation.prefix else ""
    )
    binary = directory / "rclone-stub"
    store_root = directory / "remote-store"
    object_root = store_root / attestation.container
    if attestation.prefix:
        object_root /= attestation.prefix
    binary.write_text(
        script
        if script is not None
        else _copy_stub(store_root, temp_root, remote_base, object_root),
        encoding="utf-8",
    )
    binary.chmod(0o700)
    binding = RcloneExecutionBinding(
        binary=binary,
        binary_sha256=_sha256(binary),
        config=config,
        config_sha256=_sha256(config),
        temp_root=temp_root,
        remote_name=remote_name,
        remote_base=remote_base,
        timeout_seconds=timeout_seconds,
    )
    return RcloneExactKeyWriter(attestation=attestation, binding=binding)


def _run(coro):
    return asyncio.run(coro)


def test_exact_copyto_overwrites_equal_size_and_writes_zero_bytes(tmp_path: Path) -> None:
    writer = _test_writer(tmp_path)

    async def exercise() -> None:
        await writer.write("same-length.bin", b"old")
        await writer.write("same-length.bin", b"new")
        await writer.write("empty.bin", b"")

    _run(exercise())
    store = tmp_path / "remote-store" / "bucket" / "model3d"
    assert (store / "same-length.bin").read_bytes() == b"new"
    assert (store / "empty.bin").read_bytes() == b""


@pytest.mark.parametrize(
    "key",
    ["../escape", "a/../../escape", "/absolute", "a//b", "a\\b", "．．/escape"],
)
def test_key_escape_is_rejected_before_starting_stub(tmp_path: Path, key: str) -> None:
    writer = _test_writer(tmp_path)

    with pytest.raises(Model3DRcloneError):
        _run(writer.write(key, b"blocked"))

    assert not (tmp_path / "remote-store").exists()


@pytest.mark.parametrize("field", ["binary", "config"])
def test_bound_binary_or_config_tampering_is_rejected(tmp_path: Path, field: str) -> None:
    writer = _test_writer(tmp_path)
    target = Path(getattr(writer.binding, field))
    target.write_bytes(target.read_bytes() + b"tampered")
    target.chmod(0o600 if field == "config" else 0o700)

    with pytest.raises(Model3DRcloneError, match="pinned SHA-256"):
        _run(writer.write("safe.bin", b"blocked"))
    assert not (tmp_path / "remote-store").exists()


def test_binary_path_rejects_parent_owned_by_untrusted_uid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = _test_writer(tmp_path)
    binary = Path(writer.binding.binary)
    original_lstat = os.lstat

    def fake_lstat(path):
        info = original_lstat(path)
        if Path(path) == binary.parent:
            return SimpleNamespace(st_mode=info.st_mode, st_uid=os.geteuid() + 1000)
        return info

    monkeypatch.setattr(rclone_module.os, "lstat", fake_lstat)

    with pytest.raises(Model3DRcloneError, match="trusted uid"):
        rclone_module._check_path_components(binary, trusted_binary=True)


@pytest.mark.parametrize(
    "config_text",
    [
        "[target]\ntype = alias\nremote = real:bucket/path\n",
        "[target]\ntype = crypt\nremote = real:bucket/path\n",
        "[target]\ntype = s3\nprovider = Other\n[other]\ntype = s3\nprovider = Other\n",
    ],
)
def test_alias_wrappers_and_multiple_remotes_are_rejected(tmp_path: Path, config_text: str) -> None:
    writer = _test_writer(tmp_path, config_text=config_text)

    with pytest.raises(Model3DRcloneError):
        _run(writer.write("safe.bin", b"blocked"))
    assert not (tmp_path / "remote-store").exists()


def test_configured_env_auth_is_rejected(tmp_path: Path) -> None:
    writer = _test_writer(
        tmp_path,
        config_text=_valid_config(env_auth="true"),
    )

    with pytest.raises(Model3DRcloneError, match="environment"):
        _run(writer.write("safe.bin", b"blocked"))


@pytest.mark.parametrize(
    "config_text",
    [
        _valid_config(encoding="None"),
        _valid_config(directory_markers="true"),
        _valid_config(no_check_bucket="false"),
        _valid_config(extra_options="use_accelerate_endpoint = true\n"),
        _valid_config(endpoint="http://s3.us-east-1.example.test"),
        _valid_config(endpoint="https://other.example.test"),
        _valid_config(provider="AWS"),
    ],
)
def test_unreviewed_s3_options_and_endpoint_variants_fail_closed(
    tmp_path: Path, config_text: str
) -> None:
    writer = _test_writer(tmp_path, config_text=config_text)

    with pytest.raises(Model3DRcloneError):
        _run(writer.write("safe.bin", b"blocked"))
    assert not (tmp_path / "remote-store").exists()


@pytest.mark.parametrize(
    ("lowercase_option", "case_variant"),
    [
        ("type = s3", "Type = s3"),
        ("type = s3", "TYPE = s3"),
        ("provider = Other", "Provider = Other"),
        ("encoding = Slash,InvalidUtf8,Dot", "Encoding = Slash,InvalidUtf8,Dot"),
    ],
)
def test_rclone_config_options_must_use_exact_lowercase_names(
    tmp_path: Path, lowercase_option: str, case_variant: str
) -> None:
    config_text = _valid_config().replace(lowercase_option, case_variant)
    writer = _test_writer(tmp_path, config_text=config_text)

    with pytest.raises(Model3DRcloneError):
        _run(writer.write("safe.bin", b"blocked"))

    assert not (tmp_path / "remote-store").exists()


def test_malformed_config_secret_is_suppressed_from_traceback_and_logger(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    writer = _test_writer(tmp_path, config_text=_valid_config() + f"{_SECRET}\n")
    logger = logging.getLogger("test.model3d_rclone")

    with pytest.raises(Model3DRcloneError) as error:
        try:
            _run(writer.write("safe.bin", b"blocked"))
        except Model3DRcloneError:
            logger.exception("expected config rejection")
            raise

    formatted = "".join(traceback.format_exception(error.value))
    assert _SECRET not in formatted
    assert _SECRET not in caplog.text


def test_ambient_rclone_and_cloud_credentials_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = _test_writer(tmp_path)
    monkeypatch.setenv("RCLONE_CONFIG", _SECRET)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", _SECRET)

    with pytest.raises(Model3DRcloneError, match="ambient rclone/cloud") as error:
        _run(writer.write("safe.bin", b"blocked"))

    assert _SECRET not in str(error.value)
    assert not (tmp_path / "remote-store").exists()


def test_subprocess_does_not_inherit_unrelated_parent_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = _test_writer(tmp_path)
    monkeypatch.setenv("MODEL3D_STUB_SENTINEL", _SECRET)

    _run(writer.write("safe.bin", b"payload"))

    stored = tmp_path / "remote-store" / "bucket" / "model3d" / "safe.bin"
    assert stored.read_bytes() == b"payload"


@pytest.mark.parametrize("field,mode", [("config", 0o644), ("binary", 0o777)])
def test_insecure_pinned_file_permissions_are_rejected(
    tmp_path: Path, field: str, mode: int
) -> None:
    writer = _test_writer(tmp_path)
    Path(getattr(writer.binding, field)).chmod(mode)

    with pytest.raises(Model3DRcloneError, match="permissions|private"):
        _run(writer.write("safe.bin", b"blocked"))


def test_remote_base_cannot_be_changed_independently_of_attestation(tmp_path: Path) -> None:
    writer = _test_writer(tmp_path)
    binding = RcloneExecutionBinding(
        binary=writer.binding.binary,
        binary_sha256=writer.binding.binary_sha256,
        config=writer.binding.config,
        config_sha256=writer.binding.config_sha256,
        temp_root=writer.binding.temp_root,
        remote_name=writer.binding.remote_name,
        remote_base="target:another-bucket/elsewhere",
    )

    with pytest.raises(Model3DRcloneError, match="remote_base"):
        RcloneExactKeyWriter(writer.attestation, binding)


def test_caller_temp_root_must_be_private_and_have_trusted_ancestors(tmp_path: Path) -> None:
    writer = _test_writer(tmp_path)
    temp_root = Path(writer.binding.temp_root)
    temp_root.chmod(0o755)

    with pytest.raises(Model3DRcloneError, match="owner-only"):
        _run(writer.write("safe.bin", b"blocked"))

    unsafe_parent = tmp_path / "world-writable-parent"
    unsafe_parent.mkdir(mode=0o777)
    unsafe_parent.chmod(0o777)
    unsafe_root = unsafe_parent / "private-root"
    unsafe_root.mkdir(mode=0o700)
    unsafe_root.chmod(0o700)
    unsafe_binding = RcloneExecutionBinding(
        binary=writer.binding.binary,
        binary_sha256=writer.binding.binary_sha256,
        config=writer.binding.config,
        config_sha256=writer.binding.config_sha256,
        temp_root=unsafe_root,
        remote_name=writer.binding.remote_name,
        remote_base=writer.binding.remote_base,
    )
    unsafe_writer = RcloneExactKeyWriter(writer.attestation, unsafe_binding)

    with pytest.raises(Model3DRcloneError, match="untrusted writable ancestor"):
        _run(unsafe_writer.write("safe.bin", b"blocked"))


def test_symlink_temp_root_is_rejected(tmp_path: Path) -> None:
    writer = _test_writer(tmp_path)
    link = tmp_path / "private-temp-link"
    link.symlink_to(writer.binding.temp_root, target_is_directory=True)
    binding = RcloneExecutionBinding(
        binary=writer.binding.binary,
        binary_sha256=writer.binding.binary_sha256,
        config=writer.binding.config,
        config_sha256=writer.binding.config_sha256,
        temp_root=link,
        remote_name=writer.binding.remote_name,
        remote_base=writer.binding.remote_base,
    )

    with pytest.raises(Model3DRcloneError, match="real directory"):
        _run(RcloneExactKeyWriter(writer.attestation, binding).write("safe.bin", b"blocked"))


@pytest.mark.parametrize("field", ["binary", "config"])
def test_fifo_pinned_files_are_rejected_without_opening_them(tmp_path: Path, field: str) -> None:
    writer = _test_writer(tmp_path)
    target = Path(getattr(writer.binding, field))
    target.unlink()
    os.mkfifo(target, mode=0o600)

    with pytest.raises(Model3DRcloneError, match="regular file"):
        _run(writer.write("safe.bin", b"blocked"))


def test_remote_name_must_not_become_a_flag(tmp_path: Path) -> None:
    writer = _test_writer(tmp_path)
    with pytest.raises(Model3DRcloneError, match="remote_name"):
        RcloneExecutionBinding(
            binary=writer.binding.binary,
            binary_sha256=writer.binding.binary_sha256,
            config=writer.binding.config,
            config_sha256=writer.binding.config_sha256,
            temp_root=writer.binding.temp_root,
            remote_name="-target",
            remote_base="-target:bucket/model3d",
        )


def test_failed_process_output_is_not_logged_or_exposed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    script = f"#!/bin/sh\nprintf '%s\\n' '{_SECRET}'\nprintf '%s\\n' '{_SECRET}' >&2\nexit 17\n"
    writer = _test_writer(tmp_path, script=script)

    with pytest.raises(Model3DRcloneError, match="exit status 17") as error:
        _run(writer.write("safe.bin", b"payload"))

    assert _SECRET not in str(error.value)
    assert _SECRET not in caplog.text


def test_timeout_kills_and_reaps_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "stub.pid"
    script = f"#!/bin/sh\necho $$ > '{pid_file}'\n/bin/sleep 30\n"
    writer = _test_writer(tmp_path, script=script, timeout_seconds=5.0)

    with pytest.raises(Model3DRcloneError, match="timed out"):
        _run(writer.write("safe.bin", b"payload"))

    pid = int(pid_file.read_text(encoding="ascii"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_cancellation_kills_and_reaps_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "stub.pid"
    script = f"#!/bin/sh\necho $$ > '{pid_file}'\n/bin/sleep 30\n"
    writer = _test_writer(tmp_path, script=script, timeout_seconds=10.0)

    async def cancel_write() -> int:
        task = asyncio.create_task(writer.write("safe.bin", b"payload"))
        for _ in range(1000):
            if pid_file.exists() and pid_file.read_text(encoding="ascii").strip():
                break
            await asyncio.sleep(0.01)
        assert pid_file.exists()
        pid = int(pid_file.read_text(encoding="ascii"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return pid

    pid = _run(cancel_write())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_namespace_overlap_is_casefolded_and_boundary_aware() -> None:
    root = _attestation(prefix="Assets")
    child = _attestation(
        authority="S3.US-EAST-1.EXAMPLE.TEST",
        container="BUCKET",
        prefix="assets/Models",
    )
    sibling = _attestation(prefix="assets2")
    other_bucket = _attestation(container="other-bucket", prefix="assets")

    assert namespaces_overlap(root, child)
    assert namespaces_overlap(child, root)
    assert not namespaces_overlap(root, sibling)
    assert not namespaces_overlap(root, other_bucket)


def test_prefix_casefold_overlap_keeps_digest_and_target_spelling(tmp_path: Path) -> None:
    upper = _test_writer(tmp_path / "upper", prefix="Assets/Foo")
    lower = _test_writer(tmp_path / "lower", prefix="assets/foo")

    assert upper.attestation.prefix == "Assets/Foo"
    assert upper.attestation.digest != lower.attestation.digest
    assert namespaces_overlap(upper.attestation, lower.attestation)
    with pytest.raises(Model3DRcloneError, match="overlap"):
        ensure_non_overlapping_namespaces((upper.attestation, lower.attestation))

    _run(upper.write("key.bin", b"upper"))
    _run(lower.write("key.bin", b"lower"))

    assert (tmp_path / "upper/remote-store/bucket/Assets/Foo/key.bin").read_bytes() == b"upper"
    assert (tmp_path / "lower/remote-store/bucket/assets/foo/key.bin").read_bytes() == b"lower"


def test_nfkc_equivalent_prefixes_keep_distinct_digest_and_target(tmp_path: Path) -> None:
    compatibility = _test_writer(tmp_path / "compatibility", prefix="Ａssets/Foo")
    normalized = _test_writer(tmp_path / "normalized", prefix="Assets/Foo")

    assert compatibility.attestation.prefix == "Ａssets/Foo"
    assert compatibility.attestation.digest != normalized.attestation.digest
    assert namespaces_overlap(compatibility.attestation, normalized.attestation)
    with pytest.raises(Model3DRcloneError, match="overlap"):
        ensure_non_overlapping_namespaces((compatibility.attestation, normalized.attestation))

    _run(compatibility.write("key.bin", b"compatibility"))
    assert (
        tmp_path / "compatibility/remote-store/bucket/Ａssets/Foo/key.bin"
    ).read_bytes() == b"compatibility"


def test_container_spelling_is_not_rewritten(tmp_path: Path) -> None:
    mixed_case = _test_writer(tmp_path / "mixed", container="BUCKET", prefix="Assets")
    lowercase = _test_writer(tmp_path / "lower", container="bucket", prefix="Assets")

    assert mixed_case.attestation.container == "BUCKET"
    assert mixed_case.attestation.digest != lowercase.attestation.digest
    assert namespaces_overlap(mixed_case.attestation, lowercase.attestation)
    with pytest.raises(Model3DRcloneError, match="overlap"):
        ensure_non_overlapping_namespaces((mixed_case.attestation, lowercase.attestation))

    _run(mixed_case.write("key.bin", b"case-sensitive-container"))
    assert (
        tmp_path / "mixed/remote-store/BUCKET/Assets/key.bin"
    ).read_bytes() == b"case-sensitive-container"


def test_installed_rclone_parses_fixed_options_with_local_dash_paths(tmp_path: Path) -> None:
    rclone = shutil.which("rclone")
    if rclone is None:
        pytest.skip("installed rclone unavailable; local argument parsing not checked")
    config = tmp_path / "empty-rclone.conf"
    config.write_text("", encoding="utf-8")
    config.chmod(0o600)
    source = tmp_path / "-source"
    destination = tmp_path / "-destination"
    source.write_bytes(b"local-only")

    result = subprocess.run(
        [
            rclone,
            "--config",
            os.fspath(config),
            "--ask-password=false",
            "--s3-no-check-bucket=true",
            "--s3-directory-markers=false",
            "--s3-force-path-style=true",
            "--s3-encoding=Slash,InvalidUtf8,Dot",
            "copyto",
            "--ignore-times",
            "--",
            "-source",
            "-destination",
        ],
        cwd=tmp_path,
        env={},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
        shell=False,
        check=False,
    )

    assert result.returncode == 0
    assert destination.read_bytes() == b"local-only"


def test_namespace_digest_excludes_remote_alias_and_config_credentials(tmp_path: Path) -> None:
    first = _test_writer(tmp_path / "first", remote_name="first-alias")
    second = _test_writer(
        tmp_path / "second",
        remote_name="second-alias",
        config_text=(
            _valid_config(
                "second-alias",
                access_key_id="different-access-key",
                secret_access_key="different-secret-key",
            )
        ),
    )

    assert first.binding.remote_name != second.binding.remote_name
    assert first.binding.config_sha256 != second.binding.config_sha256
    assert first.target_digest == second.target_digest
    assert _SECRET not in first.target_digest


def test_symlink_binary_is_rejected(tmp_path: Path) -> None:
    writer = _test_writer(tmp_path)
    binary = Path(writer.binding.binary)
    link = tmp_path / "rclone-link"
    link.symlink_to(binary)
    binding = RcloneExecutionBinding(
        binary=link,
        binary_sha256=writer.binding.binary_sha256,
        config=writer.binding.config,
        config_sha256=writer.binding.config_sha256,
        temp_root=writer.binding.temp_root,
        remote_name=writer.binding.remote_name,
        remote_base=writer.binding.remote_base,
    )
    linked_writer = RcloneExactKeyWriter(writer.attestation, binding)

    with pytest.raises(Model3DRcloneError, match="symlink"):
        _run(linked_writer.write("safe.bin", b"blocked"))


def test_symlink_config_is_rejected(tmp_path: Path) -> None:
    writer = _test_writer(tmp_path)
    config = Path(writer.binding.config)
    link = tmp_path / "rclone-config-link"
    link.symlink_to(config)
    binding = RcloneExecutionBinding(
        binary=writer.binding.binary,
        binary_sha256=writer.binding.binary_sha256,
        config=link,
        config_sha256=writer.binding.config_sha256,
        temp_root=writer.binding.temp_root,
        remote_name=writer.binding.remote_name,
        remote_base=writer.binding.remote_base,
    )
    linked_writer = RcloneExactKeyWriter(writer.attestation, binding)

    with pytest.raises(Model3DRcloneError, match="symlink"):
        _run(linked_writer.write("safe.bin", b"blocked"))


def test_timeout_is_bounded(tmp_path: Path) -> None:
    writer = _test_writer(tmp_path)
    with pytest.raises(Model3DRcloneError, match="timeout_seconds"):
        RcloneExecutionBinding(
            binary=writer.binding.binary,
            binary_sha256=writer.binding.binary_sha256,
            config=writer.binding.config,
            config_sha256=writer.binding.config_sha256,
            temp_root=writer.binding.temp_root,
            remote_name=writer.binding.remote_name,
            remote_base=writer.binding.remote_base,
            timeout_seconds=3600,
        )


@pytest.mark.parametrize("backend", ["crypt", "union", "alias", "s3crypt"])
def test_only_literal_s3_backend_can_be_attested(backend: str) -> None:
    with pytest.raises(Model3DRcloneError, match="direct s3"):
        OwnerNamespaceAttestation(
            authority="authority",
            container="bucket",
            prefix="",
            backend=backend,  # type: ignore[arg-type]
            attested_by="test-owner",
            owner_attested=True,
        )


def test_owner_attestation_requires_explicit_confirmation() -> None:
    with pytest.raises(Model3DRcloneError, match="owner_attested=True"):
        OwnerNamespaceAttestation(
            authority="authority",
            container="bucket",
            prefix="",
            backend="s3",
            attested_by="test-owner",
            owner_attested=False,
        )


def test_relative_prefix_escape_is_rejected() -> None:
    with pytest.raises(Model3DRcloneError):
        _attestation(prefix="bucket/../other")
