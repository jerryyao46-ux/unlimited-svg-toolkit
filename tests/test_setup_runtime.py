from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest

from ai_svg import setup_runtime as setup
from ai_svg.downloads import SetupPaused


def weight_bytes(payload=b"ABCD"):
    header = json.dumps({"tensor": {"dtype": "U8", "shape": [len(payload)],
                                     "data_offsets": [0, len(payload)]}}).encode()
    return struct.pack("<Q", len(header)) + header + payload


def model_files():
    return {"config.json": b'{"auto_map":{"AutoModel":"modeling_test.Model"}}',
            "tokenizer.json": b'{"model":{}}', "tokenizer_config.json": b'{}',
            "modeling_test.py": b"class Model: pass\n", "model.safetensors": weight_bytes()}


def write_model(root):
    root.mkdir(parents=True, exist_ok=True)
    for name, payload in model_files().items():
        (root / name).write_bytes(payload)


def add_file(tar, name, data):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def make_tar(path, *, malicious=None, bad_link=None, refs=True, other_snapshot=False):
    prefix = "./models--baidu--Unlimited-SVG/"
    with tarfile.open(path, "w") as tar:
        if refs:
            add_file(tar, prefix + "refs/main", b"revision-main\n")
        for index, (name, payload) in enumerate(model_files().items()):
            blob = "blob" + str(index)
            add_file(tar, prefix + "blobs/" + blob, payload)
            info = tarfile.TarInfo(prefix + "snapshots/revision-main/" + name)
            info.type = tarfile.SYMTYPE
            info.linkname = bad_link or "../../blobs/" + blob
            tar.addfile(info)
        if other_snapshot:
            add_file(tar, prefix + "snapshots/other-revision/config.json", b"BAD")
        if malicious:
            add_file(tar, malicious, b"bad")


def test_hf_cache_tar_materializes_only_ref_snapshot_without_links(tmp_path):
    archive = tmp_path / "model.tar"
    make_tar(archive, other_snapshot=True)
    model = tmp_path / "model"
    setup.materialize_hf_cache_tar(archive, tmp_path / "cache", model)
    assert setup._model_ready(model)
    assert all(not p.is_symlink() for p in model.rglob("*"))
    assert (model / "config.json").read_bytes() == model_files()["config.json"]
    assert not (tmp_path / "cache").exists()


@pytest.mark.parametrize("name", ["../outside", "/absolute", "C:/windows/file", "C:drive-relative",
                                  "\\\\server\\share\\file", "safe/../../outside", "safe\\..\\outside",
                                  "safe/file:stream", "NUL.txt", "CON", "safe/trailing."])
def test_safe_path_rejects_unsafe_names(tmp_path, name):
    with pytest.raises(RuntimeError):
        setup._safe_path(tmp_path, name)


@pytest.mark.parametrize("name", ["../outside", "/absolute", "C:/outside", "dir/../../outside"])
def test_tar_rejects_even_unrelated_unsafe_entries(tmp_path, name):
    archive = tmp_path / "model.tar"
    make_tar(archive, malicious=name)
    with pytest.raises(RuntimeError):
        setup.materialize_hf_cache_tar(archive, tmp_path / "cache", tmp_path / "model")
    assert not (tmp_path / "outside").exists()
    assert not list((tmp_path / "model").iterdir())


@pytest.mark.parametrize("link", ["/etc/passwd", "C:/Windows/file", "../../../../outside", "../config.json"])
def test_tar_link_only_resolves_approved_regular_blob(tmp_path, link):
    archive = tmp_path / "model.tar"
    make_tar(archive, bad_link=link)
    with pytest.raises(RuntimeError):
        setup.materialize_hf_cache_tar(archive, tmp_path / "cache", tmp_path / "model")


def test_tar_requires_refs_not_random_snapshot(tmp_path):
    archive = tmp_path / "model.tar"
    make_tar(archive, refs=False)
    with pytest.raises(RuntimeError, match="refs/main"):
        setup.materialize_hf_cache_tar(archive, tmp_path / "cache", tmp_path / "model")


