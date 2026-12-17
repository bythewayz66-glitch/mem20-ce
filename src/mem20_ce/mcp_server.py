"""MCP server for mem20-ce 6.0 (stdio + authenticated HTTP, stdlib only).

In the wheel (#458/#547 ce scope).

Protocol surface
----------------
* stdio: newline-delimited JSON-RPC 2.0 (``initialize``, ``ping``,
  ``tools/list``, ``tools/call``; notifications get no reply).
* HTTP: ``POST /mcp`` with the same JSON-RPC payloads, served by
  :mod:`http.server`.  Binds ``127.0.0.1`` by default and requires a bearer
  token (``--token`` / ``MEM20_CE_TOKEN``); a non-loopback bind without a
  token is refused outright (#457, unauthenticated HTTP), and requests
  without valid auth get ``401``.

Honest errors (#599)
--------------------
A failing tool call is never masked as success: it returns a tool result
with ``isError: true`` whose payload carries the engine's error ``code``
(from ``Mem20Error.code`` / ``Mem20Error.to_dict()``) plus the message.
JSON-RPC protocol errors (parse error, unknown method, malformed request)
use the standard JSON-RPC ``error`` object instead.

Engine interface (6.0 slice): ``MemoryEngine`` with ``remember`` /
``recall(query, k, namespace, as_of, recorded_as_of, filter_expr)`` /
``search_text`` / ``forget`` / ``export_records(path)`` /
``import_records(path)`` / ``graph_neighbors(entity, depth)`` /
``health`` / ``contamination`` / ``namespaces`` and ``Mem20Error`` with
``code`` / ``to_dict``.  Calls go through :func:`call_engine`, which
inspects the real signature and only passes arguments the engine accepts;
a meaningful option the engine cannot honour is an explicit
``unsupported_argument`` error, never silently dropped.  Where the engine
has no scoped variant (export/import/graph/forget by namespace), the
scope is applied here for real (post-filter / namespace check / rewrite),
not ignored.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hmac
import inspect
import ipaddress
import json
import os
import re
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__version__ = "6.0.0"
SERVER_NAME = "mem20-ce"
PROTOCOL_VERSION = "2024-11-05"
TOKEN_ENV_VAR = "MEM20_CE_TOKEN"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_HTTP_BODY_BYTES = 10 * 1024 * 1024
_FILTER_KEYS = ("tag", "namespace", "status", "origin", "entity")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class McpError(Exception):
    """An error with a stable machine-readable ``code``."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"error": self.message, "code": self.code,
                               "message": self.message, "is_error": True}
        out.update(self.details)
        return out


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def error_info(exc: BaseException) -> Dict[str, Any]:
    """Normalise any exception to ``{error, code, message, is_error, ...}``.

    Prefers the engine's own contract (``Mem20Error.to_dict()`` / ``.code``)
    so codes survive the MCP/CLI boundary unchanged.
    """
    to_dict = getattr(exc, "to_dict", None)
    if callable(to_dict):
        try:
            data = to_dict()
        except Exception:  # a broken to_dict must not mask the real error
            data = None
        if isinstance(data, dict) and data:
            info = dict(data)
            info.setdefault("code", getattr(exc, "code", None) or _snake(type(exc).__name__))
            info.setdefault("message", str(exc) or type(exc).__name__)
            info.setdefault("error", info["message"])
            info["is_error"] = True
            return info
    code = getattr(exc, "code", None)
    if not isinstance(code, str) or not code:
        if isinstance(exc, FileNotFoundError):
            code = "not_found"
        elif isinstance(exc, PermissionError):
            code = "permission_denied"
        elif isinstance(exc, OSError) and getattr(exc, "errno", None) == 98:
            code = "address_in_use"
        elif type(exc) is ValueError:
            code = "validation_error"
        elif type(exc) is KeyError:
            code = "not_found"
        else:
            code = _snake(type(exc).__name__)
    message = str(exc) or type(exc).__name__
    return {"error": message, "code": code, "message": message, "is_error": True}


