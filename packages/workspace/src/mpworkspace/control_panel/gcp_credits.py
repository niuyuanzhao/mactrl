"""Periodic GCP credit reconciliation through an external relay checkout loaded from an explicit path."""

from __future__ import annotations

from collections.abc import Callable
import concurrent.futures
import ctypes
import importlib
import importlib.util
from pathlib import Path
import sys
import threading
from types import ModuleType
from typing import Any

RELAY_PACKAGE = "ts_gcp_relay"
DEFAULT_RELAY_DIRNAME = "TailscaleGCPRelay"
LOG_PREFIX = "[workspace:gcp-reconcile]"
# macOS sys/resource.h: IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, IOPOL_SCOPE_THREAD, ..._ON.
_IOPOL_TYPE = 3
_IOPOL_THREAD = 1
_IOPOL_ON = 2


class RelayUnavailable(RuntimeError):
    """The relay checkout or its package cannot be used; the message names the cause."""


def _enable_thread_icloud_hydration() -> None:
    """Switch only the calling worker thread's macOS dataless-file materialization policy on."""
    if sys.platform != "darwin":
        return
    try:
        ctypes.CDLL(None, use_errno=True).setiopolicy_np(_IOPOL_TYPE, _IOPOL_THREAD, _IOPOL_ON)
    except (AttributeError, OSError, TypeError):
        return


def load_relay_ops(relay_root: Path, package: str = RELAY_PACKAGE) -> ModuleType:
    """Import `<relay_root>/<package>` and return its `ops` submodule without touching `sys.path`.

    The package is registered in `sys.modules` under its own name so its relative imports resolve;
    a previously loaded copy from another location is replaced, and a failed import leaves no entry.
    Call on a dedicated thread with iCloud materialization enabled so dataless checkouts hydrate.
    """
    pkg_dir = Path(relay_root) / package
    init = pkg_dir / "__init__.py"
    try:
        init.stat()
    except OSError as exc:
        raise RelayUnavailable(f"{init} is not readable ({type(exc).__name__})") from None
    current = sys.modules.get(package)
    if current is None or Path(getattr(current, "__file__", "") or "").resolve() != init.resolve():
        spec = importlib.util.spec_from_file_location(package, init, submodule_search_locations=[str(pkg_dir)])
        if spec is None or spec.loader is None:
            raise RelayUnavailable(f"{init} cannot be imported")
        module = importlib.util.module_from_spec(spec)
        for name in [name for name in sys.modules if name.startswith(package + ".")]:
            del sys.modules[name]
        sys.modules[package] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(package, None)
            raise
    return importlib.import_module(f"{package}.ops")


class GcpCreditReconciler:
    """Run `ops.op_reconcile(slot=..., headless=True, log=...)` once per call on a dedicated thread.

    A dedicated single-thread executor enables thread-local macOS iCloud materialization so a
    dataless relay checkout hydrates without changing the process policy or shared pool threads.
    """

    def __init__(
        self,
        relay_root: Path,
        *,
        slot: str = "all",
        loader: Callable[[Path], ModuleType] = load_relay_ops,
        log: Callable[[str], None] | None = None,
        thread_initializer: Callable[[], None] | None = _enable_thread_icloud_hydration,
    ) -> None:
        self._root = Path(relay_root)
        self._slot = slot
        self._loader = loader
        self._log = log or _stderr_log
        self._thread_initializer = thread_initializer
        self._running = threading.Lock()
        self._pool_lock = threading.Lock()
        self._pool: concurrent.futures.ThreadPoolExecutor | None = None

    @property
    def relay_root(self) -> Path:
        """Return the configured relay checkout directory."""
        return self._root

    def _executor(self) -> concurrent.futures.ThreadPoolExecutor:
        with self._pool_lock:
            if self._pool is None:
                self._pool = concurrent.futures.ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="gcp-reconcile",
                    initializer=self._thread_initializer,
                )
            return self._pool

    def _run_in_thread(self) -> Any:
        if not self._root.is_dir():
            raise RelayUnavailable(f"relay root {self._root} is not a directory")
        ops = self._loader(self._root)
        reconcile = getattr(ops, "op_reconcile", None)
        if not callable(reconcile):
            raise RelayUnavailable(f"{RELAY_PACKAGE}.ops has no op_reconcile")
        return reconcile(slot=self._slot, headless=True, log=self._log)

    def run_once(self) -> Any:
        """Reconcile every configured slot; raise when the relay is unusable or a previous run is still going."""
        if not self._running.acquire(blocking=False):
            raise RuntimeError("the previous GCP credit reconciliation is still running")
        try:
            return self._executor().submit(self._run_in_thread).result()
        finally:
            self._running.release()

    def close(self) -> None:
        """Shut down the dedicated reconciliation worker thread if it was started."""
        with self._pool_lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)


def _stderr_log(message: str) -> None:
    sys.stderr.write(f"{LOG_PREFIX} {message}\n")
    sys.stderr.flush()
