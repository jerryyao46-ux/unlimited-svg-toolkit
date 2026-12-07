import json
import struct
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_svg import paths, doctor, cli


def test_relative_settings_survive_relocation(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path / "userdata")
    monkeypatch.delenv("UNLIMITED_SVG_ROOT", raising=False)
    paths.save_config({"unlimited_svg_root": str(tmp_path / "runtime" / "Unlimited-SVG"), "api_key": "secret"})
    encoded = json.loads((tmp_path / "unlimited_svg_config.json").read_text())
    assert encoded["unlimited_svg_root"] == "runtime/Unlimited-SVG"
    assert "api_key" not in encoded
    assert paths.resolve_asset_root() == tmp_path / "runtime" / "Unlimited-SVG"


def test_partial_model_not_ready(tmp_path):
    for name in ("config.json", "tokenizer.json", "tokenizer_config.json"):
        (tmp_path / name).write_text("{}")
    (tmp_path / "model.safetensors").write_bytes(b"partial")
    assert doctor.inspect_model(tmp_path)[0] is False


def test_complete_tensor_payload(tmp_path):
    for name in ("config.json", "tokenizer.json", "tokenizer_config.json"):
        (tmp_path / name).write_text("{}")
    header = json.dumps({"x": {"dtype": "I8", "shape": [4], "data_offsets": [0, 4]}}).encode()
    (tmp_path / "model.safetensors").write_bytes(struct.pack("<Q", len(header)) + header + b"data")
    assert doctor.inspect_model(tmp_path)[0] is True


def test_cancel_cli_before_work(tmp_path):
    event = threading.Event()
    event.set()
    source = tmp_path / "fake.png"
    source.write_bytes(b"image")
    with pytest.raises(InterruptedError):
        cli.main([str(source), "-o", str(tmp_path / "out.svg")], cancel_event=event)


def test_cli_explicit_arguments_do_not_use_global_argv(capsys):
    with patch("sys.argv", ["app.exe", "nonsense"]):
        assert cli.main(["--version"]) == 0
    assert "1.1.0" in capsys.readouterr().out
