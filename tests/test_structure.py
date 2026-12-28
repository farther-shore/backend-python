"""Rules that keep the package's structure clean. Each has been seen to fail."""

from __future__ import annotations

import ast
import importlib
import importlib.metadata
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent / "src" / "farthershore_backend"
PACKAGE = "farthershore_backend"
MAX_LINES = 650

# What each module may import from this package. A module missing from this
# table fails the check, so a new module has to be placed deliberately.
CORE = {
    "_warnings": set(),
    "_version": set(),
    "_values": set(),
    "_vocabulary": {"_values"},
    "_names": set(),
    "_errors": {"_names", "_vocabulary"},
    "_wire": set(),
    "_fork": set(),
    "_flight": {"_fork"},
    "_http": {"_fork"},
    "_status": {"_vocabulary"},
    "_routes": set(),
    "_signing": {"_wire", "_vocabulary"},
    "_environments": {"_errors", "_vocabulary"},
    "_base_path": {"_errors"},
    "_options": {"_signing", "_wire", "_errors", "_vocabulary"},
    "_webhook_signing": {"_names", "_signing", "_wire", "_errors", "_vocabulary"},
    "_webhook_store": {"_vocabulary"},
    "_claims": {"_wire", "_vocabulary"},
    "_nonce": {"_wire"},
    "_product_analytics_id": {"_vocabulary"},
    "_product_costs": {"_errors", "_vocabulary", "_product_analytics_id"},
    "_product_events": {
        "_errors",
        "_vocabulary",
        "_http",
        "_wire",
        "_product_analytics_id",
        "_product_costs",
    },
    "_properties": set(),
    "_track": {"_errors", "_vocabulary", "_product_events", "_properties", "_warnings"},
    "_request_analytics": {
        "_product_events",
        "_product_costs",
        "_vocabulary",
        "_track",
        "_warnings",
    },
    "_stream_meter": {"_usage", "_errors", "_vocabulary", "_warnings"},
    "_usage": {
        "_names",
        "_wire",
        "_errors",
        "_vocabulary",
        "_product_events",
        "_properties",
        "_request_analytics",
        "_track",
    },
    "_platform": {
        "_names",
        "_wire",
        "_errors",
        "_flight",
        "_fork",
        "_http",
        "_environments",
        "_vocabulary",
    },
    "_webhook_events": {"_platform", "_vocabulary"},
    "_context": {"_claims", "_platform", "_usage", "_product_events", "_stream_meter"},
    "_permissions": {"_names", "_claims", "_errors", "_context", "_vocabulary"},
    "_verify": {
        "_names",
        "_wire",
        "_claims",
        "_errors",
        "_nonce",
        "_platform",
        "_signing",
        "_usage",
        "_vocabulary",
    },
    "_delivery": {"_names", "_wire", "_errors", "_http", "_platform", "_usage", "_context"},
    "_background_usage": {"_delivery", "_errors", "_http", "_usage", "_vocabulary"},
    "_events_report": {
        "_background_usage",
        "_context",
        "_product_events",
        "_track",
        "_vocabulary",
    },
    "_webhooks": {
        "_names",
        "_signing",
        "_errors",
        "_platform",
        "_vocabulary",
        "_webhook_events",
        "_webhook_signing",
        "_webhook_store",
    },
    "webhooks": {
        "_errors",
        "_vocabulary",
        "_webhook_events",
        "_webhook_signing",
        "_webhook_store",
    },
    "_handlers": {"_vocabulary", "_webhook_events", "_webhooks", "webhooks"},
    "_signature_checks": {"_base_path", "_errors", "_platform", "_signing", "_verify"},
    "_client": {
        "_signature_checks",
        "_events_report",
        "_base_path",
        "_stream_meter",
        "_names",
        "_verify",
        "_wire",
        "_claims",
        "_context",
        "_delivery",
        "_environments",
        "_errors",
        "_http",
        "_nonce",
        "_options",
        "_platform",
        "_routes",
        "_signing",
        "_status",
        "_usage",
        "_version",
        "_vocabulary",
        "_handlers",
        "_webhook_store",
        "_webhooks",
    },
    "adapter": {
        "_client",
        "_context",
        "_names",
        "_routes",
        "_wire",
        "_errors",
        "_vocabulary",
        "_warnings",
        "_webhooks",
    },
    "testing": {
        "_names",
        "_signing",
        "_wire",
        "_client",
        "_http",
        "_platform",
        "_testing_answers",
        "_testing_events",
        "_testing_keys",
        "_vocabulary",
    },
    "_testing_answers": {"_names", "_http"},
    "_testing_events": {"_product_events", "_vocabulary"},
    "_testing_keys": {"_names", "_signing", "_wire"},
}
CORE["__init__"] = set(CORE) - {
    "__init__",
    "_names",
    "_options",
    "_testing_answers",
    "_testing_events",
    "_testing_keys",
    "adapter",
    "testing",
    "webhooks",
}

