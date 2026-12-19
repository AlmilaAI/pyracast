import ast
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

GUARDED_STATES: dict[str, frozenset[str]] = {
    "MeterRequirement": frozenset({"completed", "failed"}),
    "OfficialScheduleJob": frozenset({"succeeded", "superseded", "awaiting_publication"}),
    "ScheduleDiscoveryJob": frozenset({"succeeded"}),
}

ALLOWLIST: dict[tuple[str, str, str, str], tuple[int, str]] = {
    (
        "tests/test_official_schedule_jobs.py",
        "test_a_superseded_collection_job_cannot_publish_under_a_still_valid_account_permit.supersede",
        "OfficialScheduleJob",
        "superseded",
    ): (
        1,
        (
            "Mid-flight lost-lease refusal test: supersedes the job while the worker "
            "holds an active account permit."
        ),
    ),
    (
        "tests/support/job_states.py",
        "seed_completed_meter_history",
        "MeterRequirement",
        "completed",
    ): (
        1,
        (
            "Audited set-based bulk backdrop builder proved equivalent to "
            "acquire_meter_period by the footprint-equivalence pin."
        ),
    ),
}

ENUM_VALUES: dict[tuple[str, str], str] = {
    ("EpiasJobStatus", "PENDING"): "pending",
    ("EpiasJobStatus", "RUNNING"): "running",
    ("EpiasJobStatus", "SUCCEEDED"): "succeeded",
    ("EpiasJobStatus", "FAILED"): "failed",
    ("EpiasJobStatus", "SUPERSEDED"): "superseded",
    ("EpiasJobStatus", "AWAITING_PUBLICATION"): "awaiting_publication",
    ("RequirementState", "PENDING"): "pending",
    ("RequirementState", "RUNNING"): "running",
    ("RequirementState", "COMPLETE"): "completed",
    ("RequirementState", "PARTIAL"): "partial",
    ("RequirementState", "EMPTY"): "empty",
    ("RequirementState", "FAILED"): "failed",
    ("RequirementState", "SUPERSEDED"): "superseded",
}

KNOWN_RETURN_MODELS: dict[str, str] = {
    "bind_projection": "MeterRequirement",
    "complete_meter_requirement": "MeterRequirement",
    "fail_meter_requirement": "MeterRequirement",
    "succeed_official_schedule_job": "OfficialScheduleJob",
    "supersede_official_schedule_job": "OfficialScheduleJob",
    "await_official_schedule_publication": "OfficialScheduleJob",
    "succeed_schedule_discovery_job": "ScheduleDiscoveryJob",
}

KNOWN_ATTR_MODELS: dict[str, str] = {
    "requirement": "MeterRequirement",
    "meterrequirement_set": "MeterRequirement",
    "officialschedulejob_set": "OfficialScheduleJob",
    "official_schedule_discovery": "ScheduleDiscoveryJob",
}

QUERYSET_CHAIN_METHODS: frozenset[str] = frozenset(
    {
        "all",
        "filter",
        "exclude",
        "order_by",
        "select_related",
        "prefetch_related",
        "select_for_update",
        "distinct",
        "annotate",
        "alias",
        "only",
        "defer",
        "using",
        "reverse",
        "none",
        "get",
        "first",
        "last",
        "earliest",
        "latest",
        "create",
    }
)

WRITE_METHODS: frozenset[str] = frozenset({"update", "create", "get_or_create", "update_or_create"})
DYNAMIC_STATE = "<dynamic>"


@dataclass(frozen=True, slots=True)
class RawStatusWrite:
    path: str
    line: int
    scope: str
    model: str
    state: str
    form: str


@dataclass
class _ScopeEnv:
    var_models: dict[str, str]
    dict_status: dict[str, ast.expr | None]
    const_values: dict[str, frozenset[str]]
    last_status_write: dict[str, str]

    def child(self) -> _ScopeEnv:
        return _ScopeEnv(
            var_models=dict(self.var_models),
            dict_status=dict(self.dict_status),
            const_values=dict(self.const_values),
            last_status_write={},
        )


