from collections.abc import Callable
from urllib.parse import quote

import typer

from evalkit.cli.client import ApiClient

tokens_app = typer.Typer(
    no_args_is_help=True,
    help="Tracing tokens: one per deployment, for exporting traces of a workspace's agents.",
)

WORKSPACE_HELP = "The workspace, e.g. dev. Default: your personal workspace."


def build_how_to(server_url: str, workspace: str, token: str) -> str:
    return "\n".join(
        [
            "Set these in the deployment's environment:",
            f"  OTEL_EXPORTER_OTLP_TRACES_ENDPOINT={server_url}/api/otel/v1/traces",
            f"  OTEL_EXPORTER_OTLP_TRACES_HEADERS='Authorization=Bearer%20{token}'",
            "",
            f"Name the agent on every span (a bare name is an agent in @{workspace}):",
            "  any OpenTelemetry SDK: span or resource attribute evalkit.agent=<agent>",
            "  evalkit SDK:",
            "    from evalkit.sdk import tracing",
            "    tracing.register()",
            '    with tracing.agent("<agent>"):',
            "        ...",
        ]
    )


def register(
    app: typer.Typer, client_factory: Callable[[], ApiClient], whoami: Callable[[], str]
) -> None:
    app.add_typer(tokens_app, name="tokens")

    def refuse_legacy_workspace(legacy: bool, workspace: str | None) -> None:
        if legacy and workspace is not None:
            raise typer.BadParameter(
                "--legacy covers agent tokens of every workspace you can see; leave out --workspace"
            )

    def tokens_path(workspace: str | None) -> tuple[str, str]:
        name = workspace or whoami()
        return name, f"/api/workspaces/{quote(name, safe='')}/tracing-tokens"

    @tokens_app.command("create")
    def tokens_create(
        name: str = typer.Option(..., "--name", help="Says where it's used, e.g. finagent prod."),
        workspace: str | None = typer.Option(None, "--workspace", help=WORKSPACE_HELP),
        description: str | None = typer.Option(None, "--description", help="Optional notes."),
    ):
        """Mint a tracing token for a workspace and print it once.

        Any agent in the workspace can export spans with it; each span names its
        agent. The token reaches the collector only, never expires, and works until
        a writer of the workspace revokes it. You need write access to the
        workspace: your own, or a shared one where you are a writer.

        Example: evalkit tokens create --workspace dev --name "finagent prod"
        """
        client = client_factory()
        ws, path = tokens_path(workspace)
        body = client.post(path, json={"name": name, "description": description}).json()
        typer.echo(f"tracing token {body['id']} {body['name']!r} for @{ws}.")
        typer.echo("Copy it now. It is shown only once:")
        typer.echo("")
        typer.echo(body["token"])
        typer.echo("")
        typer.echo(build_how_to(client.server_url, ws, body["token"]))

    @tokens_app.command("list")
    def tokens_list(
        workspace: str | None = typer.Option(None, "--workspace", help=WORKSPACE_HELP),
        legacy: bool = typer.Option(
            False, "--legacy", help="List agent tokens instead (no longer minted)."
        ),
    ):
        """List a workspace's tracing tokens. Example: evalkit tokens list --workspace dev"""
        refuse_legacy_workspace(legacy, workspace)
        client = client_factory()
        if legacy:
            for row in client.get("/api/tokens").json():
                typer.echo(
                    f"{row['id']:<6} {row['agent']:<32} by {row['created_by']:<16} "
                    f"last used {row['last_used_at'] or 'never'}"
                )
            return
        _, path = tokens_path(workspace)
        for row in client.get(path).json():
            typer.echo(
                f"{row['id']:<6} {row['name']:<32} {row['prefix'] + '…':<16} "
                f"by {row['created_by']:<16} last used {row['last_used_at'] or 'never'}"
            )

    @tokens_app.command("revoke")
    def tokens_revoke(
        token_id: int,
        workspace: str | None = typer.Option(None, "--workspace", help=WORKSPACE_HELP),
        legacy: bool = typer.Option(
            False, "--legacy", help="Revoke an agent token (no longer minted)."
        ),
    ):
        """Revoke a tracing token. Example: evalkit tokens revoke 12 --workspace dev"""
        refuse_legacy_workspace(legacy, workspace)
        client = client_factory()
        if legacy:
            client.delete(f"/api/tokens/{token_id}")
        else:
            _, path = tokens_path(workspace)
            client.delete(f"{path}/{token_id}")
        typer.echo(f"revoked {token_id}")
