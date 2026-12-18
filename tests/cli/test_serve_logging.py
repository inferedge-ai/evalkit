import logging

from evalkit.cli import server_commands


def test_serve_logs_evalkit_info_and_keeps_libraries_at_warning(monkeypatch):
    monkeypatch.setattr(server_commands, "init_sentry", lambda config: None)
    monkeypatch.setattr(server_commands, "create_app", lambda config: object())
    monkeypatch.setattr(server_commands.uvicorn, "run", lambda app, host, port: None)
    evalkit_logger = logging.getLogger("evalkit")
    root = logging.getLogger()
    before = (evalkit_logger.level, root.level, list(root.handlers))
    try:
        server_commands.serve(object(), "127.0.0.1", 0)
        assert logging.getLogger("evalkit.api.otel").isEnabledFor(logging.INFO)
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    finally:
        evalkit_logger.setLevel(before[0])
        root.setLevel(before[1])
        root.handlers[:] = before[2]
