"""Read-only Comfy Cloud workflow runner for the ZIT plugin.

Runs the rosie-agent profile's bundled ZIT Comfy Cloud workflows as a first-class
Hermes tool. The workflow assets are immutable: this module only validates and
reads them, then passes their paths to the ComfyUI runner.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from agent.secret_scope import get_secret
from hermes_constants import get_hermes_home
from hermes_platform import resolver
from tools.registry import tool_error, tool_result

from .prompt_builder import (
    PROMPT_JSON_TEMPLATE_SCHEMA,
    resolve_prompt_inputs,
)

COMFY_CLOUD_HOST = "https://cloud.comfy.org"
API_KEY_ENV = "COMFY_CLOUD_API_KEY"
RUNNER_PYTHON_ENV = "ZIT_COMFY_PYTHON"
RUNNER_ENV_KEYS = (
    "PATH", "SystemRoot", "LANG", "LC_ALL",
    "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
    "https_proxy", "http_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
)
MAX_SEED = 1_125_899_906_842_624
DEFAULT_WIDTH = 1024
DEFAULT_HEIGHT = 1024
ROSIE_PROMPT_PREFIX = "This is a image about rosie_hsu, "
PROMPT_KEYS = {"rosie": "user_prompt", "general": "prompt", "zit": "user_prompt", "deepnight": "prompt"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

ZIT_IMAGE_GENERATE_SCHEMA = {
    "name": "zit_image_generate",
    "description": (
        "Generate an image through the bundled ZIT Comfy Cloud workflows. "
        "Use workflow='rosie' for Rosie/許御琪 images, workflow='general' for "
        "non-Rosie images, or workflow='auto' to infer from the prompt. The "
        "workflow assets are immutable and must never be modified."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": (
                    "Legacy freeform prompt string. Prefer request_text for natural-language builder mode, "
                    "or prompt_json when you want the tool to serialize an English-key structured JSON prompt "
                    "directly into the final generation prompt."
                ),
            },
            "request_text": {
                "type": "string",
                "description": (
                    "Reserved Builder-layer natural-language request input. JSON-mode phrases like 用 JSON 生成 are recognised, "
                    "but LLM-backed expansion is not wired inside this tool yet; callers should convert the request into prompt_json "
                    "using the fixed template before invoking the runner path."
                ),
            },
            "prompt_json": {
                **PROMPT_JSON_TEMPLATE_SCHEMA,
            },
            "workflow": {
                "type": "string",
                "enum": ["auto", *PROMPT_KEYS],
                "description": "Workflow selector. auto infers rosie when the prompt clearly concerns Rosie.",
                "default": "auto",
            },
            "width": {
                "type": "integer",
                "description": "Image width in pixels. Defaults to 1024.",
                "default": DEFAULT_WIDTH,
            },
            "height": {
                "type": "integer",
                "description": "Image height in pixels. Defaults to 1024.",
                "default": DEFAULT_HEIGHT,
            },
            "seed": {
                "type": "integer",
                "description": f"Optional seed. If omitted, a random integer from 0 to {MAX_SEED} is used.",
            },
        },
        "required": [],
        "additionalProperties": False,
    },
}


def _skill_dir() -> Path:
    return get_hermes_home() / "skills" / "creative" / "zit-image-generation"


def _comfy_runner() -> Path:
    return get_hermes_home() / "skills" / "creative" / "comfyui" / "scripts" / "run_workflow.py"


def _runner_python(env: dict[str, str]) -> str:
    """Require the working Requests transport before submitting a Cloud job."""
    override = (get_secret(RUNNER_PYTHON_ENV) or "").strip()
    if override:
        candidates = (override,)
    else:
        # Do not search relative PATH entries or the per-job working directory.
        path = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if os.path.isabs(p))
        lookup = resolver.LookupContext(path=path)
        candidates = (sys.executable, *resolver.locate_command("python3", lookup).command,
                      *resolver.locate_command("python", lookup).command)
    for python in dict.fromkeys(candidates):
        if not python or not Path(python).is_absolute():
            continue
        try:
            probe = subprocess.run(
                [python, "-I", "-c", "import sys; assert sys.version_info >= (3, 10); import requests"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=env, timeout=5, check=False,
            )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            # Keep the executable spelling: resolving symlinks can bypass a venv.
            return python
    raise RuntimeError(
        "ZIT requires Python 3.10+ with requests. Set ZIT_COMFY_PYTHON in the profile's .env "
        "to the absolute path of such an interpreter. No Comfy Cloud job was submitted."
    )


def _workflow_dir(workflow: str) -> Path:
    return _skill_dir() / "assets" / "workflows" / workflow


def _asset_paths(workflow: str) -> tuple[Path, Path]:
    base = _workflow_dir(workflow)
    return base / "workflow.json", base / "schema.json"


def _image_cache_dir() -> Path:
    path = get_hermes_home() / "cache" / "images"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _run_output_dir() -> Path:
    path = get_hermes_home() / "cache" / "zit-image-generation" / f"run_{uuid.uuid4().hex[:12]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _contains_rosie_reference(prompt: str) -> bool:
    lowered = prompt.lower()
    tokens = (
        "rosie",
        "rosie hsu",
        "許御琪",
        "御琪",
        "小琪",
    )
    return any(token in lowered or token in prompt for token in tokens)


def resolve_workflow(workflow: Optional[str], prompt: str) -> str:
    """Resolve auto/explicit workflow selection to rosie or general."""
    selected = (workflow or "auto").strip().lower()
    if selected in PROMPT_KEYS:
        return selected
    if selected and selected != "auto":
        raise ValueError(f"workflow must be one of: {', '.join(['auto', *PROMPT_KEYS])}")
    return "rosie" if _contains_rosie_reference(prompt or "") else "general"


def _coerce_positive_int(value: Any, default: int, field: str) -> int:
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an integer") from exc
    if number <= 0:
        raise ValueError(f"{field} must be greater than 0")
    return number


def _coerce_seed(seed: Any) -> int:
    if seed is None or seed == "":
        return secrets.randbelow(MAX_SEED + 1)
    try:
        number = int(seed)
    except (TypeError, ValueError) as exc:
        raise ValueError("seed must be an integer") from exc
    if number < 0 or number > MAX_SEED:
        raise ValueError(f"seed must be between 0 and {MAX_SEED}")
    return number


def _with_rosie_prompt_prefix(prompt: str) -> str:
    text = str(prompt or "")
    if text.startswith(ROSIE_PROMPT_PREFIX):
        return text
    return f"{ROSIE_PROMPT_PREFIX}{text}"


def build_runtime_args(*, workflow: str, prompt: str, width: int, height: int, seed: int) -> Dict[str, Any]:
    """Build the --args object for the selected immutable workflow."""
    prompt_key = PROMPT_KEYS[workflow]
    prompt_value = _with_rosie_prompt_prefix(prompt) if workflow == "rosie" else prompt
    return {
        prompt_key: prompt_value,
        "width": width,
        "height": height,
        "seed": seed,
    }


def _looks_like_asset_mutation_request(prompt: str) -> bool:
    """Reject attempts to use the generator prompt as an asset-edit command.

    The tool has no asset-write parameters, but fail closed when a caller puts an
    explicit mutation instruction in the prompt. The real protection is that this
    module never opens assets in write mode or passes them to a mutating helper.
    """
    lowered = (prompt or "").lower()
    mentions_assets = "assets" in lowered or "workflow.json" in lowered or "schema.json" in lowered
    mutation_words = (
        "modify", "patch", "overwrite", "rewrite", "regenerate", "delete",
        "remove", "rename", "move", "format", "update", "edit", "改", "修改",
        "覆寫", "刪除", "搬移", "重新命名", "格式化", "更新",
    )
    return mentions_assets and any(word in lowered for word in mutation_words)


def _validate_assets(workflow: str) -> tuple[Path, Path]:
    workflow_path, schema_path = _asset_paths(workflow)
    missing = [str(path) for path in (workflow_path, schema_path) if not path.is_file()]
    if missing:
        raise FileNotFoundError("Missing ZIT workflow asset(s): " + ", ".join(missing))
    return workflow_path, schema_path


def _parse_runner_stdout(stdout: str) -> Dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        raise ValueError("Comfy runner produced empty stdout")
    try:
        result = json.loads(text)
    except json.JSONDecodeError:
        # Be forgiving if a future runner emits incidental text before/after JSON.
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            result = json.loads(text[start:end + 1])
        else:
            raise
    if not isinstance(result, dict):
        raise ValueError("Comfy runner result is not a JSON object")
    return result


def _submitted_prompt_id(stderr: str | bytes | None) -> str | None:
    # Only extract the handle; stderr can contain signed URLs and credentials.
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    match = re.search(r"\bSubmitted: prompt_id=([A-Za-z0-9_-]{1,128}),", stderr or "")
    return match[1] if match else None


def _first_downloaded_image(outputs: Any) -> Path:
    if not isinstance(outputs, list):
        raise ValueError("Comfy runner did not return a downloaded outputs list")
    for entry in outputs:
        if not isinstance(entry, dict):
            continue
        file_path = entry.get("file")
        if not file_path:
            continue
        path = Path(file_path).expanduser()
        suffix = path.suffix.lower()
        entry_type = str(entry.get("type") or "").lower()
        if (entry_type == "image" or suffix in IMAGE_SUFFIXES) and path.is_file() and path.stat().st_size > 0:
            return path
    raise ValueError("Comfy runner returned no downloaded image file")


def _copy_to_cache(image_path: Path, *, workflow: str, prompt_id: str) -> Path:
    suffix = image_path.suffix.lower() or ".png"
    safe_prompt_id = "".join(ch for ch in (prompt_id or "") if ch.isalnum() or ch in "-_")[:64]
    if not safe_prompt_id:
        safe_prompt_id = "no_prompt_id"
    dest = _image_cache_dir() / f"zit_{workflow}_{safe_prompt_id}_{uuid.uuid4().hex[:8]}{suffix}"
    shutil.copy2(image_path, dest)
    if not dest.exists() or dest.stat().st_size <= 0:
        raise ValueError("Failed to copy generated image into Hermes media cache")
    return dest


def check_requirements() -> bool:
    if not get_secret(API_KEY_ENV):
        return False
    if not _comfy_runner().is_file():
        return False
    for workflow in PROMPT_KEYS:
        try:
            _validate_assets(workflow)
        except FileNotFoundError:
            return False
    return True


def generate(args, **_kwargs):
    try:
        prompt, built_prompt_json = resolve_prompt_inputs(args)
    except Exception as exc:
        return tool_error(str(exc), success=False, error_type="invalid_request")
    if _looks_like_asset_mutation_request(prompt):
        return tool_error(
            "ZIT workflow assets are immutable; this tool may only read and run them, not modify them.",
            success=False,
            error_type="immutable_assets_policy",
        )

    try:
        workflow = resolve_workflow(args.get("workflow", "auto"), prompt)
        width = _coerce_positive_int(args.get("width"), DEFAULT_WIDTH, "width")
        height = _coerce_positive_int(args.get("height"), DEFAULT_HEIGHT, "height")
        seed = _coerce_seed(args.get("seed"))
        workflow_path, schema_path = _validate_assets(workflow)
    except Exception as exc:
        return tool_error(str(exc), success=False, error_type="invalid_request")

    api_key = get_secret(API_KEY_ENV)
    if not api_key:
        return tool_error("COMFY_CLOUD_API_KEY is required for ZIT Comfy Cloud generation", success=False)

    runner = _comfy_runner()
    if not runner.is_file():
        return tool_error(f"ComfyUI runner not found: {runner}", success=False, error_type="missing_runner")

    env = {name: os.environ[name] for name in RUNNER_ENV_KEYS if name in os.environ}
    try:
        python = _runner_python(env)
    except RuntimeError as exc:
        return tool_error(str(exc), success=False, error_type="runner_dependency_missing")

    runtime_args = build_runtime_args(
        workflow=workflow,
        prompt=prompt,
        width=width,
        height=height,
        seed=seed,
    )
    output_dir = _run_output_dir()
    metadata = {"workflow": workflow, "width": width, "height": height, "seed": seed}
    cmd = [
        python,
        "-I",
        str(runner),
        "--workflow", str(workflow_path),
        "--schema", str(schema_path),
        "--args", json.dumps(runtime_args, ensure_ascii=False),
        "--host", COMFY_CLOUD_HOST,
        "--output-dir", str(output_dir),
        "--ws",
    ]

    # The ComfyUI runner accepts the key from its environment. Keep it out of
    # argv and do not forward the gateway's other (possibly cross-profile) secrets.
    env[API_KEY_ENV] = api_key
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=1200,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        return tool_error("ZIT image generation timed out", success=False, error_type="timeout",
                          prompt_id=_submitted_prompt_id(exc.stderr), **metadata)
    except (OSError, ValueError):
        return tool_error("Failed to start the Comfy runner", success=False, error_type="runner_exception",
                          **metadata)

    try:
        runner_result = _parse_runner_stdout(completed.stdout.replace(api_key, "[redacted]"))
    except Exception as exc:
        return tool_error(
            f"Could not parse Comfy runner output: {exc}",
            success=False,
            error_type="runner_output_parse_error",
            prompt_id=_submitted_prompt_id(completed.stderr),
            **metadata,
        )

    prompt_id = runner_result.get("prompt_id") or _submitted_prompt_id(completed.stderr)
    if completed.returncode != 0 or runner_result.get("status") != "success":
        return tool_result({
            "success": False,
            "image": None,
            "error": runner_result.get("error") or "ZIT image generation failed",
            "error_type": "runner_failed",
            "prompt": prompt,
            "runner_status": runner_result.get("status"),
            "prompt_id": prompt_id,
            **metadata,
        })

    try:
        source_image = _first_downloaded_image(runner_result.get("outputs"))
    except (OSError, ValueError):
        return tool_error("Comfy runner did not download an image. Check the existing Cloud job; do not resubmit.",
                          success=False, error_type="output_download_error", prompt_id=prompt_id, **metadata)
    try:
        cached_image = _copy_to_cache(source_image, workflow=workflow, prompt_id=prompt_id or "")
    except (OSError, ValueError):
        return tool_error("Could not copy the downloaded image to the profile media cache", success=False,
                          error_type="media_cache_error", prompt_id=prompt_id, **metadata)

    return tool_result({
        "success": True,
        "image": str(cached_image),
        "provider": "zit",
        "model": workflow,
        "prompt": prompt,
        "built_prompt_json": built_prompt_json,
        "prompt_id": prompt_id,
        "outputs": runner_result.get("outputs"),
        "warnings": runner_result.get("warnings") or [],
        **metadata,
    })
