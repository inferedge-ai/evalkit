import json
from importlib.resources import files

_NOTES = json.loads(files("evalkit.contracts").joinpath("notes.json").read_text())

ENDPOINT_NOTE: str = _NOTES["endpoint_note"]
PERSONAL_KEY_NOTE: str = _NOTES["personal_key_note"]
JUDGE_MODEL_NOTE: str = _NOTES["judge_model_note"]
API_TYPE_NOTE: str = _NOTES["api_type_note"]
API_TYPES: tuple[str, ...] = tuple(_NOTES["api_types"])
