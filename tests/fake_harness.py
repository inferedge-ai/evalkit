import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request

from evalkit.contracts.harness import InputAnswer, QuestionAnswer

RUN_CREATED_AT = datetime(2026, 9, 1, tzinfo=UTC)
DEFAULT_TRAJECTORY = json.loads((Path(__file__).parent / "data" / "atif_full.json").read_text())


def conversation_trajectory(turns: list[tuple[str, str]], session_id: str | None = None) -> dict:
    steps: list[dict] = []
    for user, reply in turns:
        steps.append({"step_id": len(steps) + 1, "source": "user", "message": user})
        steps.append({"step_id": len(steps) + 1, "source": "agent", "message": reply})
    return {
        "schema_version": "ATIF-v1.8",
        "session_id": session_id,
        "agent": {"name": "fake"},
        "steps": steps,
    }


def pause(pause_id: str = "p1", *labels: str, **changes) -> dict:
    question = {
        "id": "q1",
        "text": f"Which one for {pause_id}?",
        "options": [{"label": label} for label in labels],
    }
    return {"id": pause_id, "questions": [question], **changes}


def answered(pause_id: str, *labels: str, text: str | None = None) -> InputAnswer:
    answer = QuestionAnswer(question_id="q1", selected=list(labels), text=text)
    return InputAnswer(id=pause_id, answers=[answer])