# Framework adapters are built on the public API alone: the package's exported
# names, the adapter toolkit, and the two protocol-level middlewares.
for _module in ("_usage", "_product_events", "_context", "_client", "_verify", "_webhooks"):
    CORE[_module].add("_warnings")

ADAPTERS = {
    "asgi": ({"adapter"}, set()),
    "wsgi": ({"adapter"}, set()),
    "fastapi": ({"asgi"}, {"fastapi", "starlette"}),
    "flask": ({"adapter", "wsgi"}, {"flask"}),
    "django": ({"adapter", "wsgi"}, {"django", "asgiref"}),
    "drf": ({"django"}, {"rest_framework"}),
    "litestar": ({"adapter", "asgi"}, {"litestar"}),
    "quart": ({"adapter", "asgi"}, {"quart"}),
}
CORE_THIRD_PARTY = {"cryptography"}
FRAMEWORKS = {
    "fastapi",
    "starlette",
    "flask",
    "django",
    "werkzeug",
    "pydantic",
    "asgiref",
    "litestar",
    "quart",
    "rest_framework",
}


def modules() -> dict[str, ast.Module]:
    return {path.stem: ast.parse(path.read_text()) for path in sorted(SRC.glob("*.py"))}


def imports(tree: ast.Module) -> tuple[set[str], set[str], set[str]]:
    """Return the internal modules, root names and outside packages a module imports."""
    internal: set[str] = set()
    root_names: set[str] = set()
    outside: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            outside.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                outside.add((node.module or "").split(".")[0])
            elif node.module:
                internal.add(node.module.split(".")[0])
            else:
                for alias in node.names:
                    if (SRC / f"{alias.name}.py").exists():
                        internal.add(alias.name)
                    else:
                        root_names.add(alias.name)
    outside -= set(sys.stdlib_module_names) | {"__future__"}
    return internal, root_names, outside


def test_every_module_has_a_place() -> None:
    assert set(modules()) == set(CORE) | set(ADAPTERS)


@pytest.mark.parametrize("name", sorted(CORE))
def test_core_modules_import_only_what_the_table_allows(name: str) -> None:
    internal, root_names, outside = imports(modules()[name])
    assert internal <= CORE[name], f"{name} imports {sorted(internal - CORE[name])}"
    assert root_names == set(), f"{name} imports from the package root: {sorted(root_names)}"
    assert outside <= CORE_THIRD_PARTY, f"{name} depends on {sorted(outside - CORE_THIRD_PARTY)}"
    assert PACKAGE not in outside


@pytest.mark.parametrize("name", sorted(ADAPTERS))
def test_adapters_are_built_on_the_public_api(name: str) -> None:
    allowed_modules, allowed_outside = ADAPTERS[name]
    internal, root_names, outside = imports(modules()[name])
    assert internal <= allowed_modules, f"{name} imports {sorted(internal - allowed_modules)}"
    private = {module for module in internal if module.startswith("_")}
    assert private == set(), f"{name} imports private modules {sorted(private)}"
    public = set(importlib.import_module(PACKAGE).__all__)
    assert root_names <= public, f"{name} uses unexported names {sorted(root_names - public)}"
    assert outside <= allowed_outside, f"{name} depends on {sorted(outside - allowed_outside)}"


