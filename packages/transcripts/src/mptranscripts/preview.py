"""Reverse index of preview file identities supplied as session metadata."""

from collections.abc import Iterable
from pathlib import Path
from threading import Lock


_PathKey = tuple[int, int] | Path


def _path_key(path: Path | str) -> _PathKey:
    name = Path(path)
    try:
        info = name.stat()
    except FileNotFoundError:
        return name.resolve()
    return info.st_dev, info.st_ino


class PreviewMatcher:
    def __init__(self) -> None:
        self._paths_by_session: dict[str, set[_PathKey]] = {}
        self._sessions_by_path: dict[_PathKey, set[str]] = {}
        self._lock = Lock()

    def update_session(self, session_id: str, paths: Iterable[Path | str]) -> None:
        canonical = {_path_key(path) for path in paths}
        with self._lock:
            prior = self._paths_by_session.pop(session_id, set())
            for path in prior - canonical:
                sessions = self._sessions_by_path[path]
                sessions.remove(session_id)
                if not sessions:
                    del self._sessions_by_path[path]
            for path in canonical - prior:
                self._sessions_by_path.setdefault(path, set()).add(session_id)
            if canonical:
                self._paths_by_session[session_id] = canonical

    def match(self, path: Path | str) -> tuple[str, ...]:
        canonical = _path_key(path)
        with self._lock:
            return tuple(sorted(self._sessions_by_path.get(canonical, ())))
