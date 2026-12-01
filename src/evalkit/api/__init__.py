import os

# Both must be set before LiteLLM is imported, so they live here, ahead of every module
# in this package. LiteLLM otherwise downloads its model cost map from GitHub on import,
# which slows every start and hangs until a timeout without internet access (evalkit
# prices runs from its own cost map), and loads the first .env it finds above its install
# folder, ahead of the one `evalkit serve` reads beside config.yaml.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
os.environ.setdefault("LITELLM_MODE", "PRODUCTION")