def test_the_core_dependency_table_has_no_cycles() -> None:
    graph = CORE
    done: set[str] = set()

    def visit(name: str, path: tuple[str, ...]) -> None:
        assert name not in path, f"cycle: {' -> '.join((*path, name))}"
        if name in done:
            return
        for dependency in graph[name]:
            visit(dependency, (*path, name))
        done.add(name)

    for name in graph:
        visit(name, ())


def test_importing_the_package_loads_no_framework() -> None:
    code = (
        f"import sys, {PACKAGE}, {PACKAGE}.testing, {PACKAGE}.asgi, {PACKAGE}.wsgi, "
        f"{PACKAGE}.webhooks, {PACKAGE}.adapter\n"
        f"print(sorted(set(m.split('.')[0] for m in sys.modules) & {FRAMEWORKS!r}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"


def test_installing_the_package_pulls_in_one_dependency() -> None:
    required = [
        requirement
        for requirement in importlib.metadata.requires("farthershore-backend") or []
        if "extra ==" not in requirement
    ]
    assert [requirement.split(">")[0].split("=")[0].strip() for requirement in required] == [
        "cryptography"
    ]


def calls(tree: ast.Module) -> list[str]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            found.append(ast.unparse(node.func))
    return found


@pytest.mark.parametrize("name", sorted(set(CORE) | set(ADAPTERS)))
def test_the_library_never_prints_exits_or_swallows(name: str) -> None:
    tree = modules()[name]
    banned = {
        "print",
        "exit",
        "quit",
        "sys.exit",
        "os._exit",
        "os.abort",
        "breakpoint",
        "logging.basicConfig",
        "warnings.simplefilter",
        "__import__",
        "importlib.import_module",
        "eval",
        "exec",
    }
    used = banned & set(calls(tree))
    assert used == set(), f"{name} calls {sorted(used)}"
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            assert node.type is not None, f"{name}:{node.lineno} catches everything"
            only_passes = all(isinstance(statement, ast.Pass) for statement in node.body)
            allowed = name == "_warnings" and any(
                isinstance(function, ast.FunctionDef)
                and function.name == "_safe_warn"
                and node in ast.walk(function)
                for function in tree.body
            )
            assert not only_passes or allowed, f"{name}:{node.lineno} swallows an error"
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("suppress"):
            broad = {ast.unparse(argument) for argument in node.args} & {
                "Exception",
                "BaseException",
            }
            assert broad == set(), f"{name}:{node.lineno} suppresses every error"
        if isinstance(node, ast.Call) and ast.unparse(node.func) in {
            "logging.debug",
            "logging.info",
            "logging.warning",
            "logging.error",
            "logging.exception",
        }:
            pytest.fail(f"{name}:{node.lineno} logs to the root logger")


@pytest.mark.parametrize("path", sorted(SRC.glob("*.py")), ids=lambda path: path.name)
def test_files_stay_readable_in_one_sitting(path: Path) -> None:
    assert len(path.read_text().splitlines()) <= MAX_LINES


@pytest.mark.parametrize(
    "module",
    [
        PACKAGE,
        *(f"{PACKAGE}.{name}" for name in ("adapter", "asgi", "wsgi", "webhooks", "testing")),
    ],
)
def test_every_public_name_exists_and_is_documented(module: str) -> None:
    loaded = importlib.import_module(module)
    assert loaded.__doc__
    for name in loaded.__all__:
        value = getattr(loaded, name)
        if (
            callable(value)
            and not name.isupper()
            and getattr(value, "__module__", "").startswith(PACKAGE)
        ):
            assert value.__doc__, f"{module}.{name} has no docstring"
            if not isinstance(value, type):
                continue
            for attribute, member in vars(value).items():
                documented = member
                if isinstance(member, property):
                    documented = member.fget
                if not attribute.startswith("_") and callable(documented):
                    assert documented.__doc__, f"{module}.{name}.{attribute} has no docstring"


@pytest.mark.parametrize("path", sorted(SRC.glob("*.py")), ids=lambda path: path.name)
def test_fixed_sets_of_values_are_typed_not_spelled(path: Path) -> None:
    """A fixed set of values is a ``Value`` enum, never a ``Literal`` of strings."""
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Subscript) and ast.unparse(node.value) in (
            "Literal",
            "typing.Literal",
        ):
            spelled = [
                element
                for element in ast.walk(node.slice)
                if isinstance(element, ast.Constant) and isinstance(element.value, str)
            ]
            assert spelled == [], f"{path.name}:{node.lineno} spells {ast.unparse(node)}"