# ---------------------------------------------------------------------------
# Result normalisation + engine adapter
# ---------------------------------------------------------------------------

def normalize(value: Any) -> Any:
    """Convert engine return values (dataclasses, records, ...) to JSON data."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((normalize(v) for v in value),
                      key=lambda v: json.dumps(v, sort_keys=True, default=str))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return normalize(dataclasses.asdict(value))
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return normalize(to_dict())
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if hasattr(value, "__dict__"):
        return normalize(vars(value))
    return str(value)


_ARG_ALIASES: Dict[str, Tuple[str, ...]] = {
    "content": ("content", "text"),
    "query": ("query", "text", "q"),
    "namespace": ("namespace", "ns"),
    "tags": ("tags", "tag"),
    "epistemic_status": ("epistemic_status", "status"),
    "filter_expr": ("filter_expr", "filter", "filters"),
    "k": ("k", "limit", "top_k", "n"),
    "limit": ("limit", "k", "top_k", "n"),
    "as_of": ("as_of", "as_of_time"),
    "recorded_as_of": ("recorded_as_of",),
    "record_id": ("record_id", "id", "memory_id"),
    "entity": ("entity",),
    "depth": ("depth", "hops", "max_depth"),
    "evidence": ("evidence",),
    "reason": ("reason",),
    "valid_from": ("valid_from",),
    "valid_to": ("valid_to",),
    "entities": ("entities",),
    "links": ("links",),
    "allow_pii": ("allow_pii",),
    "origin": ("origin", "partition"),
}


def call_engine(
    engine: Any,
    method_names: Sequence[str],
    positional: Sequence[Any] = (),
    kwargs: Optional[Dict[str, Any]] = None,
) -> Any:
    """Call the first available engine method with signature-filtered kwargs.

    ``None`` values are treated as "not supplied".  A non-``None`` option
    with no matching engine parameter raises ``unsupported_argument``
    instead of being silently ignored.
    """
    kwargs = {k: v for k, v in (kwargs or {}).items() if v is not None}
    method: Optional[Callable[..., Any]] = None
    found_name = ""
    for name in method_names:
        attr = getattr(engine, name, None)
        if attr is not None:
            method, found_name = attr, name
            break
    if method is None:
        raise McpError("unsupported_operation",
                       f"engine does not provide {'/'.join(method_names)}")
    if not callable(method):
        if positional or kwargs:
            raise McpError("unsupported_operation",
                           f"engine attribute {found_name!r} is not callable")
        return method
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return method(*positional, **kwargs)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return method(*positional, **kwargs)
    accepted = {
        name for name, p in params.items()
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    call_kwargs: Dict[str, Any] = {}
    for key, value in kwargs.items():
        target = next((a for a in _ARG_ALIASES.get(key, (key,)) if a in accepted), None)
        if target is None:
            raise McpError(
                "unsupported_argument",
                f"engine method {found_name}() does not accept {key!r}; "
                "refusing to silently drop it",
            )
        call_kwargs[target] = value
    return method(*positional, **call_kwargs)


def create_engine(store_path: Optional[str] = None) -> Any:
    """Construct ``MemoryEngine`` (lazy import: --help/version/tools-list
    keep working while the engine slice is mid-edit)."""
    from .engine import MemoryEngine

    if store_path:
        return MemoryEngine(store_path=store_path)
    return MemoryEngine()


# ---------------------------------------------------------------------------
# Filter / time helpers (shared with the CLI)
# ---------------------------------------------------------------------------

def filter_expr_from(value: Any) -> Optional[str]:
    """Normalise a filter (expr string, dict, or list of terms) to the
    engine's safe ``key=value AND ...`` expression (#576)."""
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        terms = []
        for key, val in value.items():
            if isinstance(val, (dict, list)):
                raise McpError("filter_expr",
                               f"filter value for {key!r} must be a scalar")
            terms.append(f"{key}={val}")
        return " AND ".join(terms) or None
    if isinstance(value, (list, tuple)):
        parts = [filter_expr_from(v) for v in value]
        parts = [p for p in parts if p]
        return " AND ".join(parts) or None
    raise McpError("filter_expr", "filter must be an expression string or an object")


