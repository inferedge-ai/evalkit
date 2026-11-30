import raw from "../../../src/evalkit/contracts/notes.json?raw";

const notes = JSON.parse(raw) as {
  endpoint_note: string;
  personal_key_note: string;
  judge_model_note: string;
  api_type_note: string;
  api_types: string[];
};

export const ENDPOINT_NOTE = notes.endpoint_note;
export const PERSONAL_KEY_NOTE = notes.personal_key_note;
export const JUDGE_MODEL_NOTE = notes.judge_model_note;
export const API_TYPE_NOTE = notes.api_type_note;
export const API_TYPES = notes.api_types;
