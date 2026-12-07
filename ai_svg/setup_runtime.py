"""Explicit, portable runtime installation for source and frozen GUI builds.

No downloads happen at import/startup. Python, packages and every cache belong
to the selected asset root; the application never installs into system Python.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import json
import ntpath
import os
import posixpath
import queue
import re
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path, PurePosixPath
from typing import Iterable

try:
    from . import paths
    from .downloads import (SetupPaused, check_cancel, download_file, emit,
                            fetch_json, sha256_file)
except ImportError:  # direct script execution
    import paths  # type: ignore
    from downloads import (SetupPaused, check_cancel, download_file, emit,
                           fetch_json, sha256_file)

DEFAULT_GITHUB_REPO = "etiennescheid/Unlimited-SVG-Model"
DEFAULT_GITHUB_TAG = "unlimited-svg-v1"
MODEL_REPO = "baidu/Unlimited-SVG"
PART_PREFIX = "unlimited-svg.tar.part-"
PINNED_PARTS = {
    "00": ("9b5fdc12449a364e58b2e0a128172662b84a4da3ceb27722c1ea0856abf8a780", 1992294400),
    "01": ("9fe7bd00b994f82c02020db5788f87e3e1090642e8bbacb2941acccd3222304f", 1992294400),
    "02": ("1b9cfa6415fc91d5e0ce74e7fd2b9b8499fc4b3237b463eaa773a8115cb53245", 1992294400),
    "03": ("29ca96861d870c17d1b6a723fb9e9d932c680785d6b156f3f8c1ff1e9a157f02", 713011200),
}
MANIFEST = ".unlimited-svg-manifest.json"
RUNTIME_CHECK = (
    "import sys; assert sys.version_info[:2]==(3,12); "
    "import torch,torchvision,transformers,tokenizers,safetensors,PIL,einops,addict,easydict,accelerate; "
    "assert torch.__version__.split('+')[0]=='2.6.0'; "
    "assert torchvision.__version__.split('+')[0]=='0.21.0'; "
    "assert transformers.__version__=='4.46.3'; "
    "assert tokenizers.__version__=='0.20.3'; "
    "assert safetensors.__version__=='0.5.3'; "
    "print('runtime imports and versions OK')"
)


def _stop_process_tree(process: subprocess.Popen) -> None:
    """Terminate only the process group/tree created by this setup operation."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        # /PID scopes the tree; no process-name kill can touch another task.
        killer = subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if killer.stdout.strip():
            print(killer.stdout.rstrip(), flush=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            process.kill()
        process.wait(timeout=5)


def _run(cmd: list[str], *, env: dict[str, str] | None = None, progress=None,
         cancel_event=None, timeout: float | None = None) -> None:
    check_cancel(cancel_event)
    print("[RUN]", " ".join(cmd), flush=True)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    process = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace", bufsize=1,
                               creationflags=creationflags, start_new_session=os.name != "nt")
    lines: queue.Queue = queue.Queue()

    def read_output():
        try:
            assert process.stdout is not None
            for line in process.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    reader = threading.Thread(target=read_output, daemon=True, name="setup-process-output")
    reader.start()
    started = time.monotonic()
    done = False
    try:
        while not done or process.poll() is None:
            check_cancel(cancel_event)
            if timeout and time.monotonic() - started > timeout:
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                line = lines.get(timeout=0.1)
            except queue.Empty:
                continue
            if line is None:
                done = True
            else:
                print(line.rstrip(), flush=True)
                emit(progress, "runtime", line.rstrip())
        returncode = process.wait()
        if returncode:
            raise subprocess.CalledProcessError(returncode, cmd)
    except BaseException:
        _stop_process_tree(process)
        raise
    finally:
        reader.join(timeout=3)
        if process.stdout is not None and not reader.is_alive():
            process.stdout.close()


