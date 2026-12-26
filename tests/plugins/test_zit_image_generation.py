"""Offline ZIT discovery and dispatch with the real profile plugin loader."""

import json
import shutil
import subprocess
import sys
import venv
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = "zit-image-generation"
TOOL = "zit_image_generate"
TOOLSET = "zit_image_gen"
KEY = "COMFY_CLOUD_API_KEY"
FIXTURE_KEY = "fixture-zit-key"
PYTHON_ENV = "ZIT_COMFY_PYTHON"

RUNNER = '''\
import argparse
import json
import os
import sys
from pathlib import Path

assert os.environ["COMFY_CLOUD_API_KEY"] == "fixture-zit-key"
assert "ZIT_TEST_OTHER_SECRET" not in os.environ
assert os.environ["COMFY_CLOUD_API_KEY"] not in sys.argv
p = argparse.ArgumentParser()
for arg in ("workflow", "schema", "args", "host", "output-dir"):
    p.add_argument("--" + arg, required=True)
p.add_argument("--ws", action="store_true")
a = p.parse_args()
assert a.host == "https://cloud.comfy.org" and a.ws
assert Path(a.workflow).is_file()
exposed = json.loads(Path(a.schema).read_text(encoding="utf-8"))["parameters"]
args = json.loads(a.args)
assert args.keys() <= exposed.keys()
image = Path(a.output_dir) / "fixture.png"
image.write_bytes(b"fixture-image")
print(json.dumps({"status": "success", "prompt_id": "fixture-id", "outputs": [
    {"type": "image", "file": str(image), "runtime_args": args},
]}))
'''