@pytest.mark.parametrize("missing", ["tokenizer.json", "tokenizer_config.json", "modeling_test.py", "config.json"])
def test_incomplete_model_not_ready(tmp_path, missing):
    write_model(tmp_path)
    (tmp_path / missing).unlink()
    assert not setup._model_ready(tmp_path)


@pytest.mark.parametrize("payload", [b"", b"fake", struct.pack("<Q", 10**12), weight_bytes()[:-1]])
def test_truncated_safetensors_not_ready(tmp_path, payload):
    write_model(tmp_path)
    (tmp_path / "model.safetensors").write_bytes(payload)
    assert not setup._model_ready(tmp_path)


def test_manifest_detects_same_size_corruption_and_honors_pause(tmp_path):
    write_model(tmp_path)
    setup._write_manifest(tmp_path, "fixture")
    assert setup._model_ready(tmp_path)
    event = threading.Event()
    event.set()
    with pytest.raises(SetupPaused):
        setup._model_ready(tmp_path, cancel_event=event)
    item = tmp_path / "model.safetensors"
    item.write_bytes(item.read_bytes()[:-1] + b"!")
    assert not setup._model_ready(tmp_path)


def test_promote_keeps_old_model(tmp_path):
    old, staged = tmp_path / "model", tmp_path / "staging"
    old.mkdir()
    (old / "old").write_text("old")
    write_model(staged)
    setup._promote(staged, old)
    assert setup._model_ready(old)
    backups = list(tmp_path.glob("model.backup-*"))
    assert len(backups) == 1
    assert (backups[0] / "old").read_text() == "old"


def test_capacity_check_precedes_extraction(tmp_path, monkeypatch):
    archive = tmp_path / "model.tar"
    make_tar(archive)
    monkeypatch.setattr(setup.shutil, "disk_usage", lambda _: type("Space", (), {"free": 0})())
    with pytest.raises(RuntimeError, match="磁盘空间不足"):
        setup.materialize_hf_cache_tar(archive, tmp_path / "cache", tmp_path / "model")
    assert not list((tmp_path / "model").iterdir())


def test_parser_defaults_official_hf_and_no_python_requirement():
    args = setup.build_parser().parse_args([])
    assert args.source == "hf"
    assert args.python is None
    assert args.uv is None


def test_runtime_env_stays_inside_selected_asset_root(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "external-path")
    monkeypatch.setenv("VIRTUAL_ENV", "external-venv")
    env = setup._runtime_env(tmp_path)
    for name in ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_PYTHON_BIN_DIR", "UV_TOOL_DIR", "HF_HOME", "TEMP"):
        assert tmp_path in Path(env[name]).parents
    assert "PYTHONPATH" not in env
    assert "VIRTUAL_ENV" not in env
    assert env["UV_PYTHON_PREFERENCE"] == "only-managed"


def test_existing_partial_venv_repaired_not_skipped(tmp_path, monkeypatch):
    executable = tmp_path / ".venv-svg-hf" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    uv = tmp_path / "uv.exe"
    uv.write_bytes(b"fixture")
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(setup, "_run", run)
    monkeypatch.setattr(setup, "_check_space", lambda *args: None)
    setup.setup_venv(tmp_path, str(uv))
    assert any("install" in cmd and "torch==2.6.0" in cmd for cmd in calls)
    assert any("install" in cmd and "transformers==4.46.3" in cmd for cmd in calls)
    assert any("--reinstall" in cmd for cmd in calls if "torch==2.6.0" in cmd)
    assert any("--reinstall-package" in cmd for cmd in calls if "transformers==4.46.3" in cmd)
    assert calls[-1][-1] == setup.RUNTIME_CHECK
    assert all("--user" not in cmd for cmd in calls)


