"""Rules that keep the package's structure clean. Each has been seen to fail."""

from __future__ import annotations

import ast
import importlib
import importlib.metadata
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
    "_version": set(),
    "_values": set(),
    "_errors": {"_values"},
    "_wire": set(),
    "_http": set(),
    "_status": {"_values"},
    "_routes": set(),
    "_webhook_signing": {"_values"},
    "_claims": {"_wire", "_values"},
    "_nonce": {"_wire"},
    "_usage": {"_wire", "_errors"},
    "_environments": set(),
    "_platform": {"_wire", "_errors", "_http", "_environments", "_values"},
    "_webhook_events": {"_platform", "_values"},
    "_permissions": {"_claims", "_errors", "_context", "_values"},
    "_context": {"_claims", "_platform", "_usage"},
    "_verify": {"_wire", "_claims", "_errors", "_nonce", "_platform", "_usage"},
    "_delivery": {"_wire", "_errors", "_http", "_platform", "_usage", "_context"},
    "_webhooks": {
        "_wire",
        "_errors",
        "_http",
        "_platform",
        "_webhook_events",
        "_webhook_signing",
        "_values",
    },
    "webhooks": {"_webhooks"},
    "_handlers": {"_webhook_events", "_webhooks", "webhooks"},
    "_client": {
        "_verify",
        "_wire",
        "_claims",
        "_context",
        "_delivery",
        "_environments",
        "_errors",
        "_http",
        "_nonce",
        "_platform",
        "_routes",
        "_status",
        "_usage",
        "_version",
        "_handlers",
        "_webhooks",
    },
    "adapter": {"_routes", "_wire", "_errors", "_webhooks"},
    "testing": {"_webhooks", "_wire", "_client", "_http", "_platform", "_webhook_events"},
}
CORE["__init__"] = set(CORE) - {"__init__", "adapter", "testing", "webhooks"}

# Framework adapters are built on the public API alone: the package's exported
# names, the adapter toolkit, and the two protocol-level middlewares.
ADAPTERS = {
    "asgi": ({"adapter"}, set()),
    "wsgi": ({"adapter"}, set()),
    "fastapi": ({"asgi"}, {"fastapi", "starlette"}),
    "flask": ({"adapter", "wsgi"}, {"flask"}),
    "django": ({"adapter", "wsgi"}, {"django", "asgiref"}),
}
CORE_THIRD_PARTY = {"cryptography"}
FRAMEWORKS = {"fastapi", "starlette", "flask", "django", "werkzeug", "pydantic", "asgiref"}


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
    graph = {
        name: deps - {"_context"} if name == "_permissions" else deps for name, deps in CORE.items()
    }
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
            assert not only_passes, f"{name}:{node.lineno} swallows an error"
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
            for attribute, member in vars(value).items() if isinstance(value, type) else ():
                documented = member.fget if isinstance(member, property) else member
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


def test_the_sdk_reads_only_its_two_environment_variables() -> None:
    read: set[str] = set()
    for path in SRC.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and ast.unparse(node) in ("os.environ", "os.getenv"):
                read.add(path.name)
    assert read == {"_client.py"}
    source = (SRC / "_client.py").read_text()
    assert source.count("os.environ") == 2
    assert "SECRET_KEY_ENV" in source and "API_URL_ENV" in source
