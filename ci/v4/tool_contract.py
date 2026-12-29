"""python ci/v4/tool_contract.py extract|check

Tool contract 42: the 29 built-in model tools, read from the upstream source pinned at main.

`extract` evaluates the upstream declaration code in baseline/v4/tool-kernel-42/sources and prints
the frozen contract: every tool's name, namespace, effect, result_cacheable, description and
parameters, sorted by name as MainAgentContract.definitions() freezes them. It never imports or runs
the upstream modules: a small evaluator reads their syntax trees and computes only literals, the
helper functions that build schemas, and the one pydantic model the work tools derive a schema from.
Anything else it meets is an error, so a declaration it cannot read exactly is never guessed.

`check` refuses a snapshot whose bytes differ from their pinned blob, and a src/tools/contract-42.json
that differs from what `extract` computes. Upstream assembles the contract with two deployment
features on, memory mutations and the web catalog; ASSUMED names them, and the output records them.
"""

import ast
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "baseline/v4/tool-kernel-42"
LOCK = BASE / "sources.lock.json"
GOLDEN = ROOT / "src/tools/contract-42.json"

# MainAgentContract.definitions() at main: the registry's core, artifact and automation providers, then
# the short note, the Work controls and the subtask tools, frozen sorted by name (version 42).
ENTRIES = (
    ("yuki.services.agent_tools", "AgentToolService.definitions"),
    ("yuki.services.chat", "ChatService._build_tool_registry"),
    ("yuki.automation.tools", "AutomationToolService.definitions"),
    ("yuki.services.management_tool", "MANAGEMENT_TOOL"),
    ("yuki.workspace.short_state", "STATE_TOOL"),
    ("yuki.runtime.work_control", "work_control_tools"),
    ("yuki.runtime.subagent_tools", "subagent_tools"),
)
# The conditions upstream declares tools under, each taken as the 29-tool deployment has it.
ASSUMED = {
    "self._memory_mutations is not None": "memory mutations configured: save_memory and edit_memory",
    "self._web_catalog_enabled()": "web catalog enabled: web_search and read_webpage",
}
CHAT_TOOL_DEFAULTS = {"namespace": "", "effect": "", "result_cacheable": True}


class Unreadable(Exception):
    """The evaluator met code it does not compute; the contract is not guessed."""