def test_healthy_runtime_skips_all_installs(tmp_path, monkeypatch):
    executable = tmp_path / ".venv-svg-hf" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    uv = tmp_path / "uv.exe"
    uv.write_bytes(b"fixture")
    calls = []
    monkeypatch.setattr(setup, "_run", lambda cmd, **kwargs: calls.append(cmd))
    setup.setup_venv(tmp_path, str(uv))
    assert len(calls) == 2


def test_process_logs_are_forwarded(capsys):
    events = []
    setup._run([sys.executable, "-c", "print('child stdout'); import sys; print('child stderr',file=sys.stderr)"],
               progress=events.append)
    out = capsys.readouterr().out
    assert "child stdout" in out and "child stderr" in out
    assert any(e["message"] == "child stdout" for e in events)


def test_pause_kills_only_owned_process(tmp_path):
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    event = threading.Event()
    timer = threading.Timer(0.3, event.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(SetupPaused):
            setup._run([sys.executable, "-u", "-c", "import time; print('started'); time.sleep(60)"],
                       cancel_event=event)
        assert time.monotonic() - started < 10
        assert unrelated.poll() is None
    finally:
        timer.cancel()
        unrelated.terminate()
        unrelated.wait(timeout=5)


def test_main_skip_steps_no_system_python_or_global_env_mutation(tmp_path, monkeypatch):
    monkeypatch.setenv("UNLIMITED_SVG_ROOT", "unchanged")
    events = []
    assert setup.main(["--asset-root", str(tmp_path), "--skip-venv", "--skip-download"],
                      progress=events.append) == 0
    assert os.environ["UNLIMITED_SVG_ROOT"] == "unchanged"
    assert events[-1]["phase"] == "complete"


def test_lock_excludes_second_install_and_releases(tmp_path):
    with setup._installation_lock(tmp_path):
        with pytest.raises(RuntimeError, match="已有安装任务"):
            with setup._installation_lock(tmp_path):
                pass
    with setup._installation_lock(tmp_path):
        pass


def test_hf_metadata_direct_download_without_sdk_and_revision_pinned(tmp_path, monkeypatch):
    payloads = model_files()
    revision = "a" * 40
    siblings = []
    for name, value in payloads.items():
        entry = {"rfilename": name, "size": len(value)}
        if name.endswith(".safetensors"):
            entry["lfs"] = {"size": len(value), "sha256": hashlib.sha256(value).hexdigest()}
        else:
            entry["blobId"] = hashlib.sha1(b"blob " + str(len(value)).encode() + b"\0" + value).hexdigest()
        siblings.append(entry)
    monkeypatch.setattr(setup, "fetch_json", lambda *a, **k: {"sha": revision, "siblings": siblings})
    calls = []

    def download(url, target, **kwargs):
        assert "/resolve/" + revision + "/" in url
        calls.append(url)
        target.write_bytes(payloads[target.name])
        return target

    monkeypatch.setattr(setup, "download_file", download)
    model = setup.download_hub_model(tmp_path)
    assert setup._model_ready(model)
    assert (model / setup.MANIFEST).is_file()
    assert len(calls) == len(payloads)
    setup.download_hub_model(tmp_path)
    assert len(calls) == len(payloads)


def test_hf_malicious_metadata_paths_fail_before_download(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "fetch_json", lambda *a, **k: {
        "sha": "a" * 40, "siblings": [{"rfilename": "../../escaped.py", "size": 1}]})
    with pytest.raises(RuntimeError, match="不安全"):
        setup.download_hub_model(tmp_path)


def test_missing_relative_code_dependency_not_ready(tmp_path):
    write_model(tmp_path)
    (tmp_path / "modeling_test.py").write_text("from .absent import Model\n")
    assert not setup._model_ready(tmp_path)


def test_model_code_never_executes_during_validation(tmp_path):
    write_model(tmp_path)
    (tmp_path / "modeling_test.py").write_text("raise RuntimeError('do not execute')\nclass Model: pass\n")
    assert setup._model_ready(tmp_path)
