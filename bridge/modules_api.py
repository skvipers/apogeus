"""Owner API mixin for module listing, config persistence, enable/disable, and fork."""

import json
import re
from pathlib import Path

import tomlkit
from apogeus.config import Config
from apogeus.modsystem import catalog
from apogeus.permissions import Action, Level, Risk
from apogeus.modsystem import Manifest, ManifestError

from .store import Fault, require


TMDB_CONFIG_KEYS = {"tmdb_api_key", "api_key", "tmdb_key", "key"}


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
            if i == "cinema" and isinstance(cfg_data, dict):
                cfg_data = {k: v for k, v in cfg_data.items() if str(k).lower() not in TMDB_CONFIG_KEYS}
            loaded_m = self.registry.manifests.get(i)
            loaded = loaded_m is not None and m.status != "deprecated"
            required = i in getattr(self.registry, "always_enabled", ())
            enabled = m.status != "deprecated" and (
                required or (i not in disabled_cfg and (not allowed_cfg or i in allowed_cfg))
            )
            origin_changed = loaded_m is not None and getattr(loaded_m, "origin", None) != getattr(m, "origin", None)
            live_switch = m.tier == "installed" and not origin_changed
            g = graph.get(i) or {}
            receipt = {}
            root = getattr(self.registry, "plugins_dir", None)
            if root and m.path and m.path.is_relative_to(root / ".catalog"):
                receipt = self._read_json(root / ".catalog" / i / "active.json") or {}
            out.append(
                dict(
                    id=i,
                    label=m.name,
                    catalog_package={k: receipt[k] for k in ("source", "version", "sha256") if k in receipt},
                    enabled=enabled,
                    can_disable=not required,
                    stopping=self.registry.draining(i) if hasattr(self.registry, "draining") else False,
                    loaded=loaded,
                    live_switch=live_switch,
                    pending_restart=(not live_switch and m.status != "deprecated" and (enabled != loaded or origin_changed)),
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
                    **({"tmdb_key_configured": self.gateway.has_secret("TMDB_API_KEY")} if i == "cinema" else {}),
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
        m = manifests[module_id]
        loaded = self.registry.manifests.get(module_id)
        def persist():
            self._persist_module_enabled(module_id, enabled)

        if m.tier == "installed" and (loaded is None or loaded.tier == "installed") and bool(loaded) != enabled:
            from apogeus.assistant import Assistant
            require(not enabled or not self.registry.draining(module_id), 409, "module_busy")

            def apply():
                publish = self.registry.prepare_change(module_id, m if enabled else None, Assistant.RESERVED)
                publish(persist)
                return module_id

            self._owner_module_action("modules.enable" if enabled else "modules.disable", module_id, apply)
        else:
            persist()
        return dict(id=module_id, enabled=enabled, modules=self._module_details())

    def _persist_module_enabled(self, module_id, enabled):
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

    def install_catalog_module(self, row, manifest, expected):
        from apogeus.assistant import Assistant
        mid = row["id"]
        require(row["source"] in catalog.sources(self.cfg.home), 409, "source_removed")
        m = self._all_manifests().get(mid)
        require(not m or m.tier == "installed", 409, "module_protected")
        root = self.registry.plugins_dir
        pointer = root / ".catalog" / mid / "active.json"
        previous = json.loads(pointer.read_text("utf-8")) if pointer.exists() else None
        require(not previous or previous["source"] == row["source"], 409, "module_source_conflict")
        if previous == row:
            return dict(modules=self._module_details())
        require(previous == expected, 409, "catalog_changed")
        enabled = not m or next(r["enabled"] for r in self._module_details() if r["id"] == mid)
        current = self.registry._apis.get(mid)
        if self.registry.draining(mid) or (current and current.busy()):
            raise Fault(409, "module_busy")

        def persist():
            catalog.write_atomic(pointer, row)
            try:
                if not m:
                    self._persist_module_enabled(mid, True)
            except Exception:
                if previous:
                    catalog.write_atomic(pointer, previous)
                else:
                    pointer.unlink()
                raise

        def activate():
            if enabled:
                self.registry.prepare_change(mid, manifest, Assistant.RESERVED)(persist)
            else:
                persist()
            return mid

        self._owner_module_action("modules.install", f"{mid} @ {row['source']} ({row['sha256']})", activate)
        return dict(modules=self._module_details())

    def _owner_module_action(self, name, description, apply):
        # The owner-only API receives an explicit button press for this exact target.
        action = Action(name, Level.ASK, description, apply, external=True, risk=Risk.HIGH)
        outcome = self.permissions.submit(action)
        if outcome.pending_id is not None:
            outcome = self.permissions.confirm(outcome.pending_id)
        require(outcome.status in ("done", "reported"), 409, "module_activation_failed")

    def cinema_save_tmdb_key(self, value):
        require("cinema" in self._all_manifests(), 404, "cinema_unavailable")
        try:
            self.gateway.save_tmdb_key(self.cfg.secrets_dir, value)
        except ValueError:
            raise Fault(422, "invalid_tmdb_key") from None
        except OSError:
            raise Fault(503, "secret_save_failed") from None
        return {"tmdb_key_configured": True}

    def module_save_config(self, module_id, config):
        require(
            isinstance(module_id, str)
            and re.fullmatch(r"[a-z][a-z0-9_]{1,31}", module_id)
            and isinstance(config, dict)
        )
        require(module_id in self._all_manifests(), 404, "not_found")
        if module_id == "cinema":
            require(not any(k.lower() in TMDB_CONFIG_KEYS for k in config), 422, "use_tmdb_key_setting")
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