def git_blob(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class Module:
    def __init__(self, name, path):
        self.name, self.path = name, path
        self.tree = ast.parse(path.read_bytes(), filename=str(path))
        self.defs = {}
        self.assigns = {}
        self.imports = {}
        for node in self.tree.body:
            self.index(node, "")

    def index(self, node, prefix):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.defs[prefix + node.name] = node
        elif isinstance(node, ast.ClassDef):
            self.defs[prefix + node.name] = node
            for child in node.body:
                self.index(child, prefix + node.name + ".")
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            self.assigns[prefix + node.targets[0].id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            self.assigns[prefix + node.target.id] = node.value
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                self.imports[alias.asname or alias.name] = (node.module, alias.name)


class Opaque:
    """A value the declarations receive but must never read."""

    def __init__(self, name):
        self.name = name


class Function:
    def __init__(self, module, node, owner):
        self.module, self.node, self.owner = module, node, owner


class Upstream:
    def __init__(self, sources):
        self.modules = {}
        for path in sorted(sources.rglob("*.py")):
            relative = path.relative_to(sources).with_suffix("")
            parts = relative.parts[1:] if relative.parts[0] == "src" else relative.parts
            self.modules[".".join(parts)] = Module(".".join(parts), path)
        self.assumed = []

    def module(self, name):
        if name not in self.modules:
            raise Unreadable(f"no snapshot of {name}")
        return self.modules[name]

    def resolve(self, module, name):
        """A module-level name: a function, a class, a computed value, or an import followed."""
        if name in module.defs:
            node = module.defs[name]
            if isinstance(node, ast.ClassDef):
                return ("class", module, node)
            return Function(module, node, None)
        if name in module.assigns:
            return self.value(module.assigns[name], Scope(self, module, {}, None))
        if name in module.imports:
            source, original = module.imports[name]
            if source not in self.modules and original in BUILTINS:
                return BUILTINS[original]  # ChatTool from yuki.domain.messages, Field from pydantic
            return self.resolve(self.module(source), original)
        if name in BUILTINS:
            return BUILTINS[name]
        raise Unreadable(f"{module.name}: unknown name {name}")

    def value(self, node, scope):
        return Evaluator(self, scope).expr(node)

    def entry(self, module_name, qualified):
        module = self.module(module_name)
        node = module.defs.get(qualified)
        if node is None:
            value = self.resolve(module, qualified)
            return [value]
        owner = qualified.rsplit(".", 1)[0] if "." in qualified else None
        if qualified == "ChatService._build_tool_registry":
            # The artifact reader is declared inside a lambda handed to the registry; read only the
            # ChatTool constructions there, each a literal.
            return [self.value(call, Scope(self, module, {}, owner)) for call in ast.walk(node)
                    if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "ChatTool"]
        # The declaration-only runtime upstream passes; a declaration that read it would be refused.
        params = [p.arg for p in node.args.posonlyargs + node.args.args if p.arg != "self"]
        result = self.call(Function(module, node, owner), [Opaque(name) for name in params], {})
        return list(result)

    def call(self, function, args, kwargs):
        node = function.node
        scope = Scope(self, function.module, {}, function.owner)
        params = node.args
        positional = params.posonlyargs + params.args
        if function.owner and positional and positional[0].arg == "self":
            positional = positional[1:]
        defaults = dict(zip([p.arg for p in positional][len(positional) - len(params.defaults):], params.defaults))
        for param, default in zip(params.kwonlyargs, params.kw_defaults):
            if default is not None:
                defaults[param.arg] = default
        values = list(args)
        for param in positional:
            if values:
                scope.local[param.arg] = values.pop(0)
            elif param.arg in kwargs:
                scope.local[param.arg] = kwargs.pop(param.arg)
            elif param.arg in defaults:
                scope.local[param.arg] = self.value(defaults[param.arg], scope)
            else:
                raise Unreadable(f"missing argument {param.arg}")
        if params.vararg:
            scope.local[params.vararg.arg] = tuple(values)
            values = []
        if values:
            raise Unreadable("too many arguments")
        for param in params.kwonlyargs:
            if param.arg in kwargs:
                scope.local[param.arg] = kwargs.pop(param.arg)
            elif param.arg in defaults:
                scope.local[param.arg] = self.value(defaults[param.arg], scope)
            else:
                raise Unreadable(f"missing keyword {param.arg}")
        if kwargs:
            raise Unreadable(f"unexpected keywords {sorted(kwargs)}")
        return Evaluator(self, scope).body(node.body)


class Scope:
    def __init__(self, upstream, module, local, owner):
        self.upstream, self.module, self.local, self.owner = upstream, module, local, owner

    def lookup(self, name):
        if name in self.local:
            return self.local[name]
        return self.upstream.resolve(self.module, name)


class Return(Exception):
    def __init__(self, value):
        self.value = value


class Evaluator:
    def __init__(self, upstream, scope):
        self.upstream, self.scope = upstream, scope

    def body(self, statements):
        try:
            for statement in statements:
                self.statement(statement)
        except Return as result:
            return result.value
        raise Unreadable("function without a return")

    def statement(self, node):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return  # docstring
        if isinstance(node, ast.Return):
            raise Return(self.expr(node.value))
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            self.scope.local[node.targets[0].id] = self.expr(node.value)
            return
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            self.scope.local[node.target.id] = self.expr(node.value)
            return
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if node.module not in self.upstream.modules and alias.name in BUILTINS:
                    value = BUILTINS[alias.name]
                else:
                    value = self.upstream.resolve(self.upstream.module(node.module), alias.name)
                self.scope.local[alias.asname or alias.name] = value
            return
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            self.expr(node.value)
            return
        if isinstance(node, ast.If):
            condition = ast.unparse(node.test)
            if condition not in ASSUMED or node.orelse:
                raise Unreadable(f"unknown condition {condition}")
            self.upstream.assumed.append(ASSUMED[condition])
            for statement in node.body:
                self.statement(statement)
            return
        raise Unreadable(f"statement {ast.unparse(node)[:80]}")

    def expr(self, node):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return self.scope.lookup(node.id)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            items = []
            for item in node.elts:
                if isinstance(item, ast.Starred):
                    items.extend(self.expr(item.value))
                else:
                    items.append(self.expr(item))
            return {ast.List: list, ast.Tuple: tuple, ast.Set: frozenset}[type(node)](items)
        if isinstance(node, ast.Dict):
            result = {}
            for key, value in zip(node.keys, node.values):
                if key is None:
                    result.update(self.expr(value))
                else:
                    result[self.expr(key)] = self.expr(value)
            return result
        if isinstance(node, ast.DictComp) and len(node.generators) == 1:
            generator = node.generators[0]
            if generator.ifs or not isinstance(generator.target, ast.Name):
                raise Unreadable("comprehension")
            result = {}
            for item in self.expr(generator.iter):
                self.scope.local[generator.target.id] = item
                result[self.expr(node.key)] = self.expr(node.value)
            return result
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.BitOr)):
            left, right = self.expr(node.left), self.expr(node.right)
            return left + right if isinstance(node.op, ast.Add) else left | right
        if isinstance(node, ast.IfExp):
            return self.expr(node.body) if self.expr(node.test) else self.expr(node.orelse)
        if isinstance(node, ast.BoolOp):
            value = None
            for item in node.values:
                value = self.expr(item)
                if isinstance(node.op, ast.Or) == bool(value):
                    return value
            return value
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id == "Literal" and isinstance(node.slice, ast.Tuple)
                and all(isinstance(v, ast.Constant) and isinstance(v.value, str) for v in node.slice.elts)):
            return tuple(v.value for v in node.slice.elts)
        if isinstance(node, ast.Subscript):
            return self.expr(node.value)[self.expr(node.slice)]
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "self" and self.scope.owner:
                return self.upstream.resolve(self.scope.module, self.scope.owner + "." + node.attr)
            raise Unreadable(f"attribute {ast.unparse(node)}")
        if isinstance(node, ast.Call):
            return self.call(node)
        raise Unreadable(f"expression {ast.unparse(node)[:80]}")

    def call(self, node):
        args = []
        for item in node.args:
            if isinstance(item, ast.Starred):
                args.extend(self.expr(item.value))
            else:
                args.append(self.expr(item))
        kwargs = {}
        for keyword in node.keywords:
            if keyword.arg is None:
                kwargs.update(self.expr(keyword.value))
            else:
                kwargs[keyword.arg] = self.expr(keyword.value)
        func = node.func
        if isinstance(func, ast.Attribute):
            if func.attr == "model_json_schema" and isinstance(func.value, ast.Name):
                kind, module, cls = self.scope.lookup(func.value.id)
                return pydantic_schema(self.upstream, module, cls)
            target = self.expr(func.value)
            if isinstance(target, dict) and func.attr in ("pop", "update", "get"):
                return getattr(target, func.attr)(*args, **kwargs)
            if isinstance(target, list) and func.attr in ("extend", "append"):
                return getattr(target, func.attr)(*args, **kwargs)
            raise Unreadable(f"method {ast.unparse(func)}")
        callee = self.expr(func)
        if isinstance(callee, Function):
            return self.upstream.call(callee, args, kwargs)
        if callable(callee):
            return callee(*args, **kwargs)
        raise Unreadable(f"call {ast.unparse(func)}")


