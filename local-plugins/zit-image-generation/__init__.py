"""Register ZIT as a separate tool without replacing the image provider."""

from .runner import API_KEY_ENV, ZIT_IMAGE_GENERATE_SCHEMA, check_requirements, generate


def register(ctx):
    ctx.register_tool(
        name="zit_image_generate",
        toolset="zit_image_gen",
        schema=ZIT_IMAGE_GENERATE_SCHEMA,
        handler=generate,
        check_fn=check_requirements,
        requires_env=[API_KEY_ENV],
        emoji="🖼️",
    )