def test_the_sdk_reads_only_the_secret_key_from_the_environment() -> None:
    read: set[str] = set()
    for path in SRC.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and ast.unparse(node) in ("os.environ", "os.getenv"):
                read.add(path.name)
    assert read == {"_client.py"}
    source = (SRC / "_client.py").read_text()
    assert source.count("os.environ") == 1
    assert "os.environ.get(SECRET_KEY_ENV" in source


PYTHON_FILES = sorted(
    path
    for root in (SRC, Path(__file__).parent)
    for path in root.rglob("*.py")
    if "__pycache__" not in path.parts
)


@pytest.mark.parametrize("path", PYTHON_FILES, ids=lambda path: f"{path.parent.name}/{path.name}")
def test_no_conditional_expressions(path: Path) -> None:
    """The SDK never uses ``a if c else b``: an if statement says it plainly."""
    found = [
        node.lineno for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.IfExp)
    ]
    assert found == [], f"{path.name} has a conditional expression on lines {found}"


def test_the_structure_check_sees_a_conditional_expression() -> None:
    tree = ast.parse("value = 1 if flag else 2")
    assert any(isinstance(node, ast.IfExp) for node in ast.walk(tree))


VOCABULARY_FILES = {"_vocabulary.py", "_names.py"}


def _wire_words() -> set[str]:
    vocabulary = json.loads((Path(__file__).parent / "data" / "vocabulary.json").read_text())
    words = {code for group in vocabulary["errorCodes"].values() for code in group["codes"]}
    for value_set in vocabulary["valueSets"].values():
        words.update(value_set["values"].values())
    words.add(vocabulary["environmentVariables"]["SECRET_KEY"])
    words.update(vocabulary["paths"].values())
    return words


def _docstrings(tree: ast.Module) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for statement in body:
            if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
                found.add(id(statement.value))
    return found


def _export_names(tree: ast.Module) -> set[int]:
    """Return the string constants that name exports in ``__all__``: they are names, not values."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets):
            found.update(
                id(item) for item in ast.walk(node.value) if isinstance(item, ast.Constant)
            )
    return found


@pytest.mark.parametrize("path", sorted(SRC.glob("*.py")), ids=lambda path: path.name)
def test_wire_words_are_spelled_only_in_the_constants_modules(path: Path) -> None:
    """Every shared value and header name is spelled once, in _vocabulary or _names."""
    if path.name in VOCABULARY_FILES:
        return
    words = _wire_words()
    header = re.compile(r"(x-fs-[a-z0-9-]+|x-fs-webhook-(id|timestamp|signature))", re.IGNORECASE)
    tree = ast.parse(path.read_text())
    skipped = _docstrings(tree) | _export_names(tree)
    spelled = [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in skipped
        and (node.value in words or header.fullmatch(node.value))
    ]
    assert spelled == [], f"{path.name} spells wire words inline: {spelled}"


def test_builder_warning_sinks_only_run_through_safe_warn() -> None:
    for name, tree in modules().items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = ast.unparse(node.func)
            direct = called.endswith((".warning", "._on_warn", "._on_stream_warning"))
            if name != "wsgi":
                direct = direct or called.endswith(
                    ("logger.error", "logger.exception", "logger.debug")
                )
            assert not direct, f"{name}:{node.lineno} invokes a warning sink directly"
    helper = modules()["_warnings"]
    boundaries = [
        node
        for node in ast.walk(helper)
        if isinstance(node, ast.FunctionDef) and node.name == "_safe_warn"
    ]
    assert len(boundaries) == 1