def _uv_command(explicit: str | None = None) -> str:
    bundled = paths.resource_path("tools/uv.exe" if os.name == "nt" else "tools/uv")
    if explicit:
        resolved = Path(explicit).expanduser()
        if resolved.is_file():
            return str(resolved.resolve())
        raise RuntimeError(f"指定的 uv 程序不存在: {explicit}")
    if bundled.is_file():
        return str(bundled.resolve())
    # The Windows release always carries uv; do not silently use system Python.
    if os.name != "nt" and not getattr(sys, "frozen", False):
        found = shutil.which("uv")
        if found:
            return found
    raise RuntimeError("缺少独立 uv 运行器；请使用包含 tools/uv.exe 的完整发行包，或 --uv 指定 uv。")


def _runtime_env(asset_root: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "CONDA_PREFIX", "UV_PYTHON", "UV_PROJECT_ENVIRONMENT",
                "UV_SYSTEM_PYTHON", "UV_TARGET", "UV_PREFIX", "PIP_TARGET", "PIP_PREFIX", "PIP_USER"):
        env.pop(key, None)
    internal = {
        "UV_CACHE_DIR": asset_root / ".uv-cache",
        "UV_PYTHON_INSTALL_DIR": asset_root / ".uv-python",
        "UV_PYTHON_BIN_DIR": asset_root / ".uv-bin",
        "UV_TOOL_DIR": asset_root / ".uv-tools",
        "UV_TOOL_BIN_DIR": asset_root / ".uv-bin",
        "HF_HOME": asset_root / ".hf-cache",
        "PIP_CACHE_DIR": asset_root / ".pip-cache",
        "TMP": asset_root / ".tmp",
        "TEMP": asset_root / ".tmp",
        "TMPDIR": asset_root / ".tmp",
    }
    for key, directory in internal.items():
        _safe_path(asset_root, str(directory.relative_to(asset_root)))
        directory.mkdir(parents=True, exist_ok=True)
        env[key] = str(directory)
    env.update(UV_PYTHON_PREFERENCE="only-managed", UV_PYTHON_DOWNLOADS="automatic",
               UV_NO_CONFIG="1", UV_NO_PROGRESS="1", PYTHONNOUSERSITE="1",
               PIP_DISABLE_PIP_VERSION_CHECK="1")
    return env


def _check_space(root: Path, needed: int, message: str) -> None:
    free = shutil.disk_usage(root).free
    reserve = 256 * 1024 * 1024
    if free < needed + reserve:
        raise RuntimeError(f"磁盘空间不足（{message}）：需要约 {(needed + reserve)/2**30:.2f} GiB，"
                           f"可用 {free/2**30:.2f} GiB；请选择更大的安装目录。")


