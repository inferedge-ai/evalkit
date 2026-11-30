import os

# LiteLLM downloads its model cost map from GitHub when it is imported, which slows
# every start and hangs until a timeout without internet access. This makes it use the
# copy bundled with the package. It must be set before LiteLLM is imported, so it lives
# here, ahead of every module in this package. evalkit prices runs from its own cost map.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