def _annotation_model(
    annotation: ast.expr | None,
    guarded_models: frozenset[str],
    aliases: Mapping[str, str],
) -> str | None:
    if annotation is None:
        return None
    if isinstance(annotation, ast.Name):
        resolved = aliases.get(annotation.id, annotation.id)
        return resolved if resolved in guarded_models else None
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        resolved = aliases.get(annotation.value, annotation.value)
        return resolved if resolved in guarded_models else None
    if isinstance(annotation, ast.Attribute):
        return annotation.attr if annotation.attr in guarded_models else None
    if isinstance(annotation, ast.Subscript):
        return _annotation_model(annotation.slice, guarded_models, aliases)
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        left = _annotation_model(annotation.left, guarded_models, aliases)
        right = _annotation_model(annotation.right, guarded_models, aliases)
        return left or right
    if isinstance(annotation, ast.Tuple):
        found = {
            model
            for elt in annotation.elts
            if (model := _annotation_model(elt, guarded_models, aliases)) is not None
        }
        return next(iter(found)) if len(found) == 1 else None
    return None


def _dict_status_expr(node: ast.expr) -> tuple[bool, ast.expr | None]:
    if not isinstance(node, ast.Dict):
        return False, None
    for key, value in zip(node.keys, node.values, strict=True):
        if isinstance(key, ast.Constant) and key.value == "status":
            return True, value
    return False, None