def setup_venv(asset_root: Path, uv: str | None = None, *, progress=None, cancel_event=None) -> Path:
    uv = _uv_command(uv)
    env = _runtime_env(asset_root)
    venv_dir = _safe_path(asset_root, ".venv-svg-hf")
    venv_python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    repair = venv_python.is_file()
    managed_root = str((asset_root / ".uv-python").resolve())
    ownership_check = (
        "import sys; from pathlib import Path; "
        "assert sys.version_info[:2] == (3,12); "
        f"assert Path({managed_root!r}) in Path(sys.base_prefix).resolve().parents"
    )
    if venv_python.is_file():
        try:
            _run([str(venv_python), "-c", ownership_check], env=env,
                 cancel_event=cancel_event, timeout=30)
            _run([str(venv_python), "-c", RUNTIME_CHECK], env=env, progress=progress,
                 cancel_event=cancel_event, timeout=90)
            emit(progress, "runtime", "推理环境已校验，跳过安装")
            return venv_python
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            print("[SETUP] 现有环境不完整，继续修复依赖。", flush=True)
    _check_space(asset_root, 8 * 1024**3, "Python 与 CUDA 推理依赖")
    emit(progress, "runtime", "安装独立 Python 3.12（仅写入所选目录）")
    _run([uv, "python", "install", "3.12", "--no-progress"], env=env,
         progress=progress, cancel_event=cancel_event)
    if not venv_python.is_file():
        # uv --allow-existing repairs interrupted venv creation without erasing
        # another directory or relying on a globally installed interpreter.
        _run([uv, "venv", str(venv_dir), "--python", "3.12", "--managed-python", "--allow-existing"],
             env=env, progress=progress, cancel_event=cancel_event)
    else:
        try:
            _run([str(venv_python), "-c", ownership_check],
                 env=env, cancel_event=cancel_event, timeout=30)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            backup = asset_root / (".venv-svg-hf.backup-" + uuid.uuid4().hex[:12])
            venv_dir.rename(backup)
            print(f"[SETUP] 原环境保留: {backup}", flush=True)
            _run([uv, "venv", str(venv_dir), "--python", "3.12", "--managed-python"],
                 env=env, progress=progress, cancel_event=cancel_event)
    _run([str(venv_python), "-c", ownership_check], env=env,
         cancel_event=cancel_event, timeout=30)
    # Installed metadata may survive an interrupted/corrupt wheel extraction.
    # Merely resolving already-satisfied versions would leave those files broken.
    reinstall = ["--reinstall"] if repair else []
    emit(progress, "runtime", "安装/修复 PyTorch CUDA 12.4")
    _run([uv, "pip", "install", *reinstall, "--python", str(venv_python), "--index-url",
          "https://download.pytorch.org/whl/cu124", "torch==2.6.0", "torchvision==0.21.0"],
         env=env, progress=progress, cancel_event=cancel_event)
    emit(progress, "runtime", "安装/修复 Transformers 与推理依赖")
    # Do not reinstall torch from the PyPI index in this second phase: preserve
    # the CUDA wheel selected above while repairing the inference dependency tree.
    repair_packages = ("transformers", "tokenizers", "safetensors", "pillow", "einops", "addict",
                       "easydict", "accelerate", "huggingface-hub", "hf-xet", "requests", "packaging",
                       "pyyaml", "regex", "tqdm", "psutil", "certifi", "charset-normalizer", "idna", "urllib3")
    repair_flags = [flag for package in repair_packages for flag in ("--reinstall-package", package)] if repair else []
    _run([uv, "pip", "install", *repair_flags, "--python", str(venv_python), "transformers==4.46.3",
          "tokenizers==0.20.3", "safetensors==0.5.3", "pillow", "einops", "addict",
          "easydict", "accelerate", "huggingface_hub", "requests"],
         env=env, progress=progress, cancel_event=cancel_event)
    _run([str(venv_python), "-c", RUNTIME_CHECK], env=env, progress=progress,
         cancel_event=cancel_event, timeout=90)
    return venv_python


def _safe_path(root: Path, name: str) -> Path:
    """Reject unsafe input instead of silently removing traversal segments."""
    normalized = name.replace("\\", "/")
    drive, _ = ntpath.splitdrive(normalized)
    parts = normalized.split("/")
    if not name or "\x00" in name or drive or normalized.startswith("/") or ".." in parts:
        raise RuntimeError(f"不安全的路径: {name!r}")
    components = [p for p in parts if p not in ("", ".")]
    if not components:
        raise RuntimeError(f"空文件路径: {name!r}")
    reserved = {"CON", "PRN", "AUX", "NUL", *("COM" + str(i) for i in range(1, 10)),
                *("LPT" + str(i) for i in range(1, 10))}
    if any(any(c in p for c in '<>:"|?*') or p.endswith((" ", ".")) or p.split(".")[0].upper() in reserved
           or any(ord(c) < 32 for c in p) for p in components):
        raise RuntimeError(f"不安全的 Windows 文件名: {name!r}")
    destination = root.joinpath(*components)
    resolved_root = root.resolve()
    if resolved_root not in destination.resolve().parents:
        raise RuntimeError(f"路径越界: {name!r}")
    current = root
    for component in components:
        current = current / component
        if current.is_symlink():
            raise RuntimeError(f"路径包含符号链接: {name!r}")
    return destination


def _copy_stream(source, output, *, cancel_event=None, progress=None, filename="", total=0):
    count = 0
    last_emit = 0.0
    while True:
        check_cancel(cancel_event)
        chunk = source.read(4 * 1024 * 1024)
        if not chunk:
            break
        output.write(chunk)
        count += len(chunk)
        if time.monotonic() - last_emit >= 0.2:
            emit(progress, "extract", f"处理 {filename}", filename=filename,
                 downloaded=count, total=total)
            last_emit = time.monotonic()
    return count


