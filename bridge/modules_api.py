"""Owner API mixin for module listing, config persistence, enable/disable, and fork."""

import json
import re
from pathlib import Path

import tomlkit
from apogeus.config import Config
from apogeus.modsystem import Manifest, ManifestError

from .store import Fault, require


class ModulesApiMixin:
    def _all_manifests(self):
        if hasattr(self.registry, "discover_manifests"):
            discovered, _errors = self.registry.discover_manifests()
            manifests = dict(discovered)
            for mid, m in self.registry.manifests.items():
                manifests.setdefault(mid, m)
            return dict(sorted(manifests.items()))
        manifests = dict(self.registry.manifests)
        mod_dir = getattr(self.registry, "modules_dir", None)
        if isinstance(mod_dir, Path) and mod_dir.is_dir():
            for mf in sorted(mod_dir.glob("*/module.toml")):
                mid = mf.parent.name
                if mid not in manifests:
                    try:
                        manifests[mid] = Manifest.load(mf)
                    except Exception:
                        continue
        return dict(sorted(manifests.items()))

    def _module_details(self):
        cmds = getattr(self.registry, "commands", {}) or {}
        jobs = getattr(self.registry, "jobs", []) or []
        directives = getattr(self.registry, "directives", {}) or {}
        config = Config.load(self.cfg.home)
        allowed_cfg = {str(x).strip() for x in (config.get("modules.enabled") or ()) if str(x).strip()}
        disabled_cfg = {
            str(x).strip()
            for x in (config.get("modules.disabled") or ())
            if str(x).strip()
        }
        graph = self.registry.contract_graph() if hasattr(self.registry, "contract_graph") else {}
        out = []
        for i, m in self._all_manifests().items():
            cfg_path = self.cfg.data_dir / "modules" / i / "config.json"
            cfg_data = self._read_json(cfg_path)
            cfg_provider = getattr(self.registry, "providers", {}).get(f"config:{i}")
            if cfg_provider is not None:
                try:
                    provided_cfg = cfg_provider()
                    if isinstance(provided_cfg, dict):
                        cfg_data = provided_cfg
                except Exception:
                    pass
            loaded_m = self.registry.manifests.get(i)
            loaded = loaded_m is not None and m.status != "deprecated"
            required = i in getattr(self.registry, "always_enabled", ())
            enabled = m.status != "deprecated" and (
                required or (i not in disabled_cfg and (not allowed_cfg or i in allowed_cfg))
            )
            origin_changed = loaded_m is not None and getattr(loaded_m, "origin", None) != getattr(m, "origin", None)
            g = graph.get(i) or {}
            out.append(
                dict(
                    id=i,
                    label=m.name,
                    enabled=enabled,
                    can_disable=not required,
                    loaded=loaded,
                    pending_restart=(m.status != "deprecated" and (enabled != loaded or origin_changed)),
                    status=m.status,
                    tier=getattr(m, "tier", "installed"),
                    origin=getattr(m, "origin", "release"),
                    license=getattr(m, "license", "MIT"),
                    modifiable=bool(getattr(m, "modifiable", False)),
                    forkable=bool(getattr(m, "forkable", False)),
                    forked_from=dict(m.forked_from) if getattr(m, "forked_from", None) else None,
                    contracts=getattr(m, "contracts", None) or {},
                    missing_contracts=g.get("missing") or {},
                    description=getattr(m, "hypothesis", "") or "",
                    commands=sorted(
                        c.name
                        for c in cmds.values()
                        if getattr(c, "module_id", None) == i
                    ),
                    directives=sorted(
                        d.name
                        for d in directives.values()
                        if getattr(d, "module_id", None) == i
                    ),
                    jobs=[
                        dict(name=j.name, every_s=j.every_s)
                        for j in jobs
                        if getattr(j, "module_id", None) == i
                    ],
                    config=cfg_data if isinstance(cfg_data, dict) else None,
                    config_descriptions=getattr(m, "config_descriptions", {}),
                    onboarding_fields=[
                        key for key in getattr(loaded_m, "onboarding_fields", [])
                        if enabled and isinstance(cfg_data, dict) and type(cfg_data.get(key)) in (bool, str, int)
                    ],
                )
            )
        return out

    def module_fork(self, module_id):
        require(
            isinstance(module_id, str)
            and re.fullmatch(r"[a-z][a-z0-9_]{1,31}", module_id)
        )
        try:
            forked = self.registry.fork_module(module_id)
        except ManifestError as exc:
            raise Fault(400, str(exc)) from None
        return dict(
            id=forked.id,
            tier=forked.tier,
            origin=forked.origin,
            pending_restart=True,
            modules=self._module_details(),
        )

    def module_set_enabled(self, module_id, enabled):
        require(
            isinstance(module_id, str)
            and re.fullmatch(r"[a-z][a-z0-9_]{1,31}", module_id)
            and isinstance(enabled, bool)
        )
        manifests = self._all_manifests()
        require(module_id in manifests, 404, "not_found")
        require(manifests[module_id].status != "deprecated", 409, "module_deprecated")
        require(enabled or module_id not in getattr(self.registry, "always_enabled", ()), 409, "module_required")
        path = self.cfg.home / "config" / "apogeus.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = (
            tomlkit.parse(path.read_text(encoding="utf-8"))
            if path.exists()
            else tomlkit.document()
        )
        if "modules" not in doc:
            doc["modules"] = tomlkit.table()
        current = {
            str(x).strip()
            for x in (doc["modules"].get("disabled") or ())
            if str(x).strip()
        }
        if enabled:
            current.discard(module_id)
            allow = doc["modules"].get("enabled")
            if allow and module_id not in allow:
                allow.append(module_id)
        else:
            current.add(module_id)
        doc["modules"]["disabled"] = sorted(current)
        tmp = path.with_suffix(".api.tmp")
        tmp.write_text(tomlkit.dumps(doc), encoding="utf-8")
        tmp.replace(path)
        return dict(id=module_id, enabled=enabled, modules=self._module_details())

    def module_save_config(self, module_id, config):
        require(
            isinstance(module_id, str)
            and re.fullmatch(r"[a-z][a-z0-9_]{1,31}", module_id)
            and isinstance(config, dict)
        )
        require(module_id in self._all_manifests(), 404, "not_found")
        if module_id == "atmosphere":
            require(isinstance(config.get("allow_context"), bool), 422, "atmosphere_invalid_allow_context")
        if module_id == "music":
            folders = config.get("folders", [])
            require(isinstance(folders, list) and all(isinstance(path, str) and Path(path).is_absolute()
                    for path in folders), 422, "music_invalid_folders")
            client = config.get("spotify_client_id", "")
            require(isinstance(client, str) and (not client or re.fullmatch(r"[a-fA-F0-9]{32}", client)),
                    422, "music_invalid_spotify_client_id")
        services = getattr(self.registry, "services", {}) or {}
        validator = f"{module_id}.validate_config"
        if validator in services:
            missing = object()
            problem = self.registry.call_service(validator, config, default=missing)
            require(problem is not missing, 503, f"{module_id}_unavailable")
            require(problem is None, 422, problem)
        elif module_id == "experiments":
            require(False, 409, "experiments_unavailable")
        cfg_path = self.cfg.data_dir / "modules" / module_id / "config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".api.tmp")
        tmp.write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        tmp.replace(cfg_path)
        return dict(id=module_id, config=config, modules=self._module_details())

    def module_save_onboarding(self, module_id, changes):
        row = next((m for m in self._module_details() if m["id"] == module_id), None)
        require(row and row["loaded"] and row["enabled"], 409, "module_unavailable")
        config = row["config"]
        require(isinstance(changes, dict) and changes and all(
            k in row["onboarding_fields"] and type(v) is type(config[k]) for k, v in changes.items()
        ), 422, "invalid_module_fields")
        return self.module_save_config(module_id, {**config, **changes})

    def music_add_folder(self, folder):
        provider = self.registry.providers.get("config:music")
        require(provider is not None and "music" in self.registry.manifests
                and "music" not in (Config.load(self.cfg.home).get("modules.disabled") or ()),
                409, "music_unavailable")
        config = provider()
        folders = config.get("folders", [])
        require(isinstance(folders, list), 422, "music_invalid_folders")
        if Path(folder) not in [Path(item) for item in folders if isinstance(item, str)]:
            self.module_save_config("music", {**config, "folders": [*folders, folder]})
        return {"folder": folder}

    def cinema_mark_watched(self, payload):
        require(isinstance(payload, dict))
        title = payload.get("title")
        require(isinstance(title, str) and title.strip())
        year = str(payload.get("year") or "").strip()
        tmdb_id = payload.get("tmdb_id")
        if tmdb_id is not None:
            require(isinstance(tmdb_id, int) and not isinstance(tmdb_id, bool))
        media_type = str(payload.get("media_type") or "movie")
        watched_at = str(payload.get("watched_at") or "").strip()
        status = str(payload.get("status") or "watched")
        services = getattr(self.registry, "services", {}) or {}
        require("cinema.add_watched" in services, 404, "cinema_unavailable")
        rec = self.registry.call_service(
            "cinema.add_watched",
            title.strip(),
            year,
            tmdb_id=tmdb_id,
            media_type=media_type,
            watched_at=watched_at,
            status=status,
            default=None,
        )
        require(isinstance(rec, dict), 503, "cinema_unavailable")
        return dict(item=rec)