def chat_tool(**fields):
    unknown = set(fields) - {"name", "description", "parameters", "namespace", "effect", "result_cacheable",
                             "schema_version"}
    if unknown:
        raise Unreadable(f"ChatTool fields {sorted(unknown)}")
    tool = dict(CHAT_TOOL_DEFAULTS, **fields)
    tool.pop("schema_version", None)  # Host bookkeeping the model never receives
    return tool


BUILTINS = {"get_args": lambda values: tuple(values), "ChatTool": chat_tool, "sorted": sorted, "list": list, "tuple": tuple, "dict": dict,
            "frozenset": frozenset, "Field": lambda **kw: ("Field", kw)}


def pydantic_schema(upstream, module, cls):
    """model_json_schema() of a BaseModel whose fields are str, int, list[...] or another such model,
    as pydantic 2.13.4 (the A1 lock) renders it: titled properties, required fields without a
    default, nested models in $defs."""
    definitions = {}

    def model(node):
        if not any(isinstance(b, ast.Name) and b.id == "BaseModel" for b in node.bases):
            raise Unreadable(f"{node.name} is not a plain BaseModel")
        properties, required = {}, []
        for item in node.body:
            if not isinstance(item, ast.AnnAssign) or not isinstance(item.target, ast.Name):
                raise Unreadable(f"{node.name}: unsupported member")
            name = item.target.id
            schema = annotation(item.annotation)
            default = None if item.value is None else Evaluator(upstream, Scope(upstream, module, {}, None)).expr(item.value)
            if isinstance(default, tuple) and default[0] == "Field":
                options = dict(default[1])
                if "min_length" in options:
                    schema["minItems" if schema.get("type") == "array" else "minLength"] = options.pop("min_length")
                if options.pop("default_factory", None) is None:
                    required.append(name)
                if options:
                    raise Unreadable(f"{node.name}.{name}: Field options {sorted(options)}")
            elif item.value is None:
                required.append(name)
            else:
                schema["default"] = default
            schema["title"] = name.replace("_", " ").title()
            properties[name] = schema
        result = {"properties": properties, "title": node.name, "type": "object"}
        if required:
            result["required"] = required
        return result

    def annotation(node):
        if isinstance(node, ast.Name) and node.id in ("str", "int"):
            return {"type": {"str": "string", "int": "integer"}[node.id]}
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "list":
            return {"type": "array", "items": annotation(node.slice)}
        if isinstance(node, ast.Name) and node.id in module.defs:
            if node.id not in definitions:
                definitions[node.id] = model(module.defs[node.id])
            return {"$ref": f"#/$defs/{node.id}"}
        raise Unreadable(f"annotation {ast.unparse(node)}")

    schema = model(cls)
    return {"$defs": definitions, **schema} if definitions else schema