def materialize_hf_cache_tar(archive_path: Path, cache_root: Path, model_dir: Path,
                             *, progress=None, cancel_event=None) -> None:
    """Copy only refs/main's snapshot; archive links never become OS links.

    All archive member names are checked, including unrelated entries. Approved
    HF snapshot links may reference only regular blobs in the same cache repo.
    """
    del cache_root  # retained API compatibility; no extra multi-GB blob copy
    model_dir.mkdir(parents=True, exist_ok=True)
    prefix = "models--baidu--Unlimited-SVG"
    with tarfile.open(archive_path, "r:*") as tar:
        members = {}
        case_names = set()
        for member in tar:
            check_cancel(cancel_event)
            # A conventional tar root entry contains no data and is harmless.
            if member.isdir() and member.name in (".", "./"):
                continue
            _safe_path(model_dir, member.name)
            name = str(PurePosixPath(member.name.replace("\\", "/")))
            if name.casefold() in case_names:
                raise RuntimeError(f"压缩包存在重复路径: {name}")
            if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                raise RuntimeError(f"压缩包包含特殊文件: {name}")
            members[name] = member
            case_names.add(name.casefold())
        refs = [name for name in members if name.endswith(prefix + "/refs/main")]
        if len(refs) != 1:
            raise RuntimeError("压缩包必须包含唯一的 models--baidu--Unlimited-SVG/refs/main")
        reference = members[refs[0]]
        if not reference.isfile() or not 0 < reference.size <= 256:
            raise RuntimeError("压缩包 refs/main 格式错误")
        ref_stream = tar.extractfile(reference)
        assert ref_stream is not None
        with ref_stream:
            revision = ref_stream.read(257).decode("ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", revision):
            raise RuntimeError("压缩包 refs/main 的 revision 无效")
        base = refs[0][:-len("refs/main")]
        snapshot = base + "snapshots/" + revision + "/"
        selected = []
        for name, member in members.items():
            if not name.startswith(snapshot) or member.isdir():
                continue
            relative = name[len(snapshot):]
            destination = _safe_path(model_dir, relative)
            payload = member
            if member.issym() or member.islnk():
                link = member.linkname.replace("\\", "/")
                if ntpath.splitdrive(link)[0] or link.startswith("/") or "\x00" in link:
                    raise RuntimeError(f"快照链接目标越界: {name}")
                target = (posixpath.normpath(posixpath.join(posixpath.dirname(name), link))
                          if member.issym() else str(PurePosixPath(link)))
                if not target.startswith(base + "blobs/") or "/" in target[len(base + "blobs/"):]:
                    raise RuntimeError(f"快照链接仅可指向同一仓库 blob: {name}")
                payload = members.get(target)
                if payload is None or not payload.isfile():
                    raise RuntimeError(f"快照链接缺少普通 blob: {name}")
            if not payload.isfile():
                raise RuntimeError(f"快照文件类型错误: {name}")
            selected.append((payload, destination))
        if not selected:
            raise RuntimeError("refs/main 指定的快照为空")
        _check_space(model_dir, sum(member.size for member, _ in selected), "模型解包")
        for member, destination in selected:
            check_cancel(cancel_event)
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise RuntimeError(f"读取压缩包文件失败: {member.name}")
            with source, destination.open("wb") as output:
                copied = _copy_stream(source, output, cancel_event=cancel_event, progress=progress,
                                      filename=destination.name, total=member.size)
            if copied != member.size:
                raise RuntimeError(f"压缩包文件短读: {member.name}")
    print(f"[EXTRACT] 已物化 snapshot={revision}，{len(selected)} 个普通文件", flush=True)


