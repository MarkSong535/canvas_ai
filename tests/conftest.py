import os

# Tests never call a real model; the config only needs every tier assigned to an allowed model
for _name, _model in {"CANVAS_MODEL_SIMPLE": "gpt-5.4-nano", "CANVAS_MODEL_STANDARD": "gpt-5.4-mini",
                      "CANVAS_MODEL_HARD": "gpt-5.4", "CANVAS_MODEL_ROUTER": "gpt-5.4-nano"}.items():
    os.environ.setdefault(_name, _model)
