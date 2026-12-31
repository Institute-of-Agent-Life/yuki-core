"""What upstream's deployment bundle asks of the core binary, and of the image built around it."""
import http.client
import json
import tomllib

from tests.harness.service import Service


def fetch(address, path):
    connection = http.client.HTTPConnection(address, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def version(ctx):
    """`yuki setup verify` holds /healthz to the deployment's release. This build carries no release stamp."""
    crate = tomllib.loads((ctx.root / "Cargo.toml").read_text(encoding="utf-8"))["package"]["version"]
    owner = Service(ctx, ctx.working / "install-version")
    owner.command("init", "--memory-mode", "lexical-only")
    with owner.running():
        status, health = fetch(owner.address, "/healthz")
        ctx.equal("the health report names this build's own version beside its state",
                  (status, health["status"], health["database"], health["version"]), (200, "ok", "ok", crate))
        status, meta = fetch(owner.address, "/client/v1/meta")
        ctx.equal("a client and the health report are told one version", (status, meta["server_version"]),
                  (200, crate))


def scenes(ctx):
    version(ctx)
