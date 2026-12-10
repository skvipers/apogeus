"""Owner API mixin for T3-like provider discovery, connection CRUD, role assignment, and per-agent overrides."""

from apogeus.assistant import Reply
from apogeus.llm.model_catalog import ROLE_META, discover_providers, test_connection
from apogeus.llm.models import custom_binary_summary
from apogeus.llm.provider_installer import (
    INSTALLABLE_PROVIDERS,
    InstallError,
    authenticate_provider,
    install_provider,
    managed_info,
    uninstall_provider,
)
from apogeus.llm.providers import ProviderError
from apogeus.permissions import Action, Level, Risk
from apogeus.selfdev.agents import AgentError

from .first_contact import begin_probe, end_probe
from .store import Fault, require


class ModelsApiMixin:
    def _capture_model_action(self, outcome, yes_label: str, *, db=None) -> str:
        aid = str(outcome.pending_id)
        if getattr(self, "assistant", None) is None:
            return aid
        reply = Reply(outcome.text, buttons=self.assistant.confirm_buttons(int(aid), yes_label))
        if db is not None:
            self.capture(db, reply, "core")
        elif getattr(self, "store", None) is not None:
            with self.store.tx() as conn_db:
                self.capture(conn_db, reply, "core")
        return aid
    def _emit_models_updated(self, view: dict, db=None) -> None:
        if getattr(self, "store", None) is None:
            return
        if db is not None:
            self.store.emit(db, "models.updated", view)
            return
        try:
            with self.store.tx() as conn_db:
                self.store.emit(conn_db, "models.updated", view)
        except Exception:
            pass

    def models_view(self, *, probe_ollama: bool = True, probe_acp: bool = False, use_cached_catalog: bool = False) -> dict:
        require(getattr(self, "models", None) is not None, 503, "models_unavailable")
        snap = self.models.snapshot()
        cached = getattr(self, "_cached_models_catalog", None)
        if use_cached_catalog and isinstance(cached, list):
            catalog = cached
        else:
            catalog = discover_providers(self.cfg, self.gateway, probe_ollama=probe_ollama, probe_acp=probe_acp)
            self._cached_models_catalog = catalog
        agents = self.agents.describe_all() if getattr(self, "agents", None) is not None else []
        return dict(
            machines=self.workspace.executor_catalog() if getattr(self, "workspace", None) else [],
            catalog=catalog,
            connections=snap["connections"],
            roles=snap["roles"],
            role_meta=ROLE_META,
            agents=agents,
            instance_limits=snap["instance_limits"],
        )

    def model_connection_upsert(self, payload: dict, *, db=None) -> dict:
        require(getattr(self, "models", None) is not None, 503, "models_unavailable")
        require(isinstance(payload, dict))
        conn_id = payload.get("id")
        require(isinstance(conn_id, str) and conn_id.strip())
        spec = dict(payload)
        spec.pop("id", None)
        try:
            cid, clean = self.models.validate_connection(conn_id.strip(), spec, self.cfg, self.gateway)
        except (ValueError, ProviderError) as exc:
            raise Fault(422, str(exc)) from None
        custom = custom_binary_summary(clean)
        if custom:
            require(getattr(self, "permissions", None) is not None, 503, "permissions_unavailable")
            in_tx = [True]
            saved_view: list[dict] = []

            def run_upsert() -> str:
                self.models.upsert_connection(self.cfg.home, self.cfg, self.gateway, cid, clean)
                if hasattr(self, "reload_models"):
                    self.reload_models()
                view = self.models_view(probe_ollama=False, use_cached_catalog=True)
                saved_view.append(view)
                self._emit_models_updated(view, db=db if in_tx[0] else None)
                return f"Подключение «{cid}» ({clean['kind']}) сохранено."

            desc = f"Добавить подключение «{cid}» ({clean['kind']}) с запуском пользовательского бинарника ({custom})"
            try:
                outcome = self.permissions.submit(
                    Action("models.custom_binary", Level.ASK, desc, run_upsert, terse=True, risk=Risk.HIGH,
                           fingerprint=f"add:{cid}:{clean['kind']}:{custom}")
                )
            finally:
                in_tx[0] = False
            if outcome.pending_id is not None:
                aid = self._capture_model_action(outcome, "Сохранить", db=db)
                view = self.models_view(probe_ollama=False, use_cached_catalog=True)
                return dict(
                    id=cid,
                    status="pending",
                    action_id=aid,
                    can_always=bool(self.permissions.can_always(int(aid))),
                    text=outcome.text,
                    **view,
                )
            if outcome.status == "failed" or not saved_view:
                raise Fault(422, outcome.text)
            return dict(id=cid, **saved_view[0])
        try:
            self.models.upsert_connection(self.cfg.home, self.cfg, self.gateway, cid, clean)
            if hasattr(self, "reload_models"):
                self.reload_models()
        except (ValueError, ProviderError) as exc:
            raise Fault(422, str(exc)) from None
        view = self.models_view(probe_ollama=False, use_cached_catalog=True)
        self._emit_models_updated(view, db=db)
        return dict(id=cid, **view)

    def model_connection_delete(self, conn_id: str, *, db=None) -> dict:
        require(getattr(self, "models", None) is not None, 503, "models_unavailable")
        require(isinstance(conn_id, str) and conn_id.strip())
        cid = conn_id.strip()
        try:
            self.models.remove_connection(self.cfg.home, self.cfg, self.gateway, cid)
            if hasattr(self, "reload_models"):
                self.reload_models()
        except KeyError:
            raise Fault(404, "not_found") from None
        except ValueError as exc:
            raise Fault(409, str(exc)) from None
        view = self.models_view(probe_ollama=False, use_cached_catalog=True)
        self._emit_models_updated(view, db=db)
        return dict(deleted=cid, **view)

    def model_connection_test(self, conn_id: str) -> dict:
        require(getattr(self, "models", None) is not None, 503, "models_unavailable")
        require(getattr(self, "permissions", None) is not None, 503, "permissions_unavailable")
        require(isinstance(conn_id, str) and conn_id.strip())
        cid = conn_id.strip()
        require(cid in self.models.connections, 404, "not_found")
        conn = self.models.connections[cid]
        custom = custom_binary_summary(conn)
        is_echo = conn.kind == "echo" and not custom
        level = Level.FREE if is_echo else Level.ASK
        risk = Risk.TRIVIAL if is_echo else (Risk.HIGH if custom else Risk.MEDIUM)
        action_name = "models.custom_binary" if custom else "models.test"
        if custom:
            desc = f"Запустить пробный запрос подключения «{cid}» ({conn.kind}, пользовательский бинарник: {custom})"
        else:
            model_tail = f", {conn.model}" if conn.model else ""
            desc = f"Проверить подключение модели «{cid}» ({conn.kind}{model_tail})"
        fp = f"test:{cid}:{conn.kind}:{conn.model}:{custom}"
        result_box: list[dict] = []
        action_id = None

        def run_test() -> str:
            cur = self.models.connections.get(cid)
            if cur is not conn or cur.provider is None:
                raise RuntimeError(f"Подключение «{cid}» изменилось. Повторите проверку.")
            probe = begin_probe(self, cur)
            res = test_connection(self.models, cid, data_dir=self.cfg.data_dir)
            end_probe(self, cur, probe, res)
            result_box.append(res)
            if action_id is not None:
                from .store import get
                with self.store.tx() as db:
                    action = get(db, "actions", action_id)
                    action["probe_result"] = res
                    self.action(db, action, action["state"])
            if not res["ok"]:
                raise RuntimeError(res.get("error") or "ошибка проверки подключения")
            m = f", {res['model']}" if res.get("model") else ""
            return f"Подключение {res['id']}: OK ({res['latency_ms']} мс{m}) — «{res['reply']}»"

        outcome = self.permissions.submit(
            Action(action_name, level, desc, run_test, terse=True, risk=risk, fingerprint=fp)
        )
        if outcome.pending_id is not None:
            action_id = str(outcome.pending_id)
            aid = self._capture_model_action(outcome, "Проверить")
            return {
                "id": cid,
                "ok": False,
                "status": "pending",
                "action_id": aid,
                "can_always": bool(self.permissions.can_always(int(aid))),
                "text": outcome.text,
                "latency_ms": 0,
                "model": str(conn.model or ""),
                "reply": "",
                "needs_auth": False,
                "error": "",
            }
        if result_box:
            return result_box[0]
        raise Fault(422, outcome.text)

    def model_roles_update(self, payload: dict, *, db=None) -> dict:
        require(getattr(self, "models", None) is not None, 503, "models_unavailable")
        require(isinstance(payload, dict))
        roles_patch = payload.get("roles") if isinstance(payload.get("roles"), dict) else payload
        require(isinstance(roles_patch, dict) and bool(roles_patch))
        try:
            self.models.set_roles(self.cfg.home, self.cfg, self.gateway, roles_patch)
            if hasattr(self, "reload_models"):
                self.reload_models()
        except ValueError as exc:
            raise Fault(422, str(exc)) from None
        view = self.models_view(probe_ollama=False, use_cached_catalog=True)
        self._emit_models_updated(view, db=db)
        return view

    def model_agent_update(self, agent_name: str, payload: dict, *, db=None) -> dict:
        require(getattr(self, "agents", None) is not None, 503, "agents_unavailable")
        require(isinstance(agent_name, str) and agent_name.strip())
        require(isinstance(payload, dict))
        provider = payload.get("provider") if "provider" in payload else None
        model = payload.get("model") if "model" in payload else None
        require(provider is not None or model is not None)
        if provider is not None:
            require(isinstance(provider, str))
        if model is not None:
            require(isinstance(model, str))
        try:
            self.agents.set_agent_model(agent_name.strip(), provider=provider, model=model)
        except AgentError as exc:
            msg = str(exc)
            if msg.startswith("нет агента"):
                raise Fault(404, "not_found") from None
            raise Fault(422, msg) from None
        view = self.models_view(probe_ollama=False, use_cached_catalog=True)
        self._emit_models_updated(view, db=db)
        return dict(agent=agent_name.strip(), **view)

    def model_catalog_install(self, kind: str) -> dict:
        require(getattr(self, "models", None) is not None, 503, "models_unavailable")
        require(getattr(self, "permissions", None) is not None, 503, "permissions_unavailable")
        k = str(kind or "").strip().lower()
        require(k in INSTALLABLE_PROVIDERS, 422, f"install_unsupported:{k}")
        meta = INSTALLABLE_PROVIDERS[k]
        desc = f"Установить провайдер «{k}» ({meta['label']}) из ACP Registry в папку экземпляра и опросить модели"
        result_box: list[tuple[dict, dict]] = []

        def run_install() -> str:
            res = install_provider(self.cfg.data_dir, k, gateway=self.gateway)
            view = self.models_view(probe_ollama=False, probe_acp=False)
            self._emit_models_updated(view)
            result_box.append((res, view))
            return res["detail"]

        outcome = self.permissions.submit(
            Action(f"models.install.{k}", Level.ASK, desc, run_install, terse=True, risk=Risk.HIGH,
                   fingerprint=f"install:{k}")
        )
        if outcome.pending_id is not None:
            aid = self._capture_model_action(outcome, "Установить")
            view = self.models_view(probe_ollama=False, use_cached_catalog=True)
            return dict(
                status="pending",
                action_id=aid,
                can_always=bool(self.permissions.can_always(int(aid))),
                text=outcome.text,
                install={"ok": False, "kind": k, "status": "pending", "action_id": aid},
                **view,
            )
        if outcome.status == "failed" or not result_box:
            raise Fault(422, outcome.text)
        res, view = result_box[0]
        return dict(install=res, **view)

    def model_catalog_uninstall(self, kind: str) -> dict:
        require(getattr(self, "models", None) is not None, 503, "models_unavailable")
        k = str(kind or "").strip().lower()
        require(k in INSTALLABLE_PROVIDERS, 422, f"uninstall_unsupported:{k}")
        try:
            res = uninstall_provider(self.cfg.data_dir, k)
        except InstallError as exc:
            raise Fault(422, str(exc)) from None
        view = self.models_view(probe_ollama=False, probe_acp=False)
        self._emit_models_updated(view)
        return dict(uninstall=res, **view)

    def model_catalog_auth(self, kind: str, payload: dict | None = None) -> dict:
        require(getattr(self, "models", None) is not None, 503, "models_unavailable")
        require(getattr(self, "permissions", None) is not None, 503, "permissions_unavailable")
        k = str(kind or "").strip().lower()
        require(k in INSTALLABLE_PROVIDERS, 422, f"auth_unsupported:{k}")
        if managed_info(self.cfg.data_dir, k) is None:
            raise Fault(422, f"провайдер «{k}» не установлен через менеджер Apogeus")
        method_id = str((payload or {}).get("method_id") or "").strip()
        meta = INSTALLABLE_PROVIDERS[k]
        desc = (
            f"Запустить авторизацию провайдера «{k}» ({meta['label']})"
            + (f" (метод: {method_id})" if method_id else "")
        )
        result_box: list[tuple[dict, dict]] = []

        def run_auth() -> str:
            res = authenticate_provider(self.cfg.data_dir, k, method_id=method_id)
            view = self.models_view(probe_ollama=False, probe_acp=False)
            self._emit_models_updated(view)
            result_box.append((res, view))
            if not res.get("ok"):
                raise RuntimeError(res.get("error") or "ошибка авторизации")
            return res.get("detail") or f"Авторизация {k} выполнена."

        outcome = self.permissions.submit(
            Action(f"models.auth.{k}", Level.ASK, desc, run_auth, terse=True, risk=Risk.HIGH,
                   fingerprint=f"auth:{k}:{method_id}")
        )
        if outcome.pending_id is not None:
            aid = self._capture_model_action(outcome, "Войти")
            view = self.models_view(probe_ollama=False, use_cached_catalog=True)
            return dict(
                status="pending",
                action_id=aid,
                can_always=bool(self.permissions.can_always(int(aid))),
                text=outcome.text,
                auth={"ok": False, "kind": k, "status": "pending", "action_id": aid},
                **view,
            )
        if result_box:
            res, view = result_box[0]
            return dict(auth=res, **view)
        raise Fault(422, outcome.text)