@pytest.fixture
def zit_home(tmp_path, monkeypatch):
    from hermes_cli import plugins

    home = tmp_path / "hermes-home"
    shutil.copytree(ROOT / "local-plugins" / PLUGIN, home / "plugins" / PLUGIN,
                    ignore=shutil.ignore_patterns("__pycache__"))
    config = {"plugins": {"enabled": [PLUGIN]}, "platform_toolsets": {"discord": ["image_gen", TOOLSET]}}
    (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    skills = home / "skills" / "creative"
    shutil.copytree(ROOT / "optional-skills" / "creative" / PLUGIN / "assets",
                    skills / PLUGIN / "assets")
    runner = skills / "comfyui" / "scripts" / "run_workflow.py"
    runner.parent.mkdir(parents=True)
    runner.write_text(RUNNER, encoding="utf-8")
    bundled = tmp_path / "no-bundled-plugins"
    bundled.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("ZIT_TEST_OTHER_SECRET", "fixture-unrelated-secret")
    monkeypatch.delenv(KEY, raising=False)
    plugins._reset_plugin_managers_for_tests()
    yield home
    plugins._reset_plugin_managers_for_tests()


def _discord_tools():
    from hermes_cli.config import load_config_readonly
    from hermes_cli.plugins import discover_plugins
    from hermes_cli.tools_config import _get_platform_tools
    from model_tools import get_tool_definitions

    discover_plugins()
    selected = sorted(_get_platform_tools(load_config_readonly(), "discord", include_default_mcp_servers=False))
    defs = get_tool_definitions(enabled_toolsets=selected, quiet_mode=True, skip_tool_search_assembly=True)
    return selected, {item["function"]["name"]: item["function"] for item in defs}


def test_missing_cloud_key_hides_only_zit(zit_home):
    from agent.runtime_scope import bind_profile_scope
    from tools.toolsets import resolve_toolset

    with bind_profile_scope(zit_home, hydrate_secrets=False):
        selected, defs = _discord_tools()
        assert "image_gen" in selected
        assert TOOL not in defs
        assert "image_generate" in resolve_toolset("image_gen")
        assert TOOL not in resolve_toolset("image_gen")


def test_disabled_plugin_leaves_builtin_image_toolset_enabled(zit_home):
    from agent.runtime_scope import bind_profile_scope
    from tools.registry import registry

    config_path = zit_home / "config.yaml"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["plugins"] = {"disabled": [PLUGIN]}
    config["platform_toolsets"]["discord"] = ["image_gen"]
    config_path.write_text(json.dumps(config), encoding="utf-8")
    (zit_home / ".env").write_text(f"{KEY}={FIXTURE_KEY}\n", encoding="utf-8")
    with bind_profile_scope(zit_home, hydrate_secrets=False):
        selected, defs = _discord_tools()
        assert "image_gen" in selected and TOOLSET not in selected
        assert registry.get_entry("image_generate") is not None
        assert TOOL not in defs and registry.get_entry(TOOL) is None


@pytest.mark.parametrize(("selection", "workflow", "prompt_key"), [
    ("auto", "rosie", "user_prompt"),
    ("general", "general", "prompt"),
    ("zit", "zit", "user_prompt"),
    ("deepnight", "deepnight", "prompt"),
])
def test_discover_and_dispatch_zit(zit_home, selection, workflow, prompt_key):
    from agent.runtime_scope import bind_profile_scope
    from model_tools import handle_function_call

    prompt_json = {"scene": {"description": "Rosie 在窗邊喝茶"}}
    (zit_home / ".env").write_text(f"{KEY}={FIXTURE_KEY}\n", encoding="utf-8")
    with bind_profile_scope(zit_home, hydrate_secrets=False):
        selected, defs = _discord_tools()
        assert {"image_gen", TOOLSET} <= set(selected)
        assert "prompt_json" in defs[TOOL]["parameters"]["properties"]
        result = json.loads(handle_function_call(TOOL, {
            "prompt_json": prompt_json, "workflow": selection, "width": 768, "height": 1024, "seed": 42,
        }, enabled_toolsets=selected, enabled_tools=list(defs)))

    assert result["success"], result
    assert result["workflow"] == workflow
    assert result["built_prompt_json"] == prompt_json
    runtime = result["outputs"][0]["runtime_args"]
    expected_prompt = json.dumps(prompt_json, ensure_ascii=False, separators=(",", ":"))
    if workflow == "rosie":
        expected_prompt = "This is a image about rosie_hsu, " + expected_prompt
    assert runtime == {prompt_key: expected_prompt, "width": 768, "height": 1024, "seed": 42}
    image = Path(result["image"])
    assert image.parent == zit_home / "cache" / "images"
    assert image.read_bytes() == b"fixture-image"


def test_asset_edit_is_refused_before_runner(zit_home):
    from agent.runtime_scope import bind_profile_scope
    from model_tools import handle_function_call

    (zit_home / ".env").write_text(f"{KEY}={FIXTURE_KEY}\n", encoding="utf-8")
    with bind_profile_scope(zit_home, hydrate_secrets=False):
        selected, defs = _discord_tools()
        assert TOOL in defs
        result = json.loads(handle_function_call(TOOL, {"prompt": "overwrite workflow.json"},
                            enabled_toolsets=selected, enabled_tools=list(defs)))

    assert result["error_type"] == "immutable_assets_policy"
    assert not (zit_home / "cache" / PLUGIN).exists()


def _call_rosie(zit_home, *, python=None):
    from agent.runtime_scope import bind_profile_scope
    from model_tools import handle_function_call

    env = f"{KEY}={FIXTURE_KEY}\n"
    if python is not None:
        env += f'{PYTHON_ENV}="{python.as_posix()}"\n'
    (zit_home / ".env").write_text(env, encoding="utf-8")
    with bind_profile_scope(zit_home, hydrate_secrets=False):
        selected, defs = _discord_tools()
        return json.loads(handle_function_call(TOOL, {
            "prompt": "Rosie drinks tea by the river", "workflow": "rosie", "seed": 42,
        }, enabled_toolsets=selected, enabled_tools=list(defs)))


def test_bare_gateway_uses_requests_python_from_its_path(zit_home, tmp_path, monkeypatch):
    from agent.runtime_scope import bind_profile_scope
    from tools.registry import registry

    bare = tmp_path / "bare-python"
    venv.EnvBuilder(with_pip=False).create(bare)
    bare_python = bare / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    with pytest.raises(subprocess.CalledProcessError):
        subprocess.run([str(bare_python), "-I", "-c", "import requests"], check=True, capture_output=True)
    original = Path(sys.executable)
    runner = zit_home / "skills/creative/comfyui/scripts/run_workflow.py"
    runner.write_text(RUNNER.replace("import argparse", "import argparse\nimport requests"), encoding="utf-8")
    (zit_home / ".env").write_text(f"{KEY}={FIXTURE_KEY}\n", encoding="utf-8")
    monkeypatch.setenv("PATH", str(original.parent))

    with bind_profile_scope(zit_home, hydrate_secrets=False):
        _discord_tools()
        entry = registry.get_entry(TOOL)
        assert entry is not None
        handler = entry.handler
        # Only the plugin's interpreter view is bare; do not redirect Hermes itself.
        monkeypatch.setitem(handler.__globals__, "sys", SimpleNamespace(executable=str(bare_python)))
        result = json.loads(handler({"prompt": "Rosie at the window", "workflow": "rosie", "seed": 42}))

    assert result["success"], result
    assert Path(result["image"]).read_bytes() == b"fixture-image"


def test_explicit_missing_runner_python_fails_before_workflow(zit_home, tmp_path):
    result = _call_rosie(zit_home, python=tmp_path / "missing-python")
    assert result["error_type"] == "runner_dependency_missing"
    assert "ZIT_COMFY_PYTHON" in result["error"]
    assert not (zit_home / "cache" / PLUGIN).exists()


@pytest.mark.parametrize(("stdout", "error_type"), [
    ('print(json.dumps({"status": "success", "prompt_id": "fixture-id", "outputs": []}))', "output_download_error"),
    ('print("runner produced no JSON")', "runner_output_parse_error"),
])
def test_failed_download_keeps_existing_job_handle_without_leaking_urls(zit_home, stdout, error_type):
    runner = zit_home / "skills/creative/comfyui/scripts/run_workflow.py"
    runner.write_text(
        "import json, sys\n"
        "print('Submitted: prompt_id=fixture-id, waiting', file=sys.stderr)\n"
        "print('WARN: failed to download: HTTP 403 https://storage.invalid/object?token=signed-secret', file=sys.stderr)\n"
        + stdout + "\n", encoding="utf-8",
    )
    result = _call_rosie(zit_home)
    assert result["success"] is False
    assert result["prompt_id"] == "fixture-id" and result["seed"] == 42 and result["workflow"] == "rosie"
    assert result["error_type"] == error_type
    assert "signed-secret" not in json.dumps(result)
    assert len(list((zit_home / "cache" / PLUGIN).glob("run_*"))) == 1