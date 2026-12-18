"""CLI for mem20-ce 6.0.

Subcommands: remember / simulate / recall / search / promote / forget /
graph / export / import / health / contamination / namespaces / mcp /
serve / version, with ``--namespace`` / ``--filter`` / ``--as-of`` scoping
where the operation supports it.

Honest failures: any engine/validation error prints
``error [<code>]: <message>`` to stderr (code from ``Mem20Error`` when the
engine provides one) and exits 1 — never a masked success (#599).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence

from .mcp_server import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    TOKEN_ENV_VAR,
    McpError,
    Mem20MCPServer,
    call_engine,
    create_engine,
    create_http_server,
    error_info,
    export_scoped,
    filter_expr_from,
    import_records_data,
    normalize,
    parse_as_of,
    run_stdio,
)

__version__ = "6.0.0"

_EPISTEMIC_HELP = (
    "Epistemic basis: observed, inferred, imagined, user_stated, "
    "hypothesis, agent_generated"
)
_FILTER_HELP = (
    "Safe filter term/expression, repeatable, e.g. --filter tag=core "
    "--filter namespace=work (keys: tag, namespace, status, origin, entity)"
)


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def _common() -> argparse.ArgumentParser:
    """Options accepted after the subcommand as well as before it."""
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--store", dest="store_override", default=None,
                   help="Store path (overrides the global --store)")
    return p


def _scoped() -> argparse.ArgumentParser:
    p = _common()
    p.add_argument("--namespace", default=None, help="Namespace to scope to")
    return p


def _query_scoped() -> argparse.ArgumentParser:
    p = _scoped()
    p.add_argument("--filter", dest="filters", action="append", default=[],
                   metavar="KEY=VALUE", help=_FILTER_HELP)
    p.add_argument("--filter-expr", dest="filter_expr", default=None,
                   metavar="EXPR", help="Filter expression, e.g. 'tag=core AND namespace=work'")
    p.add_argument("--as-of", dest="as_of", default=None,
                   help="Valid-time cutoff (epoch seconds or ISO-8601)")
    p.add_argument("--recorded-as-of", dest="recorded_as_of", default=None,
                   help="Recorded-time cutoff (epoch seconds or ISO-8601)")
    return p


def _write_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--tag", action="append", default=[], help="Tag (repeatable)")
    p.add_argument("--entity", action="append", default=[],
                   help="Entity name (repeatable; default: extracted)")
    p.add_argument("--link", action="append", default=[],
                   help="Linked record id (repeatable)")
    p.add_argument("--valid-from", default=None,
                   help="Valid-from time (epoch seconds or ISO-8601)")
    p.add_argument("--valid-to", default=None,
                   help="Valid-to time (epoch seconds or ISO-8601)")
    p.add_argument("--evidence", default=None, help="Evidence as a JSON object")
    p.add_argument("--allow-pii", action="store_true",
                   help="Allow PII-bearing content (requires --evidence)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mem20-ce", description="mem20 Core Edition")
    parser.add_argument("--store", default=None,
                        help="Store path (default: $MEM20_CE_STORE or ~/.mem20-ce/store)")
    parser.add_argument("--version", action="version",
                        version=f"mem20-ce {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("remember", parents=[_scoped()], help="Store a grounded fact")
    p.add_argument("content")
    p.add_argument("--status", "--epistemic-status", dest="status",
                   default="observed", help=_EPISTEMIC_HELP)
    _write_options(p)

    p = sub.add_parser("simulate", parents=[_scoped()],
                       help="Store a simulated hypothesis (never grounded recall)")
    p.add_argument("content")
    p.add_argument("--status", "--epistemic-status", dest="status",
                   default="hypothesis", help=_EPISTEMIC_HELP)
    _write_options(p)

    for name, help_text in (("recall", "Recall grounded memory"),
                            ("search", "Full-text search over grounded memory")):
        p = sub.add_parser(name, parents=[_query_scoped()], help=help_text)
        p.add_argument("query")
        p.add_argument("-k", "--limit", dest="k", type=int, default=5,
                       help="Maximum number of hits (default 5)")

    p = sub.add_parser("promote", parents=[_common()],
                       help="Promote a simulated record to grounded")
    p.add_argument("record_id")
    p.add_argument("--confirmation", default=None, help="External attestation string")
    p.add_argument("--prediction-ref", default=None,
                   help="Recorded prior prediction this resolves")
    p.add_argument("--observed-outcome", default=None, help="Real-world outcome observed")

    p = sub.add_parser("forget", parents=[_scoped()], help="Forget a record by id")
    p.add_argument("record_id")
    p.add_argument("--reason", default=None, help="Reason recorded on the tombstone")

    p = sub.add_parser("graph", parents=[_scoped()],
                       help="Graph neighbours of an entity")
    p.add_argument("entity")
    p.add_argument("--depth", type=int, default=1, help="Traversal depth (default 1)")

    p = sub.add_parser("export", parents=[_scoped()],
                       help="Export records (JSONL by default)")
    p.add_argument("path", nargs="?", default=None,
                   help="Output file (default: stdout)")
    p.add_argument("-o", "--output", default=None, help="Output file (alias)")
    p.add_argument("--format", choices=("jsonl", "json"), default="jsonl")
    p.add_argument("--filter", dest="filters", action="append", default=[],
                   metavar="KEY=VALUE", help=_FILTER_HELP)
    p.add_argument("--filter-expr", dest="filter_expr", default=None, metavar="EXPR")
    p.add_argument("--as-of", dest="as_of", default=None,
                   help="Valid-time cutoff (epoch seconds or ISO-8601)")

    p = sub.add_parser("import", parents=[_scoped()],
                       help="Import records from a JSONL/JSON file (or stdin with -)")
    p.add_argument("path", nargs="?", default="-", help="Input file (default: stdin)")
    p.add_argument("--format", choices=("auto", "json", "jsonl"), default="auto")

    sub.add_parser("health", parents=[_common()],
                   help="Store health + contamination")
    sub.add_parser("contamination", parents=[_common()],
                   help="Contamination report")
    sub.add_parser("namespaces", parents=[_common()], help="List namespaces")

    sub.add_parser("mcp", parents=[_scoped()],
                   help="Run the MCP server on stdio (JSON-RPC)")

    p = sub.add_parser("serve", parents=[_scoped()],
                       help="Run the MCP server over authenticated HTTP")
    p.add_argument("--host", default=DEFAULT_HOST,
                   help=f"Bind host (default {DEFAULT_HOST})")
    p.add_argument("--port", type=int, default=DEFAULT_PORT,
                   help=f"Bind port (default {DEFAULT_PORT})")
    p.add_argument("--token", default=None,
                   help=f"Bearer token (required; default: ${TOKEN_ENV_VAR})")

    sub.add_parser("version", parents=[_common()], help="Print the version")
    return parser


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _filter_expr(args: argparse.Namespace) -> Optional[str]:
    parts: List[str] = []
    for raw in getattr(args, "filters", []) or []:
        raw = raw.strip()
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise McpError("filter_expr", f"invalid --filter JSON: {exc}") from exc
            expr = filter_expr_from(parsed)
        else:
            expr = filter_expr_from(raw)
        if expr:
            parts.append(expr)
    if getattr(args, "filter_expr", None):
        parts.append(args.filter_expr.strip())
    return " AND ".join(parts) or None


def _parse_evidence(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise McpError("validation_error", f"invalid --evidence JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise McpError("validation_error", "--evidence must be a JSON object")
    return parsed


def _store_path(args: argparse.Namespace) -> Optional[str]:
    return (
        getattr(args, "store_override", None)
        or getattr(args, "store", None)
        or os.environ.get("MEM20_CE_STORE")
        or None  # engine default (~/.mem20-ce/store)
    )


def _print_json(payload: Any) -> None:
    print(json.dumps(normalize(payload), indent=2, default=str))


def _print_id_or_json(result: Any) -> None:
    result = normalize(result)
    if isinstance(result, str):
        print(result)  # bare id, as in 0.2.x
    else:
        _print_json(result)


def _read_import_records(path: str, fmt: str) -> List[Dict[str, Any]]:
    if path == "-":
        text = sys.stdin.read()
    else:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as fh:
            text = fh.read()
    text = text.strip()
    if not text:
        raise McpError("validation_error", "import input is empty")
    records: Any = None
    if fmt in ("auto", "json"):
        try:
            records = json.loads(text)
        except json.JSONDecodeError:
            if fmt == "json":
                raise McpError("validation_error", "import input is not valid JSON")
            records = None
    if records is None:  # JSONL: one record object per line
        records = []
        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise McpError(
                    "validation_error",
                    f"import line {lineno} is not valid JSON: {exc}",
                ) from exc
    if isinstance(records, dict) and isinstance(records.get("records"), list):
        records = records["records"]  # accept an export envelope too
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise McpError(
            "validation_error",
            "import input must be a JSON array of record objects "
            "(or {\"records\": [...]}, or JSONL)",
        )
    return records


# ---------------------------------------------------------------------------
# Command execution
# ---------------------------------------------------------------------------

def _run(args: argparse.Namespace) -> int:
    cmd = args.cmd
    if cmd == "version":
        print(__version__)
        return 0

    store = _store_path(args)
    namespace = getattr(args, "namespace", None)

    if cmd == "mcp":
        return run_stdio(None, store_path=store, default_namespace=namespace)
    if cmd == "serve":
        httpd = create_http_server(
            Mem20MCPServer(store_path=store, default_namespace=namespace),
            args.host, args.port, args.token,
        )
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

    eng = create_engine(store)

    if cmd in ("remember", "simulate"):
        write_kwargs: Dict[str, Any] = {
            "namespace": namespace,
            "tags": args.tag or None,
            "epistemic_status": args.status,
            "evidence": _parse_evidence(args.evidence),
            "valid_from": parse_as_of(args.valid_from),
            "valid_to": parse_as_of(args.valid_to),
            "entities": args.entity or None,
            "links": args.link or None,
            "allow_pii": True if args.allow_pii else None,
        }
        if cmd == "remember":
            _print_id_or_json(call_engine(eng, ("remember",), (args.content,),
                                          write_kwargs))
        elif callable(getattr(eng, "remember_simulated", None)):
            _print_id_or_json(call_engine(eng, ("remember_simulated",),
                                          (args.content,), write_kwargs))
        else:
            # No simulated entry point: only proceed if the simulated origin
            # can be recorded explicitly — never file a hypothesis as grounded.
            _print_id_or_json(call_engine(
                eng, ("remember",), (args.content,),
                {**write_kwargs, "origin": "simulated"}))
    elif cmd in ("recall", "search"):
        if args.k < 1:
            raise McpError("validation_error", "-k/--limit must be >= 1")
        server = Mem20MCPServer(eng)
        result = server.dispatch_tool(cmd, {
            "query": args.query,
            "k": args.k,
            "namespace": namespace,
            "filter_expr": _filter_expr(args),
            "as_of": parse_as_of(args.as_of),
            "recorded_as_of": parse_as_of(args.recorded_as_of),
        })
        _print_json(result)
    elif cmd == "promote":
        evidence: Dict[str, Any] = {}
        if args.confirmation:
            evidence["confirmation"] = args.confirmation
        if args.prediction_ref or args.observed_outcome:
            evidence["prediction_error_evidence"] = {
                "prediction_ref": args.prediction_ref or "",
                "observed_outcome": args.observed_outcome or "",
            }
        _print_id_or_json(call_engine(eng, ("promote",), (args.record_id,),
                                      {"evidence": evidence}))
    elif cmd == "forget":
        _print_json(Mem20MCPServer(eng).dispatch_tool("forget", {
            "record_id": args.record_id,
            "namespace": namespace,
            "reason": args.reason,
        }))
    elif cmd == "graph":
        if args.depth < 0:
            raise McpError("validation_error", "--depth must be >= 0")
        _print_json(Mem20MCPServer(eng).dispatch_tool("graph", {
            "entity": args.entity,
            "depth": args.depth,
            "namespace": namespace,
        }))
    elif cmd == "export":
        output = args.output or args.path
        if args.output and args.path and args.output != args.path:
            raise McpError("validation_error",
                           "export path given twice (positional and --output differ)")
        filter_expr = _filter_expr(args)
        as_of = parse_as_of(args.as_of)
        if output and args.format == "jsonl" and not namespace \
                and not filter_expr and as_of is None:
            _print_json(call_engine(eng, ("export_records", "export"), (output,)))
        else:
            records = export_scoped(eng, namespace=namespace,
                                    filter_expr=filter_expr, as_of=as_of)
            if args.format == "json":
                text = json.dumps(records, indent=2, default=str) + "\n"
            else:
                text = "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n"
                               for r in records)
            if output:
                target = os.path.expanduser(output)
                parent = os.path.dirname(os.path.abspath(target))
                os.makedirs(parent, exist_ok=True)
                with open(target, "w", encoding="utf-8") as fh:
                    fh.write(text)
                    fh.flush()
                    os.fsync(fh.fileno())
                _print_json({"exported": len(records), "path": target,
                             "format": args.format})
            else:
                sys.stdout.write(text)
    elif cmd == "import":
        if args.path != "-" and args.format in ("auto", "jsonl") and not namespace:
            # Native path: engine import_records skips duplicates/invalid
            # rows and reports the counts.  Peek first so a JSON array
            # file still goes through the record parser below.
            with open(os.path.expanduser(args.path), "r", encoding="utf-8") as fh:
                first = fh.read(4096).lstrip()[:1]
            if first != "[":
                _print_json(call_engine(eng, ("import_records", "import_"),
                                        (args.path,)))
                return 0
        records = _read_import_records(args.path, args.format)
        _print_json(import_records_data(eng, records, namespace=namespace))
    elif cmd == "health":
        _print_json(call_engine(eng, ("health",)))
    elif cmd == "contamination":
        _print_json(call_engine(eng, ("contamination",)))
    elif cmd == "namespaces":
        result = normalize(call_engine(eng, ("namespaces", "list_namespaces")))
        _print_json({"namespaces": result} if isinstance(result, list) else result)
    else:  # pragma: no cover - argparse restricts cmd
        raise McpError("unknown_command", f"unknown command {cmd!r}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except KeyboardInterrupt:
        print("error [interrupted]: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 1
    except Exception as exc:
        info = error_info(exc)
        print(f"error [{info['code']}]: {info['message']}", file=sys.stderr)
        extra = {k: v for k, v in info.items()
                 if k not in ("code", "message", "error", "is_error")}
        if extra:
            print(json.dumps(extra, default=str), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
