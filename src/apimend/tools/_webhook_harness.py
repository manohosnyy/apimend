"""Webhook handler harness run by `apimend.tools.webhook_check` in the consumer's interpreter.

Usage: `python _webhook_harness.py <jobs.json> <results.json>`, with the repo as the
working directory and on `PYTHONPATH`. Each job names a module, a function and a fixture
payload. The harness imports the module, calls the function with the fixture wrapped in
a recording `dict` subclass, and runs a returned coroutine with `asyncio.run`.

Only *which* keys the handler read is recorded, as JSON pointers (`/data/object/source`),
never a value: a `.get()` of a missing key or a failed subscript is a read too.

Enumerating a dict (`iter`, `keys()`, `items()`, and through them `dict(x)`, `{**x}`,
`f(**x)`, `x | y`) is recorded as `<pointer>/~*`. The handler then holds the keys in a
plain dict the harness cannot watch, so a stale read on that copy would go unseen;
apimend treats an enumerated parent of the old field as a problem. `~*` can never be a
real key's pointer segment (a real `~` is always escaped as `~0`), so a key named `*`
reads as `/*` and cannot hide or fake the marker. `copy()`, `copy.copy` and
`copy.deepcopy` return watched copies instead, and are not enumerations; neither is
`items()` called by the JSON encoder (`json.dumps(event)` is common logging). Every
exception a job raises is caught and reported with its phase (`import` or `call`), so
one broken module never stops the other jobs. Results are always written, then the
process exits 0 at once, so threads a handler left behind cannot hold it open.

It runs inside the consumer's interpreter, so it uses only the standard library and
Python 3.9 syntax, and never imports apimend.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import inspect
import json
import os
import sys
from collections.abc import Iterator
from typing import Any, cast

MAX_READS = 10_000  # distinct pointers recorded per job
MAX_MESSAGE = 200
_MISSING = object()
ENUMERATED = "~*"  # pointer segment marking an enumeration; unreachable by a real key
_SERIALIZERS = frozenset({"json.encoder", "simplejson.encoder"})  # items() not marked


class _Reads:
    """The distinct pointers one job read, in first-read order."""

    def __init__(self) -> None:
        self.pointers: list[str] = []
        self._seen: set[str] = set()
        self.overflow = False

    def add(self, pointer: str) -> None:
        if pointer in self._seen:
            return
        if len(self.pointers) >= MAX_READS:
            self.overflow = True
            return
        self._seen.add(pointer)
        self.pointers.append(pointer)

    # Copies of a payload keep recording into the same job's reads.
    def __copy__(self) -> _Reads:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> _Reads:
        return self


def _child(pointer: str, key: object) -> str:
    return pointer + "/" + str(key).replace("~", "~0").replace("/", "~1")


def _wrap(value: Any, pointer: str, reads: _Reads) -> Any:
    if isinstance(value, (_Payload, _PayloadList)):
        return value
    if isinstance(value, dict):
        return _Payload(cast("dict[str, Any]", value), pointer, reads)
    if isinstance(value, list):
        return _PayloadList(cast("list[Any]", value), pointer, reads)
    return value


class _Payload(dict[str, Any]):
    """A real `dict` (json.dumps, iteration and len work) that records key reads.

    Nested dicts and lists are wrapped on first access and stored back, so the same
    object comes back on the next read."""

    def __init__(self, data: dict[str, Any], pointer: str, reads: _Reads) -> None:
        super().__init__(data)
        self._apimend_pointer = pointer
        self._apimend_reads = reads

    def _apimend_read(self, key: object) -> None:
        self._apimend_reads.add(_child(self._apimend_pointer, key))

    def _apimend_value(self, key: Any) -> Any:
        value = super().__getitem__(key)
        wrapped = _wrap(value, _child(self._apimend_pointer, key), self._apimend_reads)
        if wrapped is not value:
            super().__setitem__(key, wrapped)
        return wrapped

    def __getitem__(self, key: Any) -> Any:
        self._apimend_read(key)
        return self._apimend_value(key)

    def _apimend_enumerated(self) -> None:
        self._apimend_reads.add(self._apimend_pointer + "/" + ENUMERATED)

    def __iter__(self) -> Iterator[str]:
        # Overriding __iter__ also moves dict(x), {**x}, f(**x) and x | y off CPython's
        # fast path, onto keys() and __getitem__.
        self._apimend_enumerated()
        return super().__iter__()

    def keys(self) -> Any:
        self._apimend_enumerated()
        return super().keys()

    def _apimend_wrap_all(self) -> None:
        # Values handed out in bulk are watched too, so copies of this level stay watched.
        for key in list(super().__iter__()):
            self._apimend_value(key)

    def items(self) -> Any:
        frame = inspect.currentframe()
        caller = frame.f_back if frame is not None else None
        if caller is not None and caller.f_globals.get("__name__") in _SERIALIZERS:
            # json.dumps(event) for logging walks every level through items(); it
            # yields a string, not a dict a stale read could be made on.
            return super().items()
        self._apimend_enumerated()
        self._apimend_wrap_all()
        return super().items()

    def values(self) -> Any:
        self._apimend_wrap_all()
        return super().values()

    def copy(self) -> _Payload:
        return self.__copy__()

    def __copy__(self) -> _Payload:
        return _Payload(dict(super().items()), self._apimend_pointer, self._apimend_reads)

    def __deepcopy__(self, memo: dict[int, Any]) -> _Payload:
        data = {key: copy.deepcopy(value, memo) for key, value in super().items()}
        return _Payload(data, self._apimend_pointer, self._apimend_reads)

    def get(self, key: Any, default: Any = None) -> Any:
        self._apimend_read(key)
        if super().__contains__(key):
            return self._apimend_value(key)
        return default

    def __contains__(self, key: object) -> bool:
        self._apimend_read(key)
        return super().__contains__(key)

    def setdefault(self, key: Any, default: Any = None) -> Any:
        self._apimend_read(key)
        if super().__contains__(key):
            return self._apimend_value(key)
        super().__setitem__(key, default)
        return default

    def pop(self, key: Any, default: Any = _MISSING) -> Any:
        self._apimend_read(key)
        if default is not _MISSING and not super().__contains__(key):
            return default  # the handler's own object, not part of the payload
        return _wrap(super().pop(key), _child(self._apimend_pointer, key), self._apimend_reads)

    def __getattr__(self, name: str) -> Any:
        # Only reached when normal lookup fails: dict methods are never recorded. SDK
        # event objects (Stripe's) expose keys as attributes, so handlers use both.
        if name.startswith(("__", "_apimend")):  # protocol probes; our own state
            raise AttributeError(name)
        self._apimend_read(name)
        if super().__contains__(name):
            return self._apimend_value(name)
        raise AttributeError(name)


class _PayloadList(list[Any]):
    """A real `list` whose elements are wrapped on access, so reads inside them count."""

    def __init__(self, data: list[Any], pointer: str, reads: _Reads) -> None:
        super().__init__(data)
        self._apimend_pointer = pointer
        self._apimend_reads = reads

    def _apimend_value(self, index: int) -> Any:
        value = super().__getitem__(index)
        position = index if index >= 0 else len(self) + index
        wrapped = _wrap(value, _child(self._apimend_pointer, position), self._apimend_reads)
        if wrapped is not value:
            super().__setitem__(index, wrapped)
        return wrapped

    def __getitem__(self, index: Any) -> Any:
        if isinstance(index, slice):
            return [self._apimend_value(i) for i in range(len(self))[index]]
        if isinstance(index, int) and -len(self) <= index < len(self):
            self._apimend_reads.add(
                _child(self._apimend_pointer, index if index >= 0 else len(self) + index)
            )
            return self._apimend_value(index)
        self._apimend_reads.add(_child(self._apimend_pointer, index))
        return super().__getitem__(index)

    def __iter__(self) -> Iterator[Any]:
        for i in range(len(self)):
            yield self._apimend_value(i)

    def copy(self) -> _PayloadList:
        return self.__copy__()

    def __copy__(self) -> _PayloadList:
        return _PayloadList(list(super().__iter__()), self._apimend_pointer, self._apimend_reads)

    def __deepcopy__(self, memo: dict[int, Any]) -> _PayloadList:
        data = [copy.deepcopy(value, memo) for value in super().__iter__()]
        return _PayloadList(data, self._apimend_pointer, self._apimend_reads)


def _message(exc: BaseException) -> str:
    return type(exc).__name__ + ": " + str(exc)[:MAX_MESSAGE]


def _run_job(job: dict[str, Any]) -> dict[str, Any]:
    reads = _Reads()
    result: dict[str, Any] = {"id": job["id"], "reads": reads.pointers}
    try:
        module = importlib.import_module(job["module"])
        handler = getattr(module, job["function"])
        if not callable(handler):
            raise TypeError(job["function"] + " is not callable")
    except BaseException as exc:  # SystemExit too: one job must never stop the rest
        result.update(error=_message(exc), phase="import")
        return result
    try:
        outcome = handler(_wrap(job["fixture"], "", reads))
        if inspect.iscoroutine(outcome):
            asyncio.run(outcome)
    except BaseException as exc:
        result.update(error=_message(exc), phase="call")
        return result
    if reads.overflow:
        # fail closed: a read past the cap could be the stale one
        message = "ReadLimitExceeded: more than " + str(MAX_READS) + " distinct payload reads"
        result.update(error=message, phase="call")
    return result


def main(argv: list[str]) -> None:
    jobs_path, results_path = argv[1], argv[2]
    with open(jobs_path, encoding="utf-8") as handle:
        jobs = json.load(handle)
    runs = [_run_job(job) for job in jobs]
    with open(results_path, "w", encoding="utf-8") as handle:
        json.dump(runs, handle)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
    main(sys.argv)
