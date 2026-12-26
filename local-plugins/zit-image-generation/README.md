# ZIT Image Generation for Hermes

This standalone profile plugin exposes `zit_image_generate` under the `zit_image_gen`
toolset. It preserves the tool arguments (`prompt`, `prompt_json`, `request_text`,
`workflow`, `width`, `height`, `seed`) and does not change or replace the built-in
`image_generate` tool or its provider. `request_text` does not perform LLM expansion.

## Install into a profile

From the repository root, after ensuring the destination plugin directory does not already exist:

```sh
hermes plugins validate ./local-plugins/zit-image-generation
profile="$HOME/.hermes/profiles/rosie-agent"
mkdir -p "$profile/plugins"
cp -R ./local-plugins/zit-image-generation "$profile/plugins/"
hermes -p rosie-agent plugins enable zit-image-generation
```

Keep `image_gen` for the built-in tool and `zit_image_gen` for ZIT. Enable the
new toolset for Discord in `hermes -p rosie-agent tools` if it is not already
selected after plugin enablement. For cron jobs with explicit toolsets, include
`zit_image_gen` in the job's list; `image_gen` alone no longer includes ZIT.
Restart the gateway so it loads the plugin, then open a fresh session to verify
tool discovery. This checkout is not itself an installed plugin directory.

The target profile needs `COMFY_CLOUD_API_KEY`, the `creative/comfyui` runner,
and the `creative/zit-image-generation` skill with its four workflow/schema pairs.
The key is resolved through Hermes's profile secret scope and passed only in the
runner child's environment. The plugin reads, but never edits, workflow assets.
The result includes the generated image's profile media-cache path.

### Comfy runner Python

ZIT uses Python 3.10+ with `requests` for Comfy Cloud downloads. Hermes may
launch the gateway from a bare Python: the plugin checks that interpreter first,
then `python3`/`python` on the gateway's `PATH`. Checks run without the Cloud key.
To choose an interpreter explicitly, set `ZIT_COMFY_PYTHON` to an absolute path
in this profile's `.env` (for example `/path/to/venv/bin/python`). Verify it with
`/path/to/venv/bin/python -I -c 'import requests'`. An invalid override or missing
dependency fails before submission; the plugin does not install packages or fall
back to `urllib`.

Keep the `prompt_id` and `seed` from any download/cache failure. Check/download
that existing Cloud job rather than submitting the generation again. Runner
stderr is not returned because it may contain signed download URLs.

## Offline verification

```sh
scripts/run_tests.sh tests/plugins/test_zit_image_generation.py
```

The tests discover the plugin through Hermes, use the repository's workflow
schemas, and dispatch through a local fixture runner; no cloud job is submitted.