def _update_fields_includes_status(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg != "update_fields":
            continue
        value = kw.value
        if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and elt.value == "status":
                    return True
                if not isinstance(elt, ast.Constant):
                    return True
            return False
        return True
    return False


class _FileScanner:
    def __init__(
        self,
        rel_path: str,
        tree: ast.Module,
        guarded: Mapping[str, frozenset[str]],
    ) -> None:
        self.rel_path = rel_path
        self.tree = tree
        self.guarded = guarded
        self.guarded_models = frozenset(guarded)
        self.aliases: dict[str, str] = {}
        self.enum_aliases: dict[str, str] = {}
        self.fn_return_models: dict[str, str] = dict(KNOWN_RETURN_MODELS)
        self.writes: list[RawStatusWrite] = []
        self._collect_imports_and_signatures(tree)

    def _collect_imports_and_signatures(self, tree: ast.Module) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    local = alias.asname or alias.name
                    if alias.name in self.guarded_models:
                        self.aliases[local] = alias.name
                    if alias.name in ("EpiasJobStatus", "RequirementState"):
                        self.enum_aliases[local] = alias.name
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                model = _annotation_model(stmt.returns, self.guarded_models, self.aliases)
                if model is not None:
                    self.fn_return_models[stmt.name] = model
            elif isinstance(stmt, ast.ClassDef):
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        model = _annotation_model(item.returns, self.guarded_models, self.aliases)
                        if model is not None:
                            self.fn_return_models[f"{stmt.name}.{item.name}"] = model

    def scan(self) -> list[RawStatusWrite]:
        env = _ScopeEnv(var_models={}, dict_status={}, const_values={}, last_status_write={})
        self._scan_block(self.tree.body, env, scope="<module>")
        return self.writes

    def _resolve_states(self, expr: ast.expr, env: _ScopeEnv) -> frozenset[str] | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return frozenset({expr.value})
        if isinstance(expr, ast.Attribute):
            if expr.attr == "value":
                return self._resolve_states(expr.value, env)
            if isinstance(expr.value, ast.Name):
                enum_name = self.enum_aliases.get(expr.value.id, expr.value.id)
                if (enum_name, expr.attr) in ENUM_VALUES:
                    return frozenset({ENUM_VALUES[(enum_name, expr.attr)]})
            return None
        if isinstance(expr, ast.Name):
            return env.const_values.get(expr.id)
        if isinstance(expr, ast.IfExp):
            body = self._resolve_states(expr.body, env)
            orelse = self._resolve_states(expr.orelse, env)
            if body is None or orelse is None:
                return None
            return body | orelse
        return None

    def _classify_state(self, model: str, expr: ast.expr, env: _ScopeEnv) -> str | None:
        states = self._resolve_states(expr, env)
        guarded_states = self.guarded[model]
        if states is None:
            return DYNAMIC_STATE
        hit = states & guarded_states
        if not hit:
            return None
        if len(hit) == 1 and len(states) == 1:
            return next(iter(hit))
        if len(hit) == 1:
            return next(iter(hit))
        return DYNAMIC_STATE

    def _expr_model(self, expr: ast.expr, env: _ScopeEnv) -> str | None:
        if isinstance(expr, ast.Name):
            if expr.id in self.aliases:
                return self.aliases[expr.id]
            if expr.id in self.guarded_models:
                return expr.id
            return env.var_models.get(expr.id)
        if isinstance(expr, ast.Attribute):
            if expr.attr in self.guarded_models:
                return expr.attr
            if (
                expr.attr in KNOWN_ATTR_MODELS
                and KNOWN_ATTR_MODELS[expr.attr] in self.guarded_models
            ):
                return KNOWN_ATTR_MODELS[expr.attr]
            if expr.attr == "objects":
                return self._expr_model(expr.value, env)
            return None
        if isinstance(expr, ast.Subscript):
            return self._expr_model(expr.value, env)
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Name):
                if expr.func.id == "type" and len(expr.args) == 1:
                    return self._expr_model(expr.args[0], env)
                if expr.func.id in ("list", "tuple", "set", "iter", "next") and expr.args:
                    return self._expr_model(expr.args[0], env)
                if expr.func.id in self.aliases:
                    return self.aliases[expr.func.id]
                if expr.func.id in self.guarded_models:
                    return expr.func.id
                return self.fn_return_models.get(expr.func.id)
            if isinstance(expr.func, ast.Attribute):
                if expr.func.attr in QUERYSET_CHAIN_METHODS:
                    return self._expr_model(expr.func.value, env)
                if expr.func.attr in self.guarded_models:
                    return expr.func.attr
                if isinstance(expr.func.value, ast.Name):
                    qualified = f"{expr.func.value.id}.{expr.func.attr}"
                    if qualified in self.fn_return_models:
                        return self.fn_return_models[qualified]
                return self.fn_return_models.get(expr.func.attr)
        return None

    def _record(self, line: int, scope: str, model: str, state: str, form: str) -> None:
        self.writes.append(RawStatusWrite(self.rel_path, line, scope, model, state, form))

    def _check_status_kwargs(
        self,
        call: ast.Call,
        model: str,
        form: str,
        env: _ScopeEnv,
        scope: str,
        *,
        check_defaults: bool = False,
    ) -> None:
        for kw in call.keywords:
            if kw.arg == "status":
                state = self._classify_state(model, kw.value, env)
                if state is not None:
                    self._record(call.lineno, scope, model, state, form)
            elif check_defaults and kw.arg == "defaults":
                found, value = _dict_status_expr(kw.value)
                if found and value is not None:
                    state = self._classify_state(model, value, env)
                    if state is not None:
                        self._record(call.lineno, scope, model, state, f"{form}(defaults)")
                elif isinstance(kw.value, ast.Name) and kw.value.id in env.dict_status:
                    stored = env.dict_status[kw.value.id]
                    if stored is not None:
                        state = self._classify_state(model, stored, env)
                        if state is not None:
                            self._record(call.lineno, scope, model, state, f"{form}(defaults)")
                    else:
                        self._record(call.lineno, scope, model, DYNAMIC_STATE, f"{form}(defaults)")
            elif kw.arg is None:
                found, value = _dict_status_expr(kw.value)
                if found and value is not None:
                    state = self._classify_state(model, value, env)
                    if state is not None:
                        self._record(call.lineno, scope, model, state, f"{form}(**dict)")
                elif isinstance(kw.value, ast.Name) and kw.value.id in env.dict_status:
                    stored = env.dict_status[kw.value.id]
                    if stored is not None:
                        state = self._classify_state(model, stored, env)
                        if state is not None:
                            self._record(call.lineno, scope, model, state, f"{form}(**dict)")
                    else:
                        self._record(call.lineno, scope, model, DYNAMIC_STATE, f"{form}(**dict)")

    def _inspect_expr(self, expr: ast.expr, env: _ScopeEnv, scope: str) -> None:
        if isinstance(expr, ast.Lambda):
            child = env.child()
            self._inspect_expr(expr.body, child, scope)
            return
        if isinstance(expr, ast.Call):
            for arg in expr.args:
                self._inspect_expr(arg, env, scope)
            for kw in expr.keywords:
                self._inspect_expr(kw.value, env, scope)
            self._inspect_expr(expr.func, env, scope)
            self._check_call(expr, env, scope)
            return
        for subnode in ast.iter_child_nodes(expr):
            if isinstance(subnode, ast.expr):
                self._inspect_expr(subnode, env, scope)

    def _check_call(self, call: ast.Call, env: _ScopeEnv, scope: str) -> None:
        if isinstance(call.func, ast.Name):
            if call.func.id == "setattr" and len(call.args) >= 3:
                target_model = self._expr_model(call.args[0], env)
                if (
                    target_model is not None
                    and isinstance(call.args[1], ast.Constant)
                    and call.args[1].value == "status"
                ):
                    state = self._classify_state(target_model, call.args[2], env)
                    if state is not None:
                        self._record(call.lineno, scope, target_model, state, "setattr")
                return
            model = self.aliases.get(call.func.id, call.func.id)
            if model in self.guarded_models:
                self._check_status_kwargs(call, model, f"{model}(...)", env, scope)
            return
        if isinstance(call.func, ast.Attribute):
            method = call.func.attr
            if method in self.guarded_models:
                self._check_status_kwargs(call, method, f"{method}(...)", env, scope)
                return
            owner_model = self._expr_model(call.func.value, env)
            if owner_model is None:
                return
            if method in WRITE_METHODS:
                self._check_status_kwargs(
                    call,
                    owner_model,
                    f".{method}()",
                    env,
                    scope,
                    check_defaults=method in ("get_or_create", "update_or_create"),
                )
            elif method == "save" and _update_fields_includes_status(call):
                target_key = ast.unparse(call.func.value)
                last = env.last_status_write.get(target_key)
                if last in ("unguarded", "flagged"):
                    return
                self._record(call.lineno, scope, owner_model, DYNAMIC_STATE, "save(update_fields)")

    def _bind_target(self, target: ast.expr, value: ast.expr, env: _ScopeEnv) -> None:
        if isinstance(target, ast.Name):
            model = self._expr_model(value, env)
            if model is not None:
                env.var_models[target.id] = model
            else:
                env.var_models.pop(target.id, None)
            found, status_expr = _dict_status_expr(value)
            if found:
                env.dict_status[target.id] = status_expr
            elif isinstance(value, ast.Dict):
                env.dict_status.pop(target.id, None)
            else:
                env.dict_status.pop(target.id, None)
            states = self._resolve_states(value, env)
            if states is not None:
                env.const_values[target.id] = states
            else:
                env.const_values.pop(target.id, None)
        elif isinstance(target, (ast.Tuple, ast.List)):
            if (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Attribute)
                and value.func.attr in ("get_or_create", "update_or_create")
                and target.elts
                and isinstance(target.elts[0], ast.Name)
            ):
                model = self._expr_model(value.func.value, env)
                if model is not None:
                    env.var_models[target.elts[0].id] = model
            elif isinstance(value, (ast.Tuple, ast.List)) and len(target.elts) == len(value.elts):
                for sub_t, sub_v in zip(target.elts, value.elts, strict=True):
                    self._bind_target(sub_t, sub_v, env)
            else:
                seq_model = self._expr_model(value, env)
                if seq_model is not None:
                    for sub_t in target.elts:
                        if isinstance(sub_t, ast.Name):
                            env.var_models[sub_t.id] = seq_model

    def _handle_attr_assign(
        self, target: ast.Attribute, value: ast.expr, lineno: int, env: _ScopeEnv, scope: str
    ) -> None:
        if target.attr != "status":
            return
        model = self._expr_model(target.value, env)
        if model is None:
            return
        target_key = ast.unparse(target.value)
        state = self._classify_state(model, value, env)
        if state is not None:
            self._record(lineno, scope, model, state, "attr.status =")
            env.last_status_write[target_key] = "flagged"
        else:
            env.last_status_write[target_key] = "unguarded"

    def _handle_subscript_assign(
        self, target: ast.Subscript, value: ast.expr, env: _ScopeEnv
    ) -> None:
        if (
            isinstance(target.value, ast.Name)
            and isinstance(target.slice, ast.Constant)
            and target.slice.value == "status"
        ):
            env.dict_status[target.value.id] = value

    def _scan_function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        env: _ScopeEnv,
        scope: str,
    ) -> None:
        for dec in node.decorator_list:
            self._inspect_expr(dec, env, scope)
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
            self._inspect_expr(default, env, scope)
        fn_scope = node.name if scope == "<module>" else f"{scope}.{node.name}"
        child = env.child()
        all_args = [
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ]
        if node.args.vararg is not None:
            all_args.append(node.args.vararg)
        if node.args.kwarg is not None:
            all_args.append(node.args.kwarg)
        for arg in all_args:
            child.const_values.pop(arg.arg, None)
            child.dict_status.pop(arg.arg, None)
            model = _annotation_model(arg.annotation, self.guarded_models, self.aliases)
            if model is not None:
                child.var_models[arg.arg] = model
            else:
                child.var_models.pop(arg.arg, None)
        self._scan_block(node.body, child, fn_scope)

    def _scan_block(self, stmts: list[ast.stmt], env: _ScopeEnv, scope: str) -> None:
        for stmt in stmts:
            self._scan_stmt(stmt, env, scope)

    def _scan_stmt(self, stmt: ast.stmt, env: _ScopeEnv, scope: str) -> None:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._scan_function(stmt, env, scope)
            return
        if isinstance(stmt, ast.ClassDef):
            for dec in stmt.decorator_list:
                self._inspect_expr(dec, env, scope)
            cls_scope = stmt.name if scope == "<module>" else f"{scope}.{stmt.name}"
            self._scan_block(stmt.body, env.child(), cls_scope)
            return
        if isinstance(stmt, ast.Assign):
            self._inspect_expr(stmt.value, env, scope)
            for target in stmt.targets:
                if isinstance(target, ast.Attribute):
                    self._handle_attr_assign(target, stmt.value, stmt.lineno, env, scope)
                elif isinstance(target, ast.Subscript):
                    self._handle_subscript_assign(target, stmt.value, env)
                else:
                    self._bind_target(target, stmt.value, env)
            return
        if isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                self._inspect_expr(stmt.value, env, scope)
            if isinstance(stmt.target, ast.Name):
                ann_model = _annotation_model(stmt.annotation, self.guarded_models, self.aliases)
                if ann_model is not None:
                    env.var_models[stmt.target.id] = ann_model
                elif stmt.value is not None:
                    self._bind_target(stmt.target, stmt.value, env)
                if stmt.value is not None:
                    found, status_expr = _dict_status_expr(stmt.value)
                    if found:
                        env.dict_status[stmt.target.id] = status_expr
                    states = self._resolve_states(stmt.value, env)
                    if states is not None:
                        env.const_values[stmt.target.id] = states
                    else:
                        env.const_values.pop(stmt.target.id, None)
            elif isinstance(stmt.target, ast.Attribute) and stmt.value is not None:
                self._handle_attr_assign(stmt.target, stmt.value, stmt.lineno, env, scope)
            return
        if isinstance(stmt, ast.Expr):
            if (
                isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Attribute)
                and stmt.value.func.attr == "update"
                and isinstance(stmt.value.func.value, ast.Name)
            ):
                if stmt.value.args:
                    found, status_expr = _dict_status_expr(stmt.value.args[0])
                    if found:
                        env.dict_status[stmt.value.func.value.id] = status_expr
                for kw in stmt.value.keywords:
                    if kw.arg == "status":
                        env.dict_status[stmt.value.func.value.id] = kw.value
            self._inspect_expr(stmt.value, env, scope)
            return
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            self._inspect_expr(stmt.iter, env, scope)
            iter_model = self._expr_model(stmt.iter, env)
            if isinstance(stmt.target, ast.Name) and iter_model is not None:
                env.var_models[stmt.target.id] = iter_model
            self._scan_block(stmt.body, env, scope)
            self._scan_block(stmt.orelse, env, scope)
            return
        if isinstance(stmt, ast.If):
            self._inspect_expr(stmt.test, env, scope)
            then_env = env.child()
            else_env = env.child()
            self._scan_block(stmt.body, then_env, scope)
            self._scan_block(stmt.orelse, else_env, scope)
            for name, model in then_env.var_models.items():
                if name not in env.var_models:
                    env.var_models[name] = model
            for name, model in else_env.var_models.items():
                if name not in env.var_models:
                    env.var_models[name] = model
            return
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self._inspect_expr(item.context_expr, env, scope)
                if item.optional_vars is not None:
                    self._bind_target(item.optional_vars, item.context_expr, env)
            self._scan_block(stmt.body, env, scope)
            return
        if isinstance(stmt, ast.Try):
            self._scan_block(stmt.body, env, scope)
            for handler in stmt.handlers:
                self._scan_block(handler.body, env, scope)
            self._scan_block(stmt.orelse, env, scope)
            self._scan_block(stmt.finalbody, env, scope)
            return
        if isinstance(stmt, ast.While):
            self._inspect_expr(stmt.test, env, scope)
            self._scan_block(stmt.body, env, scope)
            self._scan_block(stmt.orelse, env, scope)
            return
        if isinstance(stmt, (ast.Return, ast.Assert, ast.Raise, ast.Delete, ast.AugAssign)):
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.expr):
                    self._inspect_expr(child, env, scope)


def find_raw_status_writes(
    root: Path,
    guarded: Mapping[str, frozenset[str]] = GUARDED_STATES,
) -> list[RawStatusWrite]:
    prefix = "tests/" if root.name == "tests" else ""
    writes: list[RawStatusWrite] = []
    for path in sorted(root.rglob("*.py")):
        rel_path = f"{prefix}{path.relative_to(root).as_posix()}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        writes.extend(_FileScanner(rel_path, tree, guarded).scan())
    return writes