def parse_filter_expr(filter_expr: Optional[str]) -> Dict[str, str]:
    """Parse/validate a filter_expr the same way the engine does."""
    out: Dict[str, str] = {}
    if not filter_expr:
        return out
    for part in re.split(r"\s+AND\s+", filter_expr.strip()):
        m = re.match(r"^(\w+)=(.+)$", part.strip())
        if not m or m.group(1) not in _FILTER_KEYS:
            raise McpError(
                "filter_expr",
                f"invalid filter_expr term {part!r}; allowed keys "
                f"{sorted(_FILTER_KEYS)} as key=value ANDed (#576)",
            )
        out[m.group(1)] = m.group(2).strip().strip("'\"")
    return out


def record_matches(record: Dict[str, Any], filt: Dict[str, str]) -> bool:
    if "tag" in filt and filt["tag"] not in record.get("tags", []):
        return False
    if "namespace" in filt and record.get("namespace", "default") != filt["namespace"]:
        return False
    if "status" in filt and record.get("epistemic_status") != filt["status"]:
        return False
    if "origin" in filt and record.get("origin") != filt["origin"]:
        return False
    if "entity" in filt and filt["entity"] not in record.get("entities", []):
        return False
    return True


def parse_as_of(value: Any) -> Optional[float]:
    """Epoch float from a number, numeric string, or ISO-8601 string."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise McpError("validation_error", "as_of must be an epoch number or ISO-8601 time")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            pass
        try:
            parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise McpError(
                "validation_error",
                f"as_of {value!r} is neither an epoch number nor ISO-8601",
            ) from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.timestamp()
    raise McpError("validation_error", "as_of must be an epoch number or ISO-8601 time")


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

def _obj(properties: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    schema: Dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


_NS = {"type": "string", "description": "Namespace to scope the operation to"}
_FILTER_EXPR = {
    "type": "string",
    "description": "Safe filter expression, e.g. 'tag=core AND namespace=work' "
                   "(keys: tag, namespace, status, origin, entity)",
}
_AS_OF = {"type": ["number", "string"],
          "description": "Valid-time cutoff: epoch seconds or ISO-8601"}
_K = {"type": "integer", "minimum": 1, "description": "Maximum number of hits"}

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "remember",
        "description": "Store grounded memory verbatim. Returns its id.",
        "inputSchema": _obj(
            {
                "content": {"type": "string"},
                "namespace": _NS,
                "tags": {"type": "array", "items": {"type": "string"}},
                "epistemic_status": {
                    "type": "string",
                    "description": "observed | inferred | imagined | user_stated | "
                                   "hypothesis | agent_generated",
                },
                "evidence": {"type": "object"},
                "valid_from": {"type": ["number", "string"]},
                "valid_to": {"type": ["number", "string"]},
                "entities": {"type": "array", "items": {"type": "string"}},
                "links": {"type": "array", "items": {"type": "string"}},
                "allow_pii": {"type": "boolean"},
            },
            ["content"],
        ),
    },
    {
        "name": "recall",
        "description": "Hybrid recall, grounded only (namespace/filter/as-of scoped).",
        "inputSchema": _obj(
            {"query": {"type": "string"}, "k": _K, "namespace": _NS,
             "filter_expr": _FILTER_EXPR, "as_of": _AS_OF,
             "recorded_as_of": _AS_OF},
            ["query"],
        ),
    },
    {
        "name": "search",
        "description": "Text search with safe filter_expr, grounded only.",
        "inputSchema": _obj(
            {"query": {"type": "string"}, "k": _K, "namespace": _NS,
             "filter_expr": _FILTER_EXPR, "as_of": _AS_OF,
             "recorded_as_of": _AS_OF},
            ["query"],
        ),
    },
    {
        "name": "forget",
        "description": "Forget/delete a record by id (tombstone).",
        "inputSchema": _obj(
            {"record_id": {"type": "string"}, "namespace": _NS,
             "reason": {"type": "string"}},
            ["record_id"],
        ),
    },
    {
        "name": "graph",
        "description": "Graph neighbors for an entity.",
        "inputSchema": _obj(
            {"entity": {"type": "string"},
             "depth": {"type": "integer", "minimum": 0},
             "namespace": _NS},
            ["entity"],
        ),
    },
    {
        "name": "health",
        "description": "Store health + contamination.",
        "inputSchema": _obj({}),
    },
    {
        "name": "export",
        "description": "Export records as JSONL to path, or inline when no path "
                       "is given (namespace/filter/as-of scoped).",
        "inputSchema": _obj(
            {"path": {"type": "string"}, "namespace": _NS,
             "filter_expr": _FILTER_EXPR, "as_of": _AS_OF}
        ),
    },
    {
        "name": "import",
        "description": "Import records from a JSONL path or an inline records array.",
        "inputSchema": _obj(
            {"path": {"type": "string"},
             "records": {"type": "array", "items": {"type": "object"}},
             "namespace": _NS}
        ),
    },
]

TOOL_NAMES = tuple(t["name"] for t in TOOLS)


# ---------------------------------------------------------------------------
# Argument validation helpers
# ---------------------------------------------------------------------------

def _require_str(args: Dict[str, Any], *names: str) -> str:
    for name in names:
        value = args.get(name)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise McpError("validation_error", f"{name!r} must be a non-empty string")
            return value
    raise McpError("validation_error", f"missing required argument {names[0]!r}")


def _optional_str(args: Dict[str, Any], name: str) -> Optional[str]:
    value = args.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise McpError("validation_error", f"{name!r} must be a string")
    return value


def _optional_int(args: Dict[str, Any], *names: str, minimum: int) -> Optional[int]:
    for name in names:
        value = args.get(name)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise McpError("validation_error",
                               f"{name!r} must be an integer >= {minimum}")
            return value
    return None


def _optional_str_list(args: Dict[str, Any], name: str) -> Optional[List[str]]:
    value = args.get(name)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise McpError("validation_error", f"{name!r} must be an array of strings")
    return value


# ---------------------------------------------------------------------------
# Export/import scoping (engine export/import are path-based, unscoped)
# ---------------------------------------------------------------------------

def export_scoped(engine: Any, *, namespace: Optional[str] = None,
                  filter_expr: Optional[str] = None,
                  as_of: Optional[float] = None) -> List[Dict[str, Any]]:
    """All exported records, with namespace/filter/as-of applied for real."""
    filt = parse_filter_expr(filter_expr)
    if namespace:
        filt["namespace"] = namespace
    fd, tmp = tempfile.mkstemp(prefix="mem20-ce-export-", suffix=".jsonl")
    os.close(fd)
    try:
        call_engine(engine, ("export_records", "export"), (tmp,))
        records = []
        with open(tmp, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    out = []
    for rec in records:
        if filt and not record_matches(rec, filt):
            continue
        if as_of is not None:
            vf, vt = rec.get("valid_from"), rec.get("valid_to")
            if vf is not None and as_of < vf:
                continue
            if vt is not None and as_of > vt:
                continue
        out.append(rec)
    return out


def import_records_data(engine: Any, records: List[Dict[str, Any]], *,
                        namespace: Optional[str] = None) -> Any:
    """Import inline records via a temp JSONL file (engine is path-based)."""
    fd, tmp = tempfile.mkstemp(prefix="mem20-ce-import-", suffix=".jsonl")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for rec in records:
                row = dict(rec)
                if namespace:
                    row["namespace"] = namespace
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return call_engine(engine, ("import_records", "import_"), (tmp,))
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Server core
# ---------------------------------------------------------------------------

class Mem20MCPServer:
    """JSON-RPC dispatch + tool execution over a ``MemoryEngine``."""

    def __init__(self, engine: Any = None, *, store_path: Optional[str] = None,
                 default_namespace: Optional[str] = None):
        if isinstance(engine, Mem20MCPServer):  # tolerate wrapping a server
            engine = engine._engine
        self._engine = engine
        self._store_path = store_path
        self.default_namespace = default_namespace
        self._lock = threading.Lock()

    @property
    def engine(self) -> Any:
        if self._engine is None:
            self._engine = create_engine(self._store_path)
        return self._engine

    def _namespace(self, args: Dict[str, Any]) -> Optional[str]:
        return _optional_str(args, "namespace") or self.default_namespace

    # -- tools -------------------------------------------------------------

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Execute one tool; always returns an MCP tool-result dict.

        Failures come back as ``isError: true`` with the error code in the
        payload — never as a masked success (#599).
        """
        args = arguments or {}
        if not isinstance(args, dict):
            return self._tool_error(error_info(
                McpError("validation_error", "tool arguments must be an object")))
        try:
            with self._lock:
                payload = self.dispatch_tool(name, args)
        except Exception as exc:  # engine + validation errors alike
            return self._tool_error(error_info(exc))
        return {
            "content": [{"type": "text",
                         "text": json.dumps(payload, indent=2, default=str)}],
            "structuredContent": payload if isinstance(payload, dict) else {"result": payload},
            "isError": False,
        }

    @staticmethod
    def _tool_error(info: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "content": [{"type": "text",
                         "text": json.dumps(info, indent=2, default=str)}],
            "structuredContent": info,
            "isError": True,
        }

    def dispatch_tool(self, name: str, args: Dict[str, Any]) -> Any:
        """Run a tool and return its payload; raises on failure."""
        eng = self.engine
        if name == "remember":
            content = _require_str(args, "content")
            evidence = args.get("evidence")
            if evidence is not None and not isinstance(evidence, dict):
                raise McpError("validation_error", "'evidence' must be an object")
            result = normalize(call_engine(
                eng, ("remember",), (content,),
                {
                    "namespace": self._namespace(args),
                    "tags": _optional_str_list(args, "tags"),
                    "epistemic_status": _optional_str(args, "epistemic_status")
                    or _optional_str(args, "status"),
                    "evidence": evidence,
                    "valid_from": parse_as_of(args.get("valid_from")),
                    "valid_to": parse_as_of(args.get("valid_to")),
                    "entities": _optional_str_list(args, "entities"),
                    "links": _optional_str_list(args, "links"),
                    "allow_pii": True if args.get("allow_pii") else None,
                },
            ))
            return {"id": result} if isinstance(result, str) else result
        if name in ("recall", "search"):
            query = _require_str(args, "query")
            as_of = parse_as_of(args.get("as_of"))
            recorded_as_of = parse_as_of(args.get("recorded_as_of"))
            common = {
                "k": _optional_int(args, "k", "limit", minimum=1),
                "namespace": self._namespace(args),
                "filter_expr": filter_expr_from(
                    args.get("filter_expr", args.get("filter"))),
            }
            if name == "recall" or as_of is not None or recorded_as_of is not None:
                # search_text() is recall() without the bitemporal cutoffs;
                # route through recall when they are supplied.
                result = normalize(call_engine(
                    eng, ("recall",), (query,),
                    {**common, "as_of": as_of, "recorded_as_of": recorded_as_of},
                ))
            else:
                result = normalize(call_engine(
                    eng, ("search_text", "search"), (query,), common))
            if isinstance(result, list):
                return {"hits": result, "count": len(result)}
            return result
        if name == "forget":
            record_id = _require_str(args, "record_id", "id")
            namespace = self._namespace(args)
            if namespace and callable(getattr(eng, "get", None)):
                record = call_engine(eng, ("get",), (record_id,))
                if isinstance(record, dict) and \
                        record.get("namespace", "default") != namespace:
                    raise McpError(
                        "not_found",
                        f"no record {record_id} in namespace {namespace!r}")
            result = normalize(call_engine(
                eng, ("forget", "delete", "remove"), (record_id,),
                {"reason": _optional_str(args, "reason")},
            ))
            if isinstance(result, bool):
                return {"forgotten": result, "id": record_id}
            return result if result is not None else {"forgotten": True, "id": record_id}
        if name == "graph":
            entity = _require_str(args, "entity", "record_id", "id")
            depth = _optional_int(args, "depth", minimum=0)
            result = normalize(call_engine(
                eng, ("graph_neighbors", "graph_neighbours", "neighbors", "neighbours"),
                (entity,), {"depth": depth},
            ))
            namespace = self._namespace(args)
            if namespace and isinstance(result, dict) and \
                    isinstance(result.get("records"), list):
                records = [r for r in result["records"]
                           if r.get("namespace", "default") == namespace]
                result = {
                    **result,
                    "namespace": namespace,
                    "records": records,
                    "record_ids": sorted(r["id"] for r in records if "id" in r),
                    "entities": sorted(
                        {entity} | {e for r in records for e in r.get("entities", [])}),
                }
            if isinstance(result, list):
                return {"neighbors": result, "count": len(result)}
            return result
        if name == "health":
            return normalize(call_engine(eng, ("health",)))
        if name == "export":
            namespace = self._namespace(args)
            filter_expr = filter_expr_from(args.get("filter_expr", args.get("filter")))
            as_of = parse_as_of(args.get("as_of"))
            path = _optional_str(args, "path")
            if path and not namespace and not filter_expr and as_of is None:
                return normalize(call_engine(eng, ("export_records", "export"), (path,)))
            records = export_scoped(eng, namespace=namespace,
                                    filter_expr=filter_expr, as_of=as_of)
            if path:
                target = Path(os.path.expanduser(path))
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "w", encoding="utf-8") as fh:
                    for rec in records:
                        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                return {"exported": len(records), "path": str(target)}
            return {"records": records, "count": len(records)}
        if name == "import":
            namespace = self._namespace(args)
            records = args.get("records")
            path = _optional_str(args, "path")
            if records is not None:
                if not isinstance(records, list) or not all(
                        isinstance(r, dict) for r in records):
                    raise McpError("validation_error",
                                   "'records' must be an array of objects")
                result = normalize(import_records_data(
                    eng, records, namespace=namespace))
            elif path:
                if namespace:
                    rows = []
                    with open(os.path.expanduser(path), "r", encoding="utf-8") as fh:
                        for line in fh:
                            line = line.strip()
                            if line:
                                rows.append(json.loads(line))
                    result = normalize(import_records_data(
                        eng, rows, namespace=namespace))
                else:
                    result = normalize(call_engine(
                        eng, ("import_records", "import_"), (path,)))
            else:
                raise McpError("validation_error",
                               "import requires 'path' or 'records'")
            if isinstance(result, int) and not isinstance(result, bool):
                return {"imported": result}
            return result if result is not None else {"imported": 0}
        raise McpError("unknown_tool",
                       f"unknown tool {name!r}; available: {', '.join(TOOL_NAMES)}")

    # -- JSON-RPC ----------------------------------------------------------

    def handle_request(self, payload: Any) -> Optional[Any]:
        """Handle one JSON-RPC message; ``None`` means notification (no reply)."""
        if isinstance(payload, list):  # JSON-RPC batch
            replies = [r for r in (self.handle_request(p) for p in payload)
                       if r is not None]
            return replies or None
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" \
                or not isinstance(payload.get("method"), str):
            req_id = payload.get("id") if isinstance(payload, dict) else None
            return self._rpc_error(req_id, -32600, "Invalid Request")
        method = payload["method"]
        req_id = payload.get("id")
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            return self._rpc_error(req_id, -32602, "Invalid params: expected object")
        if "id" not in payload:  # notification (e.g. notifications/initialized)
            return None
        if method == "initialize":
            client_version = params.get("protocolVersion")
            return self._rpc_result(req_id, {
                "protocolVersion": client_version
                if isinstance(client_version, str) else PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
            })
        if method == "ping":
            return self._rpc_result(req_id, {})
        if method == "tools/list":
            return self._rpc_result(req_id, {"tools": TOOLS})
        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return self._rpc_error(req_id, -32602,
                                       "Invalid params: 'name' is required")
            return self._rpc_result(
                req_id, self.call_tool(tool_name, params.get("arguments") or {}))
        return self._rpc_error(req_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _rpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _rpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": code, "message": message}}


MCPServer = Mem20MCPServer


def _as_server(engine_or_server: Any, store_path: Optional[str] = None,
               default_namespace: Optional[str] = None) -> Mem20MCPServer:
    if isinstance(engine_or_server, Mem20MCPServer):
        return engine_or_server
    return Mem20MCPServer(engine_or_server, store_path=store_path,
                          default_namespace=default_namespace)


def call_tool(engine: Any, name: str, args: Optional[Dict[str, Any]] = None) -> Any:
    """Module-level tool call returning the payload (raises on failure)."""
    return _as_server(engine).dispatch_tool(name, args or {})


def handle(engine: Any, request: Dict[str, Any]) -> Optional[Any]:
    """Module-level JSON-RPC handler: ``handle(engine, request) -> reply``."""
    return _as_server(engine).handle_request(request)


# ---------------------------------------------------------------------------
# stdio transport
# ---------------------------------------------------------------------------

def run_stdio(engine_or_server: Any = None, *,
              store_path: Optional[str] = None,
              default_namespace: Optional[str] = None,
              stdin: Optional[Iterable[str]] = None,
              stdout: Any = None) -> int:
    server = _as_server(engine_or_server, store_path, default_namespace)
    out = stdout if stdout is not None else sys.stdout
    for line in (stdin if stdin is not None else sys.stdin):
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            reply: Optional[Any] = Mem20MCPServer._rpc_error(
                None, -32700, f"Parse error: {exc}")
        else:
            reply = server.handle_request(payload)
        if reply is not None:
            out.write(json.dumps(reply, default=str) + "\n")
            out.flush()
    return 0


serve_stdio = run_stdio


# ---------------------------------------------------------------------------
# HTTP transport (authenticated; #457)
# ---------------------------------------------------------------------------

def is_loopback_host(host: str) -> bool:
    host = (host or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        # A hostname we cannot prove is loopback is treated as remote:
        # no DNS resolution games on the auth boundary.
        return False


def resolve_token(token: Optional[str] = None) -> Optional[str]:
    """Explicit token wins; otherwise ``MEM20_CE_TOKEN``.  Empty = missing."""
    value = token if token is not None else os.environ.get(TOKEN_ENV_VAR)
    value = (value or "").strip()
    return value or None


def validate_bind(host: str, token: Optional[str]) -> str:
    """Enforce the auth boundary; returns the resolved token.

    A bearer token is always required, and a non-loopback bind without one
    is refused with its own code (#457) so the failure is unmistakable.
    """
    resolved = resolve_token(token)
    if resolved is None:
        if not is_loopback_host(host):
            raise McpError(
                "unauthenticated_non_loopback_bind",
                f"refusing to bind non-loopback host {host!r} without a bearer "
                f"token (set {TOKEN_ENV_VAR} or pass --token) (#457)",
            )
        raise McpError(
            "token_required",
            f"HTTP serve mode requires a bearer token "
            f"(set {TOKEN_ENV_VAR} or pass --token)",
        )
    return resolved


def create_http_server(engine_or_server: Any = None, host: str = DEFAULT_HOST,
                       port: int = DEFAULT_PORT, token: Optional[str] = None, *,
                       store_path: Optional[str] = None,
                       default_namespace: Optional[str] = None) -> ThreadingHTTPServer:
    """Build (but do not start) the authenticated HTTP MCP server."""
    resolved_token = validate_bind(host, token)
    mcp = _as_server(engine_or_server, store_path, default_namespace)

    class Handler(BaseHTTPRequestHandler):
        server_version = f"{SERVER_NAME}/{__version__}"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *fmt_args: Any) -> None:
            sys.stderr.write(f"{self.address_string()} - {fmt % fmt_args}\n")

        def _send_json(self, status: int, payload: Any,
                       extra_headers: Optional[Dict[str, str]] = None) -> None:
            body = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            scheme, _, presented = self.headers.get("Authorization", "").partition(" ")
            return scheme.lower() == "bearer" and hmac.compare_digest(
                presented.strip(), resolved_token)

        def _handle(self) -> None:
            if not self._authorized():
                self._send_json(
                    401,
                    {"error": "unauthorized", "code": "unauthorized",
                     "message": "missing or invalid bearer token",
                     "is_error": True},
                    {"WWW-Authenticate": "Bearer"},
                )
                return
            path = self.path.split("?", 1)[0]
            if path not in ("/mcp", "/"):
                self._send_json(404, {"error": "not_found", "code": "not_found",
                                      "message": f"no such path {path!r}; use POST /mcp",
                                      "is_error": True})
                return
            if self.command != "POST":
                self._send_json(405, {"error": "method_not_allowed",
                                      "code": "method_not_allowed",
                                      "message": "use POST /mcp", "is_error": True},
                                {"Allow": "POST"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0:
                self._send_json(400, Mem20MCPServer._rpc_error(
                    None, -32600, "Invalid Content-Length"))
                return
            if length > MAX_HTTP_BODY_BYTES:
                self._send_json(413, {"error": "payload_too_large",
                                      "code": "payload_too_large",
                                      "message": f"body exceeds {MAX_HTTP_BODY_BYTES} bytes",
                                      "is_error": True})
                return
            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else None
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(400, Mem20MCPServer._rpc_error(
                    None, -32700, f"Parse error: {exc}"))
                return
            reply = mcp.handle_request(payload)
            if reply is None:  # notification
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_json(200, reply)

        do_GET = _handle
        do_POST = _handle
        do_PUT = _handle
        do_DELETE = _handle

    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    return httpd


def serve_http(engine_or_server: Any = None, host: str = DEFAULT_HOST,
               port: int = DEFAULT_PORT, token: Optional[str] = None, *,
               store_path: Optional[str] = None,
               default_namespace: Optional[str] = None) -> int:
    """Blocking authenticated HTTP serve.  ``serve_http(engine, host, port, token)``."""
    httpd = create_http_server(engine_or_server, host, port, token,
                               store_path=store_path,
                               default_namespace=default_namespace)
    bound_host, bound_port = httpd.server_address[:2]
    print(f"mem20-ce {__version__} MCP HTTP listening on "
          f"http://{bound_host}:{bound_port}/mcp (bearer auth required)",
          file=sys.stderr, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


# ---------------------------------------------------------------------------
# Standalone entry point: mem20-ce-mcp / python -m mem20_ce.mcp_server
# ---------------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mem20-ce-mcp", description="mem20-ce MCP server (stdio by default)")
    parser.add_argument("--store", default=None, help="Store path")
    parser.add_argument("--namespace", default=None,
                        help="Default namespace for tools")
    parser.add_argument("--http", action="store_true",
                        help="Serve HTTP instead of stdio")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help="HTTP bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="HTTP bind port")
    parser.add_argument("--token", default=None,
                        help=f"Bearer token (required for HTTP; default: ${TOKEN_ENV_VAR})")
    args = parser.parse_args(argv)
    try:
        if args.http:
            return serve_http(None, args.host, args.port, args.token,
                              store_path=args.store,
                              default_namespace=args.namespace)
        return run_stdio(None, store_path=args.store,
                         default_namespace=args.namespace)
    except McpError as exc:
        print(f"error [{exc.code}]: {exc.message}", file=sys.stderr)
        return 1
    except Exception as exc:
        info = error_info(exc)
        print(f"error [{info['code']}]: {info['message']}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