def extract(sources=BASE / "sources"):
    if hashlib.sha256(LOCK.read_bytes()).hexdigest() != "1e768af37bfffcd19d55b00082538cc4c22af25caf8bd169e6d7441f01fe9fcc":
        raise Unreadable("source lock changed")
    upstream = Upstream(sources)
    tools = []
    for module, qualified in ENTRIES:
        tools.extend(upstream.entry(module, qualified))
    names = [tool["name"] for tool in tools]
    if len(names) != len(set(names)):
        raise Unreadable("duplicate Main Agent manifest tool")
    return {"version": 42, "source": "YuanYeYouTao/Yuki@704dd0bb48d25cd2997aa7cb1deb61aa456221d8",
            "assumed": sorted(set(upstream.assumed)),
            "tools": sorted(tools, key=lambda tool: tool["name"])}


def verify_sources(base=BASE):
    """Each snapshot file's git blob SHA as the lock pins it; problems as strings."""
    lock = json.loads((base / "sources.lock.json").read_text(encoding="utf-8"))
    problems = []
    for path, pinned in lock["files"].items():
        data = (base / "sources" / path).read_bytes()
        if git_blob(data) != pinned["blob_sha"]:
            problems.append(f"{path}: blob {git_blob(data)} is not the pinned {pinned['blob_sha']}")
    extra = sorted(p.relative_to(base / "sources").as_posix() for p in (base / "sources").rglob("*")
                   if p.is_file() and p.relative_to(base / "sources").as_posix() not in lock["files"])
    problems.extend(f"{path}: not pinned" for path in extra)
    return problems


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "extract":
        print(json.dumps(extract(), ensure_ascii=False, indent=1))
        return 0
    if command == "check":
        problems = verify_sources()
        if not problems and json.loads(GOLDEN.read_text(encoding="utf-8")) != extract():
            problems.append("src/tools/contract-42.json differs from the pinned upstream declarations")
        print("\n".join(problems) or "ok")
        return 1 if problems else 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