def _validate_model(model_dir: Path) -> None:
    """Structural validation before publication, without importing remote code."""
    configs = {}
    for name in ("config.json", "tokenizer.json", "tokenizer_config.json"):
        item = _safe_path(model_dir, name)
        if not item.is_file() or item.stat().st_size == 0:
            raise RuntimeError(f"模型缺少 {name}")
        value = json.loads(item.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise RuntimeError(f"模型 {name} 应为 JSON 对象")
        configs[name] = value
    for config in configs.values():
        mappings = config.get("auto_map", {})
        if not isinstance(mappings, dict):
            raise RuntimeError("模型 auto_map 应为 JSON 对象")
        for mapping in mappings.values():
            for entry in mapping if isinstance(mapping, list) else [mapping]:
                if entry is None:
                    continue
                if not isinstance(entry, str) or "." not in entry:
                    raise RuntimeError("模型 auto_map 无效")
                module = entry.split("--")[-1].rsplit(".", 1)[0].replace(".", "/") + ".py"
                code = _safe_path(model_dir, module)
                if not code.is_file() or not code.stat().st_size:
                    raise RuntimeError(f"缺少模型代码: {module}")
    # Check code syntax and local relative module dependencies without executing
    # the downloaded model's trust_remote_code implementation.
    for code in model_dir.rglob("*.py"):
        _safe_path(model_dir, str(code.relative_to(model_dir)))
        tree = ast.parse(code.read_text(encoding="utf-8"), filename=code.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level and node.module:
                parent = code.parent
                for _ in range(node.level - 1):
                    parent = parent.parent
                if parent != model_dir and model_dir not in parent.parents:
                    raise RuntimeError(f"模型代码相对导入越界: {code.name}")
                imported = parent.joinpath(*node.module.split("."))
                if not imported.with_suffix(".py").is_file() and not (imported / "__init__.py").is_file():
                    raise RuntimeError(f"模型代码缺少相对模块: {node.module}")
    weights = sorted(model_dir.glob("*.safetensors"))
    index_path = model_dir / "model.safetensors.index.json"
    if index_path.is_file():
        index = json.loads(index_path.read_text(encoding="utf-8"))
        shards = set(index.get("weight_map", {}).values())
        if not shards:
            raise RuntimeError("safetensors 分片索引为空")
        weights = [_safe_path(model_dir, name) for name in sorted(shards)]
    if not weights:
        raise RuntimeError("模型缺少 safetensors 权重")
    for weight in weights:
        if weight.is_symlink() or not weight.is_file():
            raise RuntimeError(f"权重文件缺失: {weight.name}")
        size = weight.stat().st_size
        with weight.open("rb") as handle:
            head = handle.read(8)
            if len(head) != 8:
                raise RuntimeError(f"权重头短读: {weight.name}")
            header_size = struct.unpack("<Q", head)[0]
            if not 2 <= header_size <= min(100_000_000, size - 8):
                raise RuntimeError(f"权重头大小无效: {weight.name}")
            data = json.loads(handle.read(header_size))
        if not isinstance(data, dict):
            raise RuntimeError(f"权重头格式无效: {weight.name}")
        intervals = []
        dtype_sizes = {"BOOL": 1, "U8": 1, "I8": 1, "F8_E4M3": 1, "F8_E5M2": 1,
                       "F8_E4M3FN": 1, "U16": 2, "I16": 2, "F16": 2, "BF16": 2,
                       "U32": 4, "I32": 4, "F32": 4, "U64": 8, "I64": 8, "F64": 8}
        for key, tensor in data.items():
            if key == "__metadata__":
                continue
            offsets = tensor["data_offsets"]
            if (not isinstance(offsets, list) or len(offsets) != 2 or
                    any(type(v) is not int for v in offsets) or not 0 <= offsets[0] <= offsets[1]):
                raise RuntimeError(f"权重偏移无效: {weight.name}")
            shape = tensor.get("shape")
            element_size = dtype_sizes.get(tensor.get("dtype"))
            if (not isinstance(shape, list) or len(shape) > 64 or element_size is None or
                    any(type(v) is not int or v < 0 for v in shape)):
                raise RuntimeError(f"权重 dtype/shape 无效: {weight.name}")
            tensor_size = element_size
            for dimension in shape:
                tensor_size *= dimension
            if offsets[1] - offsets[0] != tensor_size:
                raise RuntimeError(f"权重张量大小与 shape 不一致: {weight.name}")
            intervals.append(tuple(offsets))
        intervals.sort()
        cursor = 0
        for begin, end in intervals:
            if begin != cursor:
                raise RuntimeError(f"权重存在缺口或重叠: {weight.name}")
            cursor = end
        if not intervals or cursor <= 0 or 8 + header_size + cursor != size:
            raise RuntimeError(f"权重载荷不完整: {weight.name}")


def _model_ready(model_dir: Path, *, progress=None, cancel_event=None) -> bool:
    try:
        _validate_model(model_dir)
        manifest_path = model_dir / MANIFEST
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            files = manifest["files"]
            if not isinstance(files, dict) or not files:
                return False
            actual_files = {str(p.relative_to(model_dir)).replace("\\", "/")
                            for p in model_dir.rglob("*") if p.is_file() and p.name != MANIFEST}
            if set(files) != actual_files:
                return False
            for name, expected in files.items():
                check_cancel(cancel_event)
                target = _safe_path(model_dir, name)
                if target.stat().st_size != expected["size"] or sha256_file(
                        target, cancel_event=cancel_event, progress=progress) != expected["sha256"]:
                    return False
        # Existing pre-manifest installations still get all structural checks.
        return True
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, SyntaxError, struct.error):
        return False


def _write_manifest(model_dir: Path, source: str, *, progress=None, cancel_event=None) -> None:
    _validate_model(model_dir)
    files = {}
    for item in sorted(model_dir.rglob("*")):
        check_cancel(cancel_event)
        if item.is_file() and item.name != MANIFEST:
            name = str(item.relative_to(model_dir)).replace("\\", "/")
            _safe_path(model_dir, name)
            files[name] = {"size": item.stat().st_size,
                           "sha256": sha256_file(item, progress=progress, cancel_event=cancel_event)}
    (model_dir / MANIFEST).write_text(json.dumps({"source": source, "files": files}, indent=2), encoding="utf-8")


def _promote(staging: Path, model_dir: Path, *, cancel_event=None) -> None:
    check_cancel(cancel_event)
    backup = None
    if model_dir.exists():
        backup = model_dir.with_name("model.backup-" + uuid.uuid4().hex[:12])
        model_dir.rename(backup)
    try:
        staging.rename(model_dir)
    except BaseException:
        if backup is not None:
            backup.rename(model_dir)
        raise
    if backup is not None:
        print(f"[SETUP] 原模型保留: {backup}", flush=True)


def download_github_model(asset_root: Path, *, repo=DEFAULT_GITHUB_REPO,
                          tag=DEFAULT_GITHUB_TAG, keep_archive=False, force=False,
                          progress=None, cancel_event=None) -> Path:
    model_dir = _safe_path(asset_root, "model")
    if not force and (model_dir / MANIFEST).is_file() and _model_ready(
            model_dir, progress=progress, cancel_event=cancel_event):
        emit(progress, "model", "完整模型已校验，跳过下载")
        return model_dir
    if (repo, tag) != (DEFAULT_GITHUB_REPO, DEFAULT_GITHUB_TAG):
        raise RuntimeError("此 GitHub 下载器仅接受已固定 SHA256 的 Unlimited-SVG 发布版本")
    base_url = f"https://github.com/{repo}/releases/download/{tag}"
    print(f"[SETUP] 第三方 GitHub 镜像（非百度官方）: {repo}@{tag}；分卷使用内置 SHA256。", flush=True)
    emit(progress, "model", "第三方 GitHub 镜像；下载四个固定校验分卷")
    parts_dir = _safe_path(asset_root, "downloads")
    parts_dir.mkdir(parents=True, exist_ok=True)
    total = sum(size for _, size in PINNED_PARTS.values())
    existing_bytes = 0
    for index, (_, size) in PINNED_PARTS.items():
        target = parts_dir / (PART_PREFIX + index)
        partial = target.with_name(target.name + ".part")
        local = target.stat().st_size if target.is_file() else 0
        local += partial.stat().st_size if partial.is_file() else 0
        existing_bytes += min(local, size)
    # Parts + merged archive + flattened model coexist until verified promotion.
    _check_space(asset_root, total * 3 - existing_bytes, "分卷、合并包及模型暂存")
    part_paths = []
    for index, (digest, size) in PINNED_PARTS.items():
        name = PART_PREFIX + index
        target = parts_dir / name
        download_file(base_url + "/" + name, target, expected_sha256=digest,
                      expected_size=size, progress=progress, cancel_event=cancel_event)
        part_paths.append(target)
    archive_path = parts_dir / "unlimited-svg.tar"
    merging = parts_dir / "unlimited-svg.tar.merging"
    with merging.open("wb") as output:
        for part in part_paths:
            with part.open("rb") as source:
                _copy_stream(source, output, cancel_event=cancel_event, progress=progress,
                             filename=part.name, total=part.stat().st_size)
    check_cancel(cancel_event)
    os.replace(merging, archive_path)
    staging = _safe_path(asset_root, ".model-staging-github-" + uuid.uuid4().hex[:12])
    staging.mkdir()
    materialize_hf_cache_tar(archive_path, asset_root / ".model-cache", staging,
                             progress=progress, cancel_event=cancel_event)
    _write_manifest(staging, base_url, progress=progress, cancel_event=cancel_event)
    _promote(staging, model_dir, cancel_event=cancel_event)
    if not keep_archive:
        # Only precisely named files created by this downloader are removed.
        archive_path.unlink()
        for part in part_paths:
            part.unlink()
    return model_dir


def download_hub_model(asset_root: Path, venv_python: Path | None = None, *, source="hf",
                        hf_mirror=None, force=False, progress=None, cancel_event=None) -> Path:
    del venv_python  # compatibility: HTTP download has no Python/SDK prerequisite
    model_dir = _safe_path(asset_root, "model")
    if not force and (model_dir / MANIFEST).is_file() and _model_ready(
            model_dir, progress=progress, cancel_event=cancel_event):
        emit(progress, "model", "完整模型已校验，跳过下载")
        return model_dir
    if source not in ("hf", "hf-mirror", "auto"):
        raise RuntimeError(f"未实现的模型来源: {source}")
    endpoint = (hf_mirror or "https://hf-mirror.com") if source == "hf-mirror" else "https://huggingface.co"
    endpoint = endpoint.rstrip("/")
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.query or parsed.fragment:
        raise RuntimeError("模型服务地址必须是 HTTPS 根地址")
    message = ("百度官方 Hugging Face 模型仓库" if source != "hf-mirror" else
               "第三方 Hugging Face 镜像（非百度官方）")
    print(f"[SETUP] {message}: {endpoint}/{MODEL_REPO}", flush=True)
    emit(progress, "metadata", message + "：读取固定 revision 与文件清单")
    metadata = fetch_json(endpoint + "/api/models/" + MODEL_REPO + "?blobs=true",
                          progress=progress, cancel_event=cancel_event)
    revision = metadata.get("sha", "")
    if not re.fullmatch(r"[a-fA-F0-9]{40,64}", revision):
        raise RuntimeError("模型服务未返回固定提交 SHA")
    staging = _safe_path(asset_root, ".model-staging-hf-" + revision)
    staging.mkdir(parents=True, exist_ok=True)
    files = []
    case_names = set()
    for item in metadata.get("siblings", []):
        name = item.get("rfilename", "")
        target = _safe_path(staging, name)
        if name.casefold() in case_names:
            raise RuntimeError(f"模型元数据包含重复文件名: {name}")
        case_names.add(name.casefold())
        if name == MANIFEST or name.endswith((".part", ".part.json")):
            raise RuntimeError(f"模型文件名与安装器状态文件冲突: {name}")
        # Repo docs/previews are optional, not inference inputs. Download model
        # JSON, code, tokenizer assets and the safetensors weights only.
        if target.suffix.lower() not in (".json", ".py", ".safetensors", ".model", ".txt", ".tiktoken"):
            continue
        lfs = item.get("lfs") or {}
        size = lfs.get("size", item.get("size"))
        if type(size) is not int or size < 0:
            raise RuntimeError(f"文件缺少可靠大小信息: {name}")
        digest = lfs.get("sha256")
        if lfs and not re.fullmatch(r"[0-9a-fA-F]{64}", digest or ""):
            raise RuntimeError(f"LFS 文件缺少 SHA256: {name}")
        if target.suffix == ".safetensors" and not digest:
            raise RuntimeError(f"权重缺少 SHA256: {name}")
        git_hash = None if digest else item.get("blobId")
        if not digest and not re.fullmatch(r"[0-9a-fA-F]{40}", git_hash or ""):
            raise RuntimeError(f"非 LFS 文件缺少 Git blob SHA1: {name}")
        files.append((name, target, size, digest, git_hash))
    names = {name for name, *_ in files}
    if not {"config.json", "tokenizer.json", "tokenizer_config.json"} <= names or not any(
            name.endswith(".safetensors") for name in names):
        raise RuntimeError("模型仓库文件清单不完整")
    existing = 0
    for _, target, size, _, _ in files:
        partial = target.with_name(target.name + ".part")
        # Both completed and partial bytes already consume space on this disk.
        local = target.stat().st_size if target.is_file() else 0
        local += partial.stat().st_size if partial.is_file() else 0
        existing += min(local, size)
    _check_space(asset_root, sum(size for _, _, size, _, _ in files) - existing, "模型暂存下载")
    for name, target, size, digest, git_hash in sorted(files, key=lambda row: row[2]):
        url = endpoint + "/" + MODEL_REPO + "/resolve/" + revision + "/" + urllib.parse.quote(name, safe="/")
        download_file(url, target, expected_sha256=digest, expected_git_sha1=git_hash, expected_size=size,
                      progress=progress, cancel_event=cancel_event)
    _write_manifest(staging, endpoint + "/" + MODEL_REPO + "/tree/" + revision,
                    progress=progress, cancel_event=cancel_event)
    _promote(staging, model_dir, cancel_event=cancel_event)
    return model_dir


@contextlib.contextmanager
def _installation_lock(root: Path):
    """OS releases this advisory lock after crash; no stale PID-file deletion."""
    lock_path = root / ".setup.lock"
    if lock_path.is_symlink():
        raise RuntimeError("安装锁路径是符号链接")
    with lock_path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("该目录已有安装任务运行，请先暂停该任务。") from exc
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="UnlimitedSVG.exe --setup",
                                     description="按需下载模型并安装目录内独立 Python 运行时")
    parser.add_argument("--source", choices=("hf", "github", "auto", "hf-mirror"), default="hf",
                        help="默认 hf（百度官方 Hugging Face 仓库）；github/hf-mirror 为第三方镜像")
    parser.add_argument("--asset-root", type=Path, default=None, help="模型、Python、依赖和缓存所在目录")
    parser.add_argument("--uv", default=None, help="可选独立 uv 可执行文件路径；发行包已内置")
    parser.add_argument("--python", default=None, help=argparse.SUPPRESS)  # old launch scripts; no system Python used
    parser.add_argument("--github-repo", default=DEFAULT_GITHUB_REPO)
    parser.add_argument("--github-tag", default=DEFAULT_GITHUB_TAG)
    parser.add_argument("--hf-mirror", default=None)
    parser.add_argument("--skip-venv", action="store_true")
    parser.add_argument("--skip-download", action="store_true")
    parser.add_argument("--keep-archive", action="store_true")
    parser.add_argument("--force", action="store_true")
    return parser


