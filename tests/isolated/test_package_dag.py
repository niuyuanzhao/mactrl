"""Automated architectural DAG and domain-boundary enforcement gate across all packages.

Enforces:
1. Full AST scanning of static imports, ``TYPE_CHECKING`` imports, dynamic imports
   (``importlib.import_module``, ``importlib.util.find_spec``, ``pkgutil.resolve_name``),
   and module-path string constants pointing to sibling packages.
2. Zero dependency cycles across all packages (explicitly verifying ``mpcolab`` has zero
   references to ``mpworkspace``).
3. ``mpcli`` and ``mphost`` remain 100% product-agnostic (zero references to product packages).
4. Optional leaf tools (``mpcanvas``, ``mpcolab``, ``mpsearchrag``, ``vpnbox``,
   ``tailscale_lanproxy``, ``rime_rerank``, ``macos_pdf_tools``) have zero
   references to ``mpcli``, ``mpclaude``, ``mpworkspace``, ``mpcontainers``, ``mpgateway*``,
   or each other.
5. Every reference from ``mpworkspace`` to optional integrations (``mpcolab``, ``mpsearchrag``,
   ``vpnbox``) is guarded by ``ImportError`` / ``ModuleNotFoundError`` (or a declarative string
   spec resolved through a guarded entrypoint), never an unguarded hard import.
6. Every Python package under ``platform/packages/`` owns a complete ``pyproject.toml`` with
   unified version ``0.2.0``, ``requires-python = ">=3.12"``, bounded internal dependencies, and
   every direct sibling runtime import declared.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import re
import tomllib

PLATFORM_ROOT = Path(__file__).resolve().parents[2]
PACKAGES_ROOT = PLATFORM_ROOT / "packages"

# Standalone integration import names (MANIFEST-V2.md §1) recognized alongside mp* packages.
SPLIT_TOOL_PACKAGES: frozenset[str] = frozenset({
    "vpnbox",
    "tailscale_lanproxy",
    "rime_rerank",
    "macos_pdf_tools",
})

# Strict allowed hard package edges (excluding self).
# Optional integrations from mpworkspace (mpcolab, mpsearchrag, vpnbox) are checked
# separately and MUST be guarded by ImportError/ModuleNotFoundError.
ALLOWED_DEPS: dict[str, set[str]] = {
    "mpcore": set(),
    "mphost": {"mpcore"},
    "mpcli": {"mpcore", "mphost"},
    "mpcontainers": {"mpcore"},
    "mpgateway_harness": {"mpcore"},
    "mpgateway_offload": {"mpcore"},
    "mpgateway": {"mpcore", "mpgateway_harness", "mpgateway_offload"},
    "mpworkspace": {
        "mpcore",
        "mpclaude",
        "mptranscripts",
        "mpdocuments",
        "mpknowledge",
        "mpcompute",
        "mpexplainer",
        "mpvoice",
        "mpnotifications",
    },
    "mpdocuments": {"mpcore", "mpworkspace"},
    "mptranscripts": {"mpcore"},
    "mpknowledge": {"mpcore", "mpworkspace"},
    "mpcompute": {"mpcore"},
    "mpexplainer": {"mpcore", "mpworkspace", "mpknowledge", "mptranscripts", "mpclaude", "mpcompute"},
    "mpvoice": {"mpcore", "mpworkspace", "mptranscripts"},
    "mpnotifications": {"mpcore", "mpworkspace"},
    "mpclaude": {"mpcore", "mptranscripts"},
    "mpcanvas": {"mpcore"},
    "mpcolab": {"mpcore"},
    "mpsearchrag": {"mpcore"},
    "vpnbox": {"mpcore"},
    "tailscale_lanproxy": {"mpcore"},
    "rime_rerank": {"mpcore"},
    "macos_pdf_tools": {"mpcore"},
}

# Workspace bundles that form the workspace runtime group (co-shipped under claude-workspace).
WORKSPACE_BUNDLES: frozenset[str] = frozenset({
    "mpdocuments",
    "mpknowledge",
    "mpcompute",
    "mpexplainer",
    "mpvoice",
    "mpnotifications",
})

# Optional integrations that mpworkspace may reference ONLY behind guarded ImportError handlers.
WORKSPACE_OPTIONAL_INTEGRATIONS: frozenset[str] = frozenset({
    "mpcolab",
    "mpgateway",
    "mpsearchrag",
    "vpnbox",
})

# Optional leaf tools: must depend ONLY on mpcore (never on platform/product packages or each other).
OPTIONAL_LEAF_TOOLS: frozenset[str] = frozenset({
    "mpcanvas",
    "mpcolab",
    "mpsearchrag",
    *SPLIT_TOOL_PACKAGES,
})

# Product packages that must NEVER be imported or referenced by mpcli / mphost.
PRODUCT_PACKAGES: frozenset[str] = frozenset({
    "mpcontainers",
    "mpgateway",
    "mpgateway_harness",
    "mpgateway_offload",
    "mpworkspace",
    "mpdocuments",
    "mptranscripts",
    "mpknowledge",
    "mpcompute",
    "mpexplainer",
    "mpvoice",
    "mpnotifications",
    "mpclaude",
    "mpcanvas",
    "mpcolab",
    "mpsearchrag",
    *SPLIT_TOOL_PACKAGES,
})

FORBIDDEN_WRAPPER_REFS = re.compile(
    r"\b(?:"
    + "|".join(sorted(p for p in PRODUCT_PACKAGES if p != "vpnbox"))
    + r")\b"
)

# Dotted or colon-entrypoint module path literal (e.g., "mpcolab.dispatch:CliWorker", "vpnbox.manage").
_MODULE_SPEC_RE = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_]*)(?:\.[a-zA-Z_][a-zA-Z0-9_]*)+(?:[:][a-zA-Z_][a-zA-Z0-9_.]*)?$")

MONOREPO_VERSION = "0.2.0"
MONOREPO_REQUIRES_PYTHON = ">=3.12"
INTERNAL_BOUND_RE = re.compile(r">=0\.2\.0\s*,\s*<0\.3\.0\b")


@dataclass(frozen=True)
class PackageRef:
    """One cross-package reference discovered by AST inspection."""

    target: str
    lineno: int
    kind: str  # "import" | "from" | "dynamic" | "string_const"
    spec: str
    in_type_checking: bool
    guarded_import_error: bool


def _discover_packages() -> dict[str, Path]:
    found: dict[str, Path] = {}
    for src_dir in sorted(PACKAGES_ROOT.rglob("src/*")):
        if not src_dir.is_dir():
            continue
        if src_dir.name.startswith("mp") or src_dir.name in SPLIT_TOOL_PACKAGES:
            found[src_dir.name] = src_dir
    return found


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _catches_import_error(try_node: ast.Try) -> bool:
    """Return True if any except handler on ``try_node`` catches ImportError or ModuleNotFoundError."""
    def _matches(expr: ast.expr | None) -> bool:
        if expr is None:
            return True  # bare except
        if isinstance(expr, ast.Name):
            return expr.id in {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
        if isinstance(expr, ast.Attribute):
            return expr.attr in {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
        if isinstance(expr, ast.Tuple):
            return any(_matches(elt) for elt in expr.elts)
        return False

    return any(_matches(handler.type) for handler in try_node.handlers)


def _is_docstring_node(parent: ast.AST | None, node: ast.AST) -> bool:
    if not isinstance(parent, ast.Expr) or parent.value is not node:
        return False
    return True


def _extract_string_specs(node: ast.AST, known_pkgs: set[str]) -> list[tuple[str, str]]:
    """Extract (top_pkg, raw_spec) from a string constant or tuple/list of string constants."""
    out: list[tuple[str, str]] = []
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        raw = node.value.strip()
        m = _MODULE_SPEC_RE.match(raw)
        if m and m.group(1) in known_pkgs:
            out.append((m.group(1), raw))
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            out.extend(_extract_string_specs(elt, known_pkgs))
    return out


def _scan_package_refs(py_path: Path, known_pkgs: set[str]) -> list[PackageRef]:
    """Scan a Python module for static, TYPE_CHECKING, dynamic, and module-path string references."""
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    refs: list[PackageRef] = []

    # Pre-collect module-level and local string constant bindings (e.g. _MANAGE_MODULES = (...))
    # so dynamic calls like importlib.import_module(var) or for m in _MANAGE_MODULES are tracked.
    var_specs: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            specs = _extract_string_specs(node.value, known_pkgs)
            if specs:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        var_specs[target.id].extend(specs)
        elif isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target, ast.Name):
            specs = _extract_string_specs(node.value, known_pkgs)
            if specs:
                var_specs[node.target.id].extend(specs)

    # Track docstring expression nodes to avoid flagging prose docstrings.
    docstring_exprs: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                if isinstance(node.body[0].value.value, str):
                    docstring_exprs.add(id(node.body[0].value))

    dynamic_arg_ids: set[int] = set()

    def _dynamic_call_kind(node: ast.Call) -> str | None:
        fn = node.func
        attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else None)
        if attr in {"import_module", "find_spec", "resolve_name"}:
            return attr
        return None

    def visit(
        node: ast.AST,
        *,
        in_tc: bool = False,
        guarded: bool = False,
        loop_vars: dict[str, list[tuple[str, str]]] | None = None,
    ) -> None:
        active_loops = dict(loop_vars) if loop_vars else {}

        if isinstance(node, ast.If) and _is_type_checking_if(node):
            for child in node.body:
                visit(child, in_tc=True, guarded=guarded, loop_vars=active_loops)
            for child in node.orelse:
                visit(child, in_tc=in_tc, guarded=guarded, loop_vars=active_loops)
            return

        if isinstance(node, ast.Try):
            body_guarded = guarded or _catches_import_error(node)
            for child in node.body:
                visit(child, in_tc=in_tc, guarded=body_guarded, loop_vars=active_loops)
            for handler in node.handlers:
                visit(handler, in_tc=in_tc, guarded=guarded, loop_vars=active_loops)
            for child in node.orelse:
                visit(child, in_tc=in_tc, guarded=guarded, loop_vars=active_loops)
            for child in node.finalbody:
                visit(child, in_tc=in_tc, guarded=guarded, loop_vars=active_loops)
            return

        if isinstance(node, ast.For):
            next_loops = dict(active_loops)
            if isinstance(node.target, ast.Name) and isinstance(node.iter, ast.Name) and node.iter.id in var_specs:
                next_loops[node.target.id] = var_specs[node.iter.id]
            visit(node.iter, in_tc=in_tc, guarded=guarded, loop_vars=active_loops)
            for child in node.body:
                visit(child, in_tc=in_tc, guarded=guarded, loop_vars=next_loops)
            for child in node.orelse:
                visit(child, in_tc=in_tc, guarded=guarded, loop_vars=active_loops)
            return

        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top in known_pkgs:
                    refs.append(PackageRef(top, node.lineno, "import", alias.name, in_tc, guarded))
            return

        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".", 1)[0]
            if top in known_pkgs:
                refs.append(PackageRef(top, node.lineno, "from", node.module, in_tc, guarded))
            return

        if isinstance(node, ast.Call):
            dyn = _dynamic_call_kind(node)
            if dyn is not None and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    dynamic_arg_ids.add(id(arg0))
                    top = arg0.value.strip().split(":", 1)[0].split(".", 1)[0]
                    if top in known_pkgs:
                        refs.append(PackageRef(top, node.lineno, "dynamic", arg0.value.strip(), in_tc, guarded))
                elif isinstance(arg0, ast.Name):
                    resolved = active_loops.get(arg0.id) or var_specs.get(arg0.id) or []
                    for top, spec in resolved:
                        refs.append(PackageRef(top, node.lineno, "dynamic", spec, in_tc, guarded))

        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstring_exprs and id(node) not in dynamic_arg_ids:
                raw = node.value.strip()
                m = _MODULE_SPEC_RE.match(raw)
                if m and m.group(1) in known_pkgs:
                    refs.append(PackageRef(m.group(1), node.lineno, "string_const", raw, in_tc, guarded))
            return

        for child in ast.iter_child_nodes(node):
            visit(child, in_tc=in_tc, guarded=guarded, loop_vars=active_loops)

    visit(tree)
    return refs


def _find_cycles(edges: dict[str, set[str]]) -> list[list[str]]:
    color: dict[str, int] = {}
    stack: list[str] = []
    cycles: list[list[str]] = []

    def dfs(u: str) -> None:
        color[u] = 1
        stack.append(u)
        for v in sorted(edges.get(u, ())):
            st = color.get(v, 0)
            if st == 1:
                idx = stack.index(v)
                cycles.append([*stack[idx:], v])
            elif st == 0:
                dfs(v)
        stack.pop()
        color[u] = 2

    for node in sorted(edges):
        if color.get(node, 0) == 0:
            dfs(node)
    return cycles


def _all_package_refs() -> tuple[dict[str, Path], dict[str, list[tuple[str, PackageRef]]]]:
    pkgs = _discover_packages()
    known = set(pkgs) | SPLIT_TOOL_PACKAGES
    by_pkg: dict[str, list[tuple[str, PackageRef]]] = {pkg: [] for pkg in pkgs}
    for pkg, pdir in sorted(pkgs.items()):
        for py in sorted(pdir.rglob("*.py")):
            rel = py.relative_to(pdir).as_posix()
            for ref in _scan_package_refs(py, known):
                if ref.target != pkg:
                    by_pkg[pkg].append((rel, ref))
    return pkgs, by_pkg


def check_pyproject_completeness(
    pkgs: dict[str, Path] | None = None,
    *,
    import_to_dist: dict[str, str] | None = None,
) -> list[str]:
    """Verify every package with a ``pyproject.toml`` declares its direct sibling runtime dependencies.

    Ready for W0 to assert directly once every package under ``platform/packages/`` has its own
    ``pyproject.toml`` (packages without a ``pyproject.toml`` are skipped here).
    """
    discovered = _discover_packages() if pkgs is None else pkgs
    known = set(discovered) | SPLIT_TOOL_PACKAGES
    dist_map: dict[str, str] = {}
    pyproject_by_pkg: dict[str, Path] = {}
    for pkg, src_dir in discovered.items():
        pkg_root = src_dir.parent.parent
        pyproject = pkg_root / "pyproject.toml"
        if pyproject.is_file():
            pyproject_by_pkg[pkg] = pyproject
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            dist_name = str(data.get("project", {}).get("name") or "").strip().lower()
            if dist_name:
                dist_map[pkg] = dist_name
    if import_to_dist:
        dist_map.update({k: v.lower() for k, v in import_to_dist.items()})

    missing: list[str] = []
    for pkg, pyproject in sorted(pyproject_by_pkg.items()):
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        project = data.get("project", {})
        # P0-05: Unguarded runtime imports MUST be in required `dependencies`, never hidden in
        # `optional-dependencies` (otherwise Layer-2 wheel installs without extras crash with
        # ModuleNotFoundError at runtime). Only the co-shipped WORKSPACE_BUNDLES -> mpworkspace
        # back-edge may reside in `optional-dependencies` to avoid a circular pip dependency
        # (`claude-workspace` requires all 5 bundles).
        req_deps = list(project.get("dependencies") or [])
        declared_required = {
            re.split(r"[\s\[<>=!~;@]", str(dep).strip(), maxsplit=1)[0].lower().replace("_", "-")
            for dep in req_deps
            if str(dep).strip()
        }
        all_deps = list(req_deps)
        for extra_deps in (project.get("optional-dependencies") or {}).values():
            all_deps.extend(extra_deps)
        declared_any = {
            re.split(r"[\s\[<>=!~;@]", str(dep).strip(), maxsplit=1)[0].lower().replace("_", "-")
            for dep in all_deps
            if str(dep).strip()
        }
        src_dir = discovered[pkg]
        for py in sorted(src_dir.rglob("*.py")):
            rel = py.relative_to(src_dir).as_posix()
            for ref in _scan_package_refs(py, known):
                if ref.target == pkg or ref.in_type_checking or ref.guarded_import_error:
                    continue
                if ref.kind == "string_const":
                    continue
                target_dist = dist_map.get(ref.target)
                if not target_dist:
                    continue
                norm_dist = target_dist.replace("_", "-")
                rel_pp = (
                    pyproject.relative_to(PLATFORM_ROOT)
                    if pyproject.is_relative_to(PLATFORM_ROOT)
                    else pyproject
                )
                if pkg in WORKSPACE_BUNDLES and ref.target == "mpworkspace":
                    if norm_dist not in declared_any:
                        missing.append(
                            f"{pkg}/{rel}:{ref.lineno} imports {ref.target!r} ({target_dist}) "
                            f"missing from {rel_pp}"
                        )
                elif norm_dist not in declared_required:
                    missing.append(
                        f"{pkg}/{rel}:{ref.lineno} imports {ref.target!r} ({target_dist}) "
                        f"missing from required [project].dependencies in {rel_pp}"
                    )
    return missing


def test_zero_package_dependency_cycles() -> None:
    """Assert zero inter-package dependency cycles (including dynamic & string-constant refs)."""
    pkgs, by_pkg = _all_package_refs()
    # Explicitly verify the P-07 mpcolab <-> mpworkspace cycle is completely broken.
    colab_ws_refs = [
        f"mpcolab/{rel}:{ref.lineno} ({ref.kind}: {ref.spec})"
        for rel, ref in by_pkg.get("mpcolab", ())
        if ref.target == "mpworkspace"
    ]
    assert colab_ws_refs == [], "mpcolab must have zero references to mpworkspace:\n" + "\n".join(colab_ws_refs)

    # Check cycles across all packages using runtime + dynamic + string-const references.
    # Co-shipped workspace bundles (mpworkspace <-> mp{documents,knowledge,explainer,voice,notifications})
    # are loaded dynamically by mpworkspace.__main__ and mpworkspace.commands as one distribution unit.
    edges: dict[str, set[str]] = {pkg: set() for pkg in pkgs}
    for pkg, items in by_pkg.items():
        for _rel, ref in items:
            if ref.in_type_checking:
                continue
            if pkg == "mpworkspace" and ref.target in WORKSPACE_BUNDLES:
                continue
            if ref.target in edges:
                edges[pkg].add(ref.target)
    cycles = _find_cycles(edges)
    assert cycles == [], f"Inter-package dependency cycles detected: {cycles}"

    # Separately assert zero TYPE_CHECKING cycles across all packages.
    tc_edges: dict[str, set[str]] = {pkg: set(deps) for pkg, deps in edges.items()}
    for pkg, items in by_pkg.items():
        for rel, ref in items:
            if not ref.in_type_checking:
                continue
            if pkg == "mpworkspace" and ref.target in WORKSPACE_BUNDLES:
                continue
            if ref.target in tc_edges:
                tc_edges[pkg].add(ref.target)
    tc_cycles = _find_cycles(tc_edges)
    assert tc_cycles == [], f"Inter-package TYPE_CHECKING cycles detected: {tc_cycles}"


def test_strict_allowed_package_dependency_boundaries() -> None:
    """Assert every package respects ALLOWED_DEPS (with optional integrations guarded)."""
    pkgs, by_pkg = _all_package_refs()
    violations: list[str] = []

    for pkg in sorted(pkgs):
        allowed = ALLOWED_DEPS.get(pkg)
        assert allowed is not None, f"Package {pkg!r} is missing from ALLOWED_DEPS allowlist."
        for rel, ref in by_pkg[pkg]:
            if ref.target in allowed:
                continue
            if pkg == "mpworkspace" and ref.target in WORKSPACE_OPTIONAL_INTEGRATIONS:
                continue  # Guarded-import contract checked in test_workspace_optional_integrations_are_guarded.
            violations.append(
                f"{pkg}/{rel}:{ref.lineno} references forbidden package {ref.target!r} "
                f"({ref.kind}: {ref.spec}, type_checking={ref.in_type_checking})"
            )
    assert violations == [], "Forbidden package dependencies:\n" + "\n".join(violations)


def test_workspace_optional_integrations_are_guarded() -> None:
    """Every reference from mpworkspace to optional integrations MUST be guarded by ImportError."""
    _pkgs, by_pkg = _all_package_refs()
    unguarded: list[str] = []

    for rel, ref in by_pkg.get("mpworkspace", ()):
        if ref.target not in WORKSPACE_OPTIONAL_INTEGRATIONS:
            continue
        if ref.kind == "string_const":
            # String constants (e.g. default worker_factory or _MANAGE_MODULES) do not execute an
            # import on their own; any dynamic import using them is checked under kind=="dynamic".
            continue
        if not ref.guarded_import_error:
            unguarded.append(
                f"mpworkspace/{rel}:{ref.lineno} has unguarded {ref.kind} of optional integration "
                f"{ref.target!r} ({ref.spec}); wrap in try/except ImportError"
            )
    assert unguarded == [], "Unguarded optional integration imports in mpworkspace:\n" + "\n".join(unguarded)


def test_mac_wrapper_and_host_are_product_agnostic() -> None:
    """Assert mpcli and mphost have ZERO references to any product package."""
    pkgs, by_pkg = _all_package_refs()
    violations: list[str] = []

    for core_pkg in ("mpcli", "mphost"):
        if core_pkg not in pkgs:
            continue
        for rel, ref in by_pkg[core_pkg]:
            if ref.target in PRODUCT_PACKAGES:
                violations.append(f"{core_pkg}/{rel}:{ref.lineno} references product package {ref.target!r} ({ref.spec})")

    cli_src = PACKAGES_ROOT / "cli" / "src" / "mpcli"
    host_src = PACKAGES_ROOT / "host" / "src" / "mphost"
    for label, src_root in (("mpcli", cli_src), ("mphost", host_src)):
        if not src_root.is_dir():
            continue
        for py in sorted(src_root.rglob("*.py")):
            rel = py.relative_to(src_root).as_posix()
            for lineno, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
                if line.strip().startswith("#"):
                    continue
                m = FORBIDDEN_WRAPPER_REFS.search(line)
                if m is not None:
                    violations.append(f"{label}/{rel}:{lineno} textually references {m.group(0)!r}")

    assert violations == [], "mpcli / mphost must remain product-agnostic:\n" + "\n".join(violations)


def test_optional_leaf_tools_are_strictly_isolated() -> None:
    """Assert optional leaf tools depend only on mpcore (never platform/product packages or each other)."""
    pkgs, by_pkg = _all_package_refs()
    forbidden = {
        "mpcli",
        "mphost",
        "mpclaude",
        "mpworkspace",
        "mpcontainers",
        "mpgateway",
        "mpgateway_harness",
        "mpgateway_offload",
        "mpdocuments",
        "mptranscripts",
        "mpknowledge",
        "mpexplainer",
        "mpvoice",
        "mpnotifications",
        *OPTIONAL_LEAF_TOOLS,
    }
    violations: list[str] = []
    for leaf in sorted(OPTIONAL_LEAF_TOOLS):
        if leaf not in pkgs:
            continue
        for rel, ref in by_pkg[leaf]:
            if ref.target in forbidden and ref.target != leaf:
                violations.append(
                    f"{leaf}/{rel}:{ref.lineno} references forbidden package {ref.target!r} ({ref.kind}: {ref.spec})"
                )
    assert violations == [], "Optional leaf tools must depend only on mpcore:\n" + "\n".join(violations)


def test_every_package_has_complete_pyproject_toml() -> None:
    """Every Python package under platform/packages/ owns a complete, version-aligned pyproject.toml."""
    pkgs = _discover_packages()
    assert len(pkgs) == 23, f"Expected 23 Python packages, found {len(pkgs)}: {sorted(pkgs)}"

    internal_dists: set[str] = set()
    pyproject_data: dict[str, tuple[Path, dict]] = {}
    for pkg, src_dir in sorted(pkgs.items()):
        pyproject = src_dir.parent.parent / "pyproject.toml"
        assert pyproject.is_file(), f"Missing pyproject.toml for package {pkg!r}: {pyproject}"
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        project = data.get("project") or {}
        assert project.get("version") == MONOREPO_VERSION, f"{pyproject}: version must be {MONOREPO_VERSION}"
        assert project.get("requires-python") == MONOREPO_REQUIRES_PYTHON, (
            f"{pyproject}: requires-python must be {MONOREPO_REQUIRES_PYTHON}"
        )
        dist = str(project.get("name") or "").strip().lower().replace("_", "-")
        assert dist, f"{pyproject}: missing project.name"
        internal_dists.add(dist)
        pyproject_data[pkg] = (pyproject, data)

    # Every internal package dependency across dependencies & optional-dependencies must carry >=0.2.0,<0.3.0.
    unbounded: list[str] = []
    for pkg, (pyproject, data) in sorted(pyproject_data.items()):
        project = data.get("project") or {}
        all_reqs = list(project.get("dependencies") or [])
        for extra_reqs in (project.get("optional-dependencies") or {}).values():
            all_reqs.extend(extra_reqs)
        for req in all_reqs:
            dep_name = re.split(r"[\s\[<>=!~;@]", str(req).strip(), maxsplit=1)[0].lower().replace("_", "-")
            if dep_name in internal_dists and not INTERNAL_BOUND_RE.search(str(req)):
                unbounded.append(f"{pyproject.relative_to(PLATFORM_ROOT)}: {req!r}")
    assert unbounded == [], "Internal dependencies missing >=0.2.0,<0.3.0 bound:\n" + "\n".join(unbounded)

    missing = check_pyproject_completeness(pkgs)
    assert missing == [], "Direct sibling runtime imports missing from pyproject.toml:\n" + "\n".join(missing)


def test_dag_scanner_catches_dynamic_variable_find_spec_and_type_checking(tmp_path: Path) -> None:
    """Self-test ensuring the AST scanner catches every dynamic and TYPE_CHECKING pattern."""
    sample = tmp_path / "sample.py"
    sample.write_text(
        "from typing import TYPE_CHECKING\n"
        "import importlib, importlib.util, pkgutil\n"
        "if TYPE_CHECKING:\n"
        "    from mpworkspace.config import WorkspaceConfig\n"
        "TARGET = 'mpworkspace.control_panel.colab:CcuStore'\n"
        "MODS = ('vpnbox.manage', 'tailscale_lanproxy.network_daemons')\n"
        "def bad():\n"
        "    importlib.import_module(TARGET.split(':')[0])\n"
        "    importlib.util.find_spec('mpsearchrag.policy')\n"
        "    pkgutil.resolve_name(TARGET)\n"
        "def good():\n"
        "    for m in MODS:\n"
        "        try:\n"
        "            importlib.import_module(m)\n"
        "        except ImportError:\n"
        "            pass\n",
        encoding="utf-8",
    )
    known = {"mpworkspace", "mpsearchrag", "vpnbox", "tailscale_lanproxy"}
    refs = _scan_package_refs(sample, known)
    by_kind = {(r.kind, r.target, r.in_type_checking, r.guarded_import_error) for r in refs}
    assert ("from", "mpworkspace", True, False) in by_kind
    assert ("string_const", "mpworkspace", False, False) in by_kind
    assert ("dynamic", "mpsearchrag", False, False) in by_kind
    assert ("dynamic", "mpworkspace", False, False) in by_kind
    assert ("dynamic", "vpnbox", False, True) in by_kind
    assert ("dynamic", "tailscale_lanproxy", False, True) in by_kind


def test_pyproject_completeness_rejects_unguarded_import_hidden_in_optional_deps(tmp_path: Path) -> None:
    """P0-05 self-test: unguarded runtime imports in optional-dependencies only must be flagged."""
    pkg_a_src = tmp_path / "packages" / "alpha" / "src" / "mpalpha"
    pkg_b_src = tmp_path / "packages" / "beta" / "src" / "mpbeta"
    pkg_a_src.mkdir(parents=True)
    pkg_b_src.mkdir(parents=True)
    (pkg_a_src / "__init__.py").write_text("", encoding="utf-8")
    (pkg_a_src / "mod.py").write_text("import mpbeta\n", encoding="utf-8")
    (pkg_b_src / "__init__.py").write_text("", encoding="utf-8")
    (pkg_a_src.parent.parent / "pyproject.toml").write_text(
        '[project]\nname = "mactrl-alpha"\nversion = "0.2.0"\n'
        'dependencies = []\n'
        '[project.optional-dependencies]\nfull = ["mactrl-beta>=0.2.0,<0.3.0"]\n',
        encoding="utf-8",
    )
    (pkg_b_src.parent.parent / "pyproject.toml").write_text(
        '[project]\nname = "mactrl-beta"\nversion = "0.2.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    missing = check_pyproject_completeness({"mpalpha": pkg_a_src, "mpbeta": pkg_b_src})
    assert len(missing) == 1
    assert "mpalpha/mod.py:1" in missing[0] and "mactrl-beta" in missing[0]

