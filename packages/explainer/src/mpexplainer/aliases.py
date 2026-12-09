"""One model alias table with explicit strict and tolerant lookup policies."""

from collections.abc import Mapping


def _normalize(alias: str) -> str:
    if not isinstance(alias, str) or not alias.strip():
        raise ValueError("Model alias must be nonempty text")
    return alias.strip().casefold()


class ModelAliasResolver:
    def __init__(self, aliases: Mapping[str, str]) -> None:
        self._aliases: dict[str, str] = {}
        for alias, model in aliases.items():
            key = _normalize(alias)
            if not isinstance(model, str) or not model.strip():
                raise ValueError("Model ID must be nonempty text")
            if self._aliases.setdefault(key, model) != model:
                raise ValueError("Conflicting normalized model aliases")

    def resolve(self, alias: str, *, strict: bool) -> str:
        if type(strict) is not bool:
            raise TypeError("Alias lookup policy must be boolean")
        key = _normalize(alias)
        return self._aliases[key] if strict else self._aliases.get(key, key)