def main(argv: Iterable[str] | None = None, *, progress=None, cancel_event=None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    asset_root = (Path(args.asset_root).expanduser().resolve() if args.asset_root else paths.resolve_asset_root())
    check_cancel(cancel_event)
    asset_root.mkdir(parents=True, exist_ok=True)
    print(f"[SETUP] asset_root={asset_root}", flush=True)
    with _installation_lock(asset_root):
        if not args.skip_venv:
            setup_venv(asset_root, args.uv, progress=progress, cancel_event=cancel_event)
        if not args.skip_download:
            if args.source == "github":
                download_github_model(asset_root, repo=args.github_repo, tag=args.github_tag,
                                      keep_archive=args.keep_archive, force=args.force,
                                      progress=progress, cancel_event=cancel_event)
            else:
                download_hub_model(asset_root, source=args.source, hf_mirror=args.hf_mirror,
                                   force=args.force, progress=progress, cancel_event=cancel_event)
        check_cancel(cancel_event)
        # A missing GPU does not turn a successful installation into a failure.
        if not args.skip_download and not _model_ready(asset_root / "model", progress=progress,
                                                       cancel_event=cancel_event):
            raise RuntimeError("模型完整性检查未通过")
        emit(progress, "complete", "所选安装步骤已完成；模型与运行时保存在所选目录")
        print("[SETUP] 所选安装步骤完成。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
