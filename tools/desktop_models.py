"""JSON entry point for the Windows project's bundled provider runtime.

A desktop that supports patch jobs forwards the discovered boolean patch_contract
on each workspace/executor/exchange (including result delivery). It must pass the
job's patch to this runtime unchanged and forward the returned evidence fields in
result with the original run_id. Catalog protocol versions remain independent.
"""
import json
import sys
import time
from pathlib import Path

from apogeus.config import Config
from apogeus.gateway import Gateway, load_secrets
from apogeus.llm.coderunner import CodeRouter
from apogeus.llm.model_catalog import discover_providers, test_connection
from apogeus.llm.models import ModelRegistry, clean_connection_spec
from apogeus.llm.provider_installer import authenticate_provider, install_provider
from apogeus.selfdev.workspace import execute_project_task


def handle(home, job):
    cfg = Config.load(home)
    gateway = Gateway(load_secrets(cfg.secrets_dir), cfg.get("gateway.allow"), cfg.data_dir / "logs/gateway.jsonl",
                      log_max_bytes=cfg.get("gateway.log_max_bytes", 5242880),
                      secret_allow=cfg.get("gateway.secret_allow", {}))
    for kind, field in (("codex", "codex_path"), ("claude_code", "claude_path")):
        if job.get("binaries", {}).get(kind):
            cfg.data["provider"][field] = job["binaries"][kind]
    op = job["action"]
    if op == "discover":
        return {"catalog": discover_providers(cfg, gateway, probe_acp=bool(job.get("scan"))), "patch_contract": True}
    if op == "install":
        return {"install": install_provider(cfg.data_dir, job["target"], gateway=gateway)}
    if op == "auth":
        return {"auth": authenticate_provider(cfg.data_dir, job["target"])}
    conn = job["connection"]
    # Protocol 1 queued the built-in Codex connection without an explicit ID.
    cid = "codex" if "id" not in conn and conn["kind"] == "codex" else conn["id"]
    cfg.data["providers"] = {cid: clean_connection_spec(conn)}
    registry = ModelRegistry.from_config(cfg, gateway)
    if op == "test":
        return test_connection(registry, cid, data_dir=cfg.data_dir)
    if op != "run":
        raise ValueError("Неизвестная операция")
    runners = CodeRouter(registry, cfg).available_runners()
    runners[cid].desktop = True
    folder = Path(job["folder"])
    router = CodeRouter(registry, cfg, runners=runners)
    result = execute_project_task(
        router, folder, job["prompt"], via=cid, home=cfg.home, patch=job.get("patch"),
        allowed_tools=("Read", "Glob", "Grep", "Edit", "Write"), budget_usd=2,
        reasoning_effort=job.get("effort", ""), review=job.get("task") == "/review",
    )
    log = registry.model_log
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(dict(ts=time.time(), connection_id=cid, provider=conn["kind"],
                                     cost_usd=result["cost_usd"])) + "\n")
    return result


if __name__ == "__main__":
    try:
        response = handle(Path(sys.argv[1]), json.load(sys.stdin.buffer))
    except Exception as exc:
        response = {"failed": True, "text": str(exc)}
    sys.stdout.buffer.write(json.dumps(response, ensure_ascii=False).encode("utf-8"))
