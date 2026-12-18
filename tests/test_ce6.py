import json, time
import pytest
from mem20_ce import MemoryEngine, PIIError, EpistemicVetoError, BackendError
from mem20_ce.engine import Mem20Error

@pytest.fixture
def eng(tmp_path): return MemoryEngine(store_path=tmp_path/"s")

def test_verbatim_exact_first(eng):
    eng.remember("the deploy key rotates on Monday morning")
    eng.remember("deploy key")
    hits = eng.recall("deploy key").hits
    assert hits[0]["record"]["content"] == "deploy key"

def test_epistemic_veto_and_pii(eng):
    with pytest.raises(EpistemicVetoError):
        eng.remember("imagined thing", epistemic_status="imagined")
    with pytest.raises(PIIError):
        eng.remember("ssn 123-45-6789 on file")
    with pytest.raises(PIIError):
        eng.remember("card 4242 4242 4242 4242")
    rid = eng.remember("ssn 123-45-6789 on file", allow_pii=True,
                       evidence={"confirmation": "owner consent"})
    assert rid

def test_bitemporal(eng):
    eng.remember("alpha fact", valid_from=1000.0, valid_to=2000.0)
    assert eng.recall("alpha", as_of=1500.0).hits
    assert not eng.recall("alpha", as_of=3000.0).hits
    assert not eng.recall("alpha", recorded_as_of=1000.0).hits

def test_graph_namespaces_filter(eng):
    eng.remember("Jesse Moore builds mem20 in La Jara", namespace="work", tags=["core"])
    eng.remember("Jammee Moore lives in La Jara", namespace="home")
    g = eng.graph_neighbors("La Jara", depth=1)
    assert len(g["record_ids"]) >= 1
    assert eng.recall("Moore", namespace="home").hits[0]["record"]["namespace"] == "home"
    assert eng.search_text("mem20", filter_expr="tag=core AND namespace=work").hits
    with pytest.raises(Mem20Error):
        eng.search_text("x", filter_expr="__import__('os')=1")
    assert set(eng.namespaces()) == {"work", "home"}

def test_dedupe_consolidate_export_import_forget(eng, tmp_path):
    a = eng.remember("same content here")
    assert eng.remember("same content here") == a
    eng.remember("same content here", dedupe=False)
    assert eng.dedupe()["duplicate_count"] == 1
    assert eng.consolidate()["removed_count"] == 1
    out = tmp_path/"exp.jsonl"
    assert eng.export_records(out)["exported"] == 1
    eng2 = MemoryEngine(store_path=tmp_path/"s2")
    assert eng2.import_records(out)["imported"] == 1
    assert eng2.recall("same content").hits  # imported recallable, one store
    eng2.forget(eng2.recall("same content").hits[0]["record"]["id"])
    assert not eng2.recall("same content").hits

def test_backend_phantom_and_honest_errors(tmp_path):
    with pytest.raises(BackendError):
        MemoryEngine(store_path=tmp_path/"x", backend="pinecone")
    try:
        MemoryEngine(store_path=tmp_path/"y", backend="pinecone")
    except Mem20Error as e:
        assert e.to_dict()["is_error"] is True and e.code == "backend_unavailable"

def test_hybrid_ranking(eng):
    eng.remember("the cat sat on the mat")
    eng.remember("quantum chromodynamics lattice gauge theory")
    hits = eng.recall("cat mat").hits
    assert "cat" in hits[0]["record"]["content"]

def test_mcp_stdio_and_http_auth(tmp_path):
    from mem20_ce.mcp_server import handle, serve_http
    from mem20_ce import MemoryEngine as ME
    eng = ME(store_path=tmp_path/"m")
    r = handle(eng, {"jsonrpc":"2.0","id":1,"method":"tools/call",
                     "params":{"name":"remember","arguments":{"content":"hello mem20"}}})
    assert r["result"]["isError"] is False
    r = handle(eng, {"jsonrpc":"2.0","id":2,"method":"tools/call",
                     "params":{"name":"remember","arguments":{"content":"ssn 123-45-6789"}}})
    assert r["result"]["isError"] is True
    with pytest.raises(Exception):
        serve_http(eng, "0.0.0.0", 0, None)