class FakeHarness:
    def __init__(
        self,
        *,
        capabilities_overrides: dict | None = None,
        answer: str | None = "The answer is 42.",
        trajectory_doc: dict | None = None,
        complete_after_polls: int = 0,
        fail_run: bool = False,
        api_key: str = "client-key",
        workspace_files: dict[str, bytes] | None = None,
        model: str = "fake/model-1",
        reject_multipart: str | None = None,
        output: dict | None = None,
        stop_settles_after_polls: int = 0,
        ignore_time_filter: bool = False,
        page_cap: int | None = None,
        conversation: Literal["stateless", "stateful"] | None = None,
        end_after_turns: int | None = None,
        reuse_run_id_on_turn: int | None = None,
        model_by_turn: dict[int, str] | None = None,
        omit_session_id: bool = False,
        fail_on_turn: int | None = None,
        session_id_on_turn: dict[int, str] | None = None,
        pauses: list[dict] | None = None,
        pause_on_turn: int = 1,
        pause_unasked: bool = False,
        answer_status: int = 200,
        cleanup_status: int = 200,
        busy_cleanups: int = 0,
    ):
        self.cleanup_status = cleanup_status
        self.busy_cleanups = busy_cleanups
        self.cleanup_calls: list[str] = []
        self.requests: list[str] = []
        self.pauses = pauses or []
        self.pause_on_turn = pause_on_turn
        self.pause_unasked = pause_unasked
        self.answer_status = answer_status
        self.received_answers: dict[str, list[dict]] = {}
        self.conversation = conversation
        self.end_after_turns = end_after_turns
        self.reuse_run_id_on_turn = reuse_run_id_on_turn
        self.model_by_turn = model_by_turn or {}
        self.omit_session_id = omit_session_id
        self.fail_on_turn = fail_on_turn
        self.session_id_on_turn = session_id_on_turn or {}
        self.sessions: dict[str, list[str]] = {}
        self.session_turns: dict[str, list[tuple[str, str]]] = {}
        self.ignore_time_filter = ignore_time_filter
        self.page_cap = page_cap
        self.answer = answer
        self.stop_settles_after_polls = stop_settles_after_polls
        self.output = output
        self.reject_multipart = reject_multipart
        self.model = model
        self.trajectory_doc = trajectory_doc if trajectory_doc is not None else DEFAULT_TRAJECTORY
        self.complete_after_polls = complete_after_polls
        self.fail_run = fail_run
        self.api_key = api_key
        self.workspace_files = workspace_files or {}
        self.runs: dict[str, dict] = {}
        self.down_with: int | None = None
        self.search_titles = False
        self.titles: dict[str, str] = {}
        self.down_requests = 0
        self.stop_calls: list[str] = []
        self.received_files: dict[str, list[tuple[str, bytes]]] = {}
        self.received_file_urls: dict[str, list[dict]] = {}
        self.received_payloads: dict[str, dict] = {}
        self._counter = 0
        self.capabilities = {
            "contract_version": "v1",
            "agent": "fake",
            "provides": {
                "trajectory": True,
                "tool_calls": True,
                "thinking": True,
                "token_usage": True,
                "artifacts": True,
                "workspace": True,
                "run_listing": True,
            },
            "accepts": {
                "files": True,
                "file_urls": False,
                "model_override": True,
                "stop": True,
            },
            "limits": {"max_concurrent_runs": 8},
        }
        if conversation is not None:
            self.capabilities["accepts"]["conversation"] = True
            self.capabilities["provides"]["session_trajectory"] = conversation == "stateful"
            if self.pauses:
                self.capabilities["accepts"]["user_input"] = True
        for key, value in (capabilities_overrides or {}).items():
            if isinstance(value, dict):
                self.capabilities[key] = {**self.capabilities.get(key, {}), **value}
            else:
                self.capabilities[key] = value
        self.app = self._build_app()

    def _build_app(self) -> FastAPI:
        app = FastAPI()

        @app.middleware("http")
        async def check_auth(request: Request, call_next):
            from starlette.responses import JSONResponse

            self.requests.append(f"{request.method} {request.url.path}")
            if request.headers.get("x-api-key") != self.api_key:
                return JSONResponse({"detail": "unauthorized"}, status_code=401)
            if self.down_with is not None:
                self.down_requests += 1
                return JSONResponse({"detail": "down"}, status_code=self.down_with)
            return await call_next(request)

        @app.get("/evalkit/v1/capabilities")
        async def capabilities():
            return self.capabilities

        @app.post("/evalkit/v1/runs", status_code=201)
        async def start_run(request: Request):
            self._counter += 1
            run_id = f"sess-{self._counter}"
            content_type = request.headers.get("content-type", "")
            if content_type.startswith("multipart/"):
                if self.reject_multipart is not None:
                    raise HTTPException(status_code=400, detail=self.reject_multipart)
                form = await request.form()
                payload = json.loads(form["payload"])
                files = []
                for key, value in form.multi_items():
                    if key != "payload":
                        files.append((value.filename, await value.read()))
                self.received_files[run_id] = files
            else:
                payload = await request.json()
                if payload.get("files"):
                    self.received_file_urls[run_id] = payload["files"]
            if self.conversation is not None and payload.get("conversation"):
                return self._start_turn(run_id, payload)
            self.received_payloads[run_id] = payload
            self.runs[run_id] = {
                "polls": 0,
                "stopped": False,
                "payload": payload,
                "model": payload.get("model") or self.model,
            }
            return {"run_id": run_id}

        @app.get("/evalkit/v1/runs")
        async def list_runs(
            query: str | None = None,
            user_id: str | None = None,
            org_id: str | None = None,
            limit: int = 50,
            offset: int = 0,
            since: datetime | None = None,
            until: datetime | None = None,
        ):
            items = [
                {
                    "run_id": run_id,
                    "title": self.titles.get(run_id, f"run {run_id}"),
                    "user_id": run.get("user_id", "dummy"),
                    "org_id": run.get("org_id", "dummy"),
                    "created_at": run.get("created_at", RUN_CREATED_AT).isoformat(),
                    "session_id": run.get("session_id"),
                    "session_started_at": started.isoformat()
                    if (started := run.get("session_started_at"))
                    else None,
                }
                for run_id, run in self.runs.items()
                if org_id is None or run.get("org_id", "dummy") == org_id
                if user_id is None or run.get("user_id", "dummy") == user_id
                if not (self.search_titles and query)
                or query in self.titles.get(run_id, f"run {run_id}")
                if self.ignore_time_filter
                or (
                    (since is None or run.get("created_at", RUN_CREATED_AT) >= since)
                    and (until is None or run.get("created_at", RUN_CREATED_AT) < until)
                )
            ]
            items.sort(key=lambda item: item["created_at"], reverse=True)
            size = min(limit, self.page_cap or limit)
            return {"runs": items[offset : offset + size], "total": len(items)}

        @app.get("/evalkit/v1/runs/{run_id}")
        async def run_status(run_id: str):
            run = self._get(run_id)
            run["polls"] += 1
            model = run.get("model") or self.model
            if "status" in run:
                return {"status": run["status"], "model": model}
            if run["stopped"]:
                run["polls_after_stop"] += 1
                if run["polls_after_stop"] <= self.stop_settles_after_polls:
                    return {"status": "running", "model": model}
                return {"status": "cancelled", "model": model}
            if (open_pause := self._open_pause(run)) is not None:
                return {"status": "awaiting_input", "model": model, "pending_input": open_pause}
            if self.fail_run or run.get("fail"):
                return {"status": "failed", "error": "agent crashed", "model": model}
            if run["polls"] > self.complete_after_polls:
                completed = {
                    "status": "completed",
                    "answer": run.get("answer", self.answer),
                    "model": model,
                    "artifacts": [
                        {"name": "report.md", "path": "outputs/report.md"},
                    ],
                }
                if self.output is not None:
                    completed["output"] = self.output
                if run.get("conversation_ended"):
                    completed["conversation_ended"] = True
                return completed
            return {"status": "running", "model": model}

        @app.post("/evalkit/v1/runs/{run_id}/answer")
        async def answer_run(run_id: str, request: Request):
            run = self._get(run_id)
            if self.answer_status != 200:
                raise HTTPException(status_code=self.answer_status, detail="answer refused")
            body = await request.json()
            self.received_answers.setdefault(run_id, []).append(body)
            open_pause = self._open_pause(run)
            if open_pause is not None and open_pause["id"] == body["id"]:
                run["answered"] = run.get("answered", 0) + 1
            return {}

        @app.post("/evalkit/v1/runs/{run_id}/stop")
        async def stop_run(run_id: str):
            run = self._get(run_id)
            run["stopped"] = True
            run["polls_after_stop"] = 0
            self.stop_calls.append(run_id)
            return {"status": "cancelled"}

        @app.post("/evalkit/v1/runs/{run_id}/cleanup")
        async def clean_up_run(run_id: str):
            self._get(run_id)
            self.cleanup_calls.append(run_id)
            if len(self.cleanup_calls) <= self.busy_cleanups:
                raise HTTPException(status_code=409, detail="a run is still going")
            if self.cleanup_status != 200:
                raise HTTPException(status_code=self.cleanup_status, detail="cleanup refused")
            return {}

        @app.get("/evalkit/v1/runs/{run_id}/trajectory")
        async def trajectory(run_id: str):
            if self._get(run_id).get("no_trajectory"):
                raise HTTPException(status_code=404, detail="no trajectory")
            if self._get(run_id).get("trajectory_error"):
                raise HTTPException(status_code=500, detail="trajectory failed")
            run = self._get(run_id)
            if "turn" in run:
                return self._turn_trajectory(run)
            return self.trajectory_doc

        @app.get("/evalkit/v1/runs/{run_id}/files")
        async def list_files(run_id: str):
            self._get(run_id)
            return {
                "files": [
                    {"path": path, "size": len(data), "content_type": None}
                    for path, data in self.workspace_files.items()
                ]
            }

        @app.get("/evalkit/v1/runs/{run_id}/files/{path:path}")
        async def get_file(run_id: str, path: str):
            self._get(run_id)
            if path not in self.workspace_files:
                raise HTTPException(status_code=404)
            from starlette.responses import Response

            return Response(content=self.workspace_files[path])

        return app

    def _open_pause(self, run: dict) -> dict | None:
        if not self.pauses:
            return None
        asked = self.pause_unasked or run["payload"].get("user_input")
        if not asked or run.get("turn", 1) != self.pause_on_turn:
            return None
        return next(iter(self.pauses[run.get("answered", 0) :]), None)

    def _start_turn(self, run_id: str, payload: dict) -> dict:
        conversation = payload["conversation"]
        session_id = conversation.get("session_id")
        if session_id is None:
            session_id = f"conv-{len(self.sessions) + 1}"
        run_ids = self.sessions.setdefault(session_id, [])
        turn = len(run_ids) + 1
        if turn == self.reuse_run_id_on_turn and run_ids:
            run_id = run_ids[-1]
        run_ids.append(run_id)
        user = conversation["messages"][-1]["content"]
        answer = f"reply {turn}: {user}"
        self.session_turns.setdefault(session_id, []).append((user, answer))
        self.received_payloads[run_id] = payload
        self.runs[run_id] = {
            "polls": 0,
            "stopped": False,
            "payload": payload,
            "model": self.model_by_turn.get(turn) or payload.get("model") or self.model,
            "session_id": session_id,
            "turn": turn,
            "answer": answer,
            "conversation_ended": turn == self.end_after_turns,
            "fail": turn == self.fail_on_turn,
        }
        if self.omit_session_id:
            return {"run_id": run_id}
        return {"run_id": run_id, "session_id": self.session_id_on_turn.get(turn, session_id)}

    def _turn_trajectory(self, run: dict) -> dict:
        turns = self.session_turns[run["session_id"]]
        if self.conversation == "stateful":
            return conversation_trajectory(turns[: run["turn"]], run["session_id"])
        return conversation_trajectory([turns[run["turn"] - 1]], run["session_id"])

    def _get(self, run_id: str) -> dict:
        if run_id not in self.runs:
            raise HTTPException(status_code=404, detail="unknown run")
        return self.runs[run_id]
