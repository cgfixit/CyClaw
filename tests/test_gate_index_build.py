"""Tests for the first-run index-build routes (POST /index/build, GET /index/status).

A missing index has always been fail-soft -- /query answers 503
INDEX_NOT_FOUND rather than crashing -- but the only way out was a CLI command
plus a process restart. These routes let the console recover from first-run in
place, so they are the one path a brand-new operator is guaranteed to touch.

The real build cannot run here: it needs the sentence-transformers model, which
tests/conftest.py mocks away and CI has no network for. So build_index is
patched throughout and the assertions are about the STATE MACHINE and the
GATES -- which is where the risk actually is (a concurrent second build
corrupts the index; a non-loopback caller must not be able to start one).
"""

import asyncio
import logging
import threading
import time
from unittest.mock import patch

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import gate


@pytest.fixture
def idle_client(monkeypatch):
    """A client with the build state reset to idle, restored afterwards.

    gate._index_build is module-global, so a test that leaves it "running"
    would make every later test's /index/build return 409. Save and restore.

    CYCLAW_API_KEY is cleared so these tests exercise the first-run gate no
    matter what the job exports (the CyClaw-Sandbox verify job sets a smoke
    key for the whole suite). Once the key is set the route also needs a
    credential (#1528); TestIndexBuildCredentialGate sets it explicitly.
    """
    monkeypatch.delenv("CYCLAW_API_KEY", raising=False)
    saved = dict(gate._index_build)
    gate._index_build.update({
        "state": "idle", "started_at": None, "finished_at": None,
        "error": None, "chunks_done": 0, "chunks_total": 0,
    })
    client = TestClient(
        gate.app,
        base_url="http://localhost",  # DevSkim: ignore DS162092,DS137138 - test loopback host
        client=("127.0.0.1", 51234),  # DevSkim: ignore DS162092,DS137138
    )
    try:
        yield client
    finally:
        gate._index_build.clear()
        gate._index_build.update(saved)


class TestIndexStatus:
    def test_status_is_always_200_even_with_no_index(self, idle_client):
        """Never 404/503: the console polls this to decide what to render, so an
        error status would be indistinguishable from 'no index yet'."""
        resp = idle_client.get("/index/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "idle"
        assert body["error"] is None
        assert "index_ready" in body

    def test_status_reports_progress_from_the_running_build(self, idle_client):
        gate._index_build.update({
            "state": "running", "started_at": 100.0, "finished_at": None,
            "chunks_done": 40, "chunks_total": 120,
        })
        body = idle_client.get("/index/status").json()
        assert body["state"] == "running"
        assert (body["chunks_done"], body["chunks_total"]) == (40, 120)
        assert body["elapsed_sec"] is not None

    def test_status_survives_more_than_the_per_ip_budget(self, idle_client):
        """Deliberately exempt from the limiter, and this proves it end to end.

        The console polls this every INDEX_POLL_MS (1.5s) for the whole length
        of a build -- 40 of the 60 requests a single IP gets per minute, on a
        budget shared with the operator's own /query traffic. Throttling a
        progress bar to protect the server from the progress bar is the wrong
        trade when the handler is a lock-guarded dict copy, so the route
        carries no limiter dependency. Reads RATE_LIMIT_REQUESTS rather than a
        literal 60 so it tracks config.yaml.

        Own client on an otherwise-unused loopback IP: the limiter is a
        process-global per-IP bucket, so spending 65 requests on idle_client's
        shared 127.0.0.1 would starve other tests in a full-suite run.
        """
        client = TestClient(
            gate.app,
            base_url="http://localhost",  # DevSkim: ignore DS162092,DS137138 - test loopback host
            client=("127.0.0.8", 51234),  # DevSkim: ignore DS162092,DS137138
        )
        codes = {client.get("/index/status").status_code for _ in range(gate.RATE_LIMIT_REQUESTS + 5)}
        assert codes == {200}


class TestIndexBuildGates:
    @pytest.mark.parametrize("header", [
        "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP", "Forwarded",
    ])
    def test_loopback_peer_behind_a_reverse_proxy_is_refused(self, idle_client, header):
        """Behind a same-host proxy or tunnel every caller's socket peer is
        loopback, so the peer check alone would let anyone who can reach the
        proxy start a build (#1526 F7). Same refusal /auth/bootstrap-password
        makes; the build runner is patched so a regression fails on the status
        code, not on a real build. Own loopback IP, like
        test_status_survives_more_than_the_per_ip_budget: five parametrized
        requests on idle_client's shared 127.0.0.1 bucket starve later tests."""
        proxied = TestClient(
            gate.app,
            base_url="http://localhost",  # DevSkim: ignore DS162092,DS137138 - test loopback host
            client=("127.0.0.9", 51234),  # DevSkim: ignore DS162092,DS137138
        )
        with patch.object(gate, "_run_index_build") as run:
            resp = proxied.post("/index/build", headers={header: "198.51.100.9"})
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "INDEX_BUILD_LOOPBACK_ONLY"
        assert gate._index_build["state"] == "idle"
        run.assert_not_called()

    def test_non_loopback_peer_is_refused(self):
        """The gate is the SOCKET peer, which a Host or Origin header cannot
        forge. Deliberately not the API key: on a genuine first run
        CYCLAW_API_KEY may be unset, and an unset key fails CLOSED, which would
        brick the exact flow this route exists to unblock."""
        remote = TestClient(
            gate.app,
            base_url="http://localhost",  # DevSkim: ignore DS162092,DS137138 - test loopback host
            client=("203.0.113.7", 51234),  # DevSkim: ignore DS162092,DS137138 - TEST-NET-3
        )
        resp = remote.post("/index/build")
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "INDEX_BUILD_LOOPBACK_ONLY"

    def test_cross_site_request_is_refused(self, idle_client):
        """A bodyless cross-origin POST is a 'simple request': no preflight, so
        it REACHES the handler and its side effect happens. Same reasoning as
        _looks_cross_site's own docstring."""
        audited: list[dict] = []

        async def record(event):
            audited.append(event)

        gate._index_build_cross_site_audit_last.clear()
        with patch.object(gate, "_audit", record):
            resp = idle_client.post("/index/build", headers={"Origin": "https://evil.example"})
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "CROSS_SITE_BLOCKED"
        assert audited == [{"event": "index_build_rejected", "reason": "cross_site", "ip": "127.0.0.1"}]

    @pytest.mark.parametrize("peer, headers", [
        ("203.0.113.8", {"Origin": "https://evil.example"}),  # DevSkim: ignore DS137138 - TEST-NET-3
        ("127.0.0.10", {"Origin": "https://evil.example", "X-Forwarded-For": "198.51.100.9"}),  # DevSkim: ignore DS162092
    ])
    def test_cross_site_refusal_is_audited_even_from_a_refused_peer(self, peer, headers):
        """The shared limiter dependency refuses cross-site before the handler,
        so a cross-site header used to hide a non-loopback or proxied caller
        from the audit log entirely: 403, no index_build_rejected line. The
        refusal is now audited before the limiter, unthrottled (owner decision:
        auditable even when not preventable). Own peer IPs keep the shared
        127.0.0.1 limiter bucket untouched."""
        client = TestClient(
            gate.app,
            base_url="http://localhost",  # DevSkim: ignore DS162092,DS137138 - test loopback host
            client=(peer, 51234),
        )
        audited: list[dict] = []

        async def record(event):
            audited.append(event)

        gate._index_build_cross_site_audit_last.clear()
        with patch.object(gate, "_audit", record), patch.object(gate, "_run_index_build") as run:
            resp = client.post("/index/build", headers=headers)
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "CROSS_SITE_BLOCKED"
        assert audited == [{"event": "index_build_rejected", "reason": "cross_site", "ip": peer}]
        run.assert_not_called()

    def test_cross_site_refusal_audit_is_throttled_per_ip(self):
        """Any page the operator visits can loop bodyless cross-site POSTs at
        the loopback port, so the refusal audit is capped like
        rate_limit_exceeded: one line per IP per window, every request still
        refused. A second IP gets its own line, and the map is separate from
        the rate_limit_exceeded one, so neither event mutes the other."""
        audited: list[dict] = []

        async def record(event):
            audited.append(event)

        gate._index_build_cross_site_audit_last.clear()
        gate._rate_limit_audit_last.clear()
        gate._rate_limit_audit_last["127.0.0.12"] = time.monotonic()  # DevSkim: ignore DS162092
        clients = [
            TestClient(
                gate.app,
                base_url="http://localhost",  # DevSkim: ignore DS162092,DS137138 - test loopback host
                client=(peer, 51234),
            )
            for peer in ("127.0.0.12", "127.0.0.13")  # DevSkim: ignore DS162092
        ]
        with patch.object(gate, "_audit", record), patch.object(gate, "_run_index_build") as run:
            codes = [c.post("/index/build", headers={"Origin": "https://evil.example"}).status_code
                     for c in (clients[0], clients[0], clients[0], clients[1])]
        assert codes == [403, 403, 403, 403]
        assert audited == [
            {"event": "index_build_rejected", "reason": "cross_site", "ip": "127.0.0.12"},
            {"event": "index_build_rejected", "reason": "cross_site", "ip": "127.0.0.13"},
        ]
        run.assert_not_called()
        gate._rate_limit_audit_last.clear()

    @pytest.mark.parametrize("origin", [
        "http://[evil",               # urlparse() itself raises  # DevSkim: ignore DS137138 - malformed Origin rejection fixture
        "http://localhost:notaport",  # DevSkim: ignore DS162092,DS137138 - lazy .port raises
        "http://localhost:99999",     # DevSkim: ignore DS162092,DS137138 - port out of range
    ])
    def test_malformed_origin_is_refused_not_a_500(self, origin):
        """A structurally malformed Origin (an unbalanced IPv6 bracket) makes
        urlparse() itself raise ValueError, not merely a lazy .hostname
        access -- attacker-controlled on this loopback-gated but
        unauthenticated route, so it must fail closed as cross-site rather
        than let the exception escape as an unhandled 500.

        The two port cases are newer surface: the same-origin check now reads
        .port, a lazy property that raises on a non-numeric or out-of-range
        value long after urlparse() returned cleanly. A 500 here would also
        skip the index_build_rejected audit line this route writes on every
        refusal, so the failure would be silent as well as wrong.

        Own TestClient on a distinct loopback IP (127.0.0.0/8, not just
        127.0.0.1 -- see _is_loopback_host's own docstring) rather than
        idle_client: the rate limiter is keyed per-IP, and idle_client's
        fixed (127.0.0.1, 51234) is shared by every other test in this
        class, so an extra call on that same address can starve a later
        test's budget in a full-suite run.
        """
        client = TestClient(
            gate.app,
            base_url="http://localhost",  # DevSkim: ignore DS162092,DS137138 - test loopback host
            client=("127.0.0.2", 51234),  # DevSkim: ignore DS162092,DS137138
        )
        resp = client.post("/index/build", headers={"Origin": origin})
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "CROSS_SITE_BLOCKED"

    def test_the_limiter_exemption_reaches_status_only(self):
        """Scope guard for the /index/status exemption.

        Structural rather than a live 429 on purpose: this file does not patch
        gate.cfg, so gate._audit resolves the real config.yaml audit path and
        driving a genuine 429 would append rate_limit_exceeded lines to the
        repo's own audit.jsonl. /index/build is a state-changing route with a
        bounded caller set and keeps its limiter; only the read-only progress
        counter loses one.
        """
        routes = {
            (r.path, m): r
            for r in gate.app.routes
            if isinstance(r, APIRoute)
            for m in (r.methods or set())
        }
        build = gate._dependant_call_names(routes[("/index/build", "POST")].dependant)
        status = gate._dependant_call_names(routes[("/index/status", "GET")].dependant)
        # /index/build's dependency audits a cross-site refusal, then awaits
        # _enforce_rate_limit itself (a call, not a nested Depends).
        assert "_enforce_index_build_rate_limit" in build
        assert not {"_enforce_rate_limit", "_enforce_index_build_rate_limit"} & status

    def test_index_build_dependency_still_enforces_the_limiter(self):
        """The wrapper must keep /index/build rate-limited, not just audit.
        _audit is patched so the 429 writes nothing to the repo's audit.jsonl."""
        client = TestClient(
            gate.app,
            base_url="http://localhost",  # DevSkim: ignore DS162092,DS137138 - test loopback host
            client=("127.0.0.11", 51234),  # DevSkim: ignore DS162092,DS137138
        )

        async def spent(_ip):
            return False

        async def record(_event):
            return None

        with (
            patch.object(gate, "_check_rate_limit_async", spent),
            patch.object(gate, "_audit", record),
            patch.object(gate, "_run_index_build") as run,
        ):
            resp = client.post("/index/build")
        assert resp.status_code == 429
        assert resp.json()["detail"]["code"] == "RATE_LIMIT"
        run.assert_not_called()

    def test_second_concurrent_build_is_refused_with_409(self, idle_client):
        """Two builds would write the same ChromaDB collection and the same
        bm25.json, so the loser corrupts the winner."""
        gate._index_build["state"] = "running"
        resp = idle_client.post("/index/build")
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "INDEX_BUILD_IN_PROGRESS"

    def test_start_marks_running_and_spawns_a_worker(self, idle_client):
        """Patch the WORKER, never threading.Thread.

        gate.threading is the real threading module, so patching Thread on it
        replaces it process-wide -- including for pytest's own machinery, which
        deadlocks the run rather than failing it. The route resolves
        _run_index_build from the module namespace when it builds the thread,
        so patching that name is both sufficient and contained.
        """
        ran = threading.Event()
        with patch.object(gate, "_run_index_build", side_effect=ran.set):
            resp = idle_client.post("/index/build")
            assert resp.status_code == 200
            assert resp.json()["state"] == "running"
            # Real daemon thread, so wait for it rather than assuming it ran.
            assert ran.wait(timeout=5), "the worker thread never started"


class TestIndexBuildCredentialGate:
    """Once CYCLAW_API_KEY is set, /index/build also needs require_api_key's
    credentials (#1528 review): a proxy that strips every forwarding header
    looks like a local caller, so only a credential closes that path. With the
    key unset (first run) the loopback/same-origin gate alone still applies.

    Own loopback IP: these requests must not spend idle_client's shared
    127.0.0.1 budget (see test_status_survives_more_than_the_per_ip_budget).
    """

    KEY = "index-build-test-key"

    @pytest.fixture
    def client(self, idle_client):
        return TestClient(
            gate.app,
            base_url="http://localhost",  # DevSkim: ignore DS162092,DS137138 - test loopback host
            client=("127.0.0.10", 51234),  # DevSkim: ignore DS162092,DS137138
        )

    def test_key_set_and_no_credential_is_refused(self, client, monkeypatch):
        monkeypatch.setenv("CYCLAW_API_KEY", self.KEY)
        with patch.object(gate, "_run_index_build") as run:
            resp = client.post("/index/build")
        assert resp.status_code == 401
        assert resp.json()["detail"]["code"] == "INDEX_BUILD_AUTH_REQUIRED"
        assert gate._index_build["state"] == "idle"
        run.assert_not_called()

    def test_key_set_and_wrong_bearer_is_refused(self, client, monkeypatch):
        monkeypatch.setenv("CYCLAW_API_KEY", self.KEY)
        with patch.object(gate, "_run_index_build") as run:
            resp = client.post("/index/build", headers={"Authorization": "Bearer not-the-key"})
        assert resp.status_code == 401
        run.assert_not_called()

    def test_credential_check_runs_off_the_event_loop(self, client, monkeypatch):
        # An admin-session cookie makes require_api_key hit the auth DB; that
        # must not block the event loop (every Depends route already threads it).
        monkeypatch.setenv("CYCLAW_API_KEY", self.KEY)
        on_loop = []
        real = gate.require_api_key

        def spy(*args):
            try:
                asyncio.get_running_loop()
                on_loop.append(True)
            except RuntimeError:
                on_loop.append(False)
            return real(*args)

        with patch.object(gate, "require_api_key", spy), patch.object(gate, "_run_index_build"):
            client.post("/index/build", headers={"Authorization": "Bearer not-the-key"})
        assert on_loop == [False]

    def test_key_set_and_bearer_key_starts_a_build(self, client, monkeypatch):
        monkeypatch.setenv("CYCLAW_API_KEY", self.KEY)
        ran = threading.Event()
        with patch.object(gate, "_run_index_build", side_effect=ran.set):
            resp = client.post("/index/build", headers={"Authorization": f"Bearer {self.KEY}"})
            assert resp.status_code == 200
            assert ran.wait(timeout=5), "the worker thread never started"

    def test_console_cookie_needs_its_csrf_header(self, client, monkeypatch):
        """The console's own path: the HttpOnly cookie plus X-CyClaw-Console-CSRF.
        A cookie without the header is a 403, never a fall-through."""
        from utils import console_session

        monkeypatch.setenv("CYCLAW_API_KEY", self.KEY)
        minted = console_session.mint(self.KEY, 600, audience="http://localhost")
        client.cookies.set(console_session.COOKIE_NAME, minted.token)
        with patch.object(gate, "_run_index_build") as run:
            resp = client.post("/index/build")
        assert resp.status_code == 403
        run.assert_not_called()

        ran = threading.Event()
        with patch.object(gate, "_run_index_build", side_effect=ran.set):
            resp = client.post("/index/build", headers={console_session.CSRF_HEADER: minted.csrf})
            assert resp.status_code == 200
            assert ran.wait(timeout=5), "the worker thread never started"

    def test_key_unset_keeps_the_first_run_gate(self, client, monkeypatch):
        monkeypatch.delenv("CYCLAW_API_KEY", raising=False)
        ran = threading.Event()
        with patch.object(gate, "_run_index_build", side_effect=ran.set):
            resp = client.post("/index/build")
            assert resp.status_code == 200
            assert ran.wait(timeout=5), "the worker thread never started"


class TestIndexBuildWorker:
    """gate._run_index_build is the body the thread runs; call it directly."""

    def test_success_hot_inits_retrieval_and_reports_done(self, idle_client):
        """The point of the whole feature: after a build the process must serve
        the new index WITHOUT a restart, because /query resolves compiled_graph
        at call time rather than at import."""
        saved = gate.compiled_graph
        saved_retriever = gate.retriever
        try:
            def _fake_init(*, boot=False):
                gate.compiled_graph = object()  # stand-in for a live graph
                return True

            with patch("retrieval.indexer.build_index") as mock_build, \
                 patch.object(gate, "_init_retrieval", side_effect=_fake_init) as mock_init:
                gate._run_index_build()

            mock_build.assert_called_once()
            mock_init.assert_called_once()
            assert gate._index_build["state"] == "done"
            assert gate._index_build["error"] is None
        finally:
            gate.compiled_graph = saved
            gate.retriever = saved_retriever

    def test_build_that_produces_no_index_is_an_error_not_a_success(self, idle_client):
        """build_index returning None is not proof of success -- it always
        returns None. The new graph must load even if an old one is serving."""
        saved = gate.compiled_graph
        saved_retriever = gate.retriever
        try:
            gate.compiled_graph = object()
            with patch("retrieval.indexer.build_index"), \
                 patch.object(gate, "_init_retrieval", return_value=False):
                gate._run_index_build()
            assert gate._index_build["state"] == "error"
            assert "new index could not be opened" in gate._index_build["error"].lower()
        finally:
            gate.compiled_graph = saved
            gate.retriever = saved_retriever

    def test_failure_never_raises_and_is_reported(self, idle_client):
        """Runs on a daemon thread with no caller to catch it, so an escaping
        exception would kill the worker silently and leave state stuck on
        'running' forever -- the console would spin indefinitely."""
        with patch("retrieval.indexer.build_index", side_effect=RuntimeError("indexer blew up")), \
             patch.object(gate, "_init_retrieval"):
            gate._run_index_build()  # must not raise
        assert gate._index_build["state"] == "error"
        assert gate._index_build["error"]
        assert gate._index_build["finished_at"] is not None, "elapsed would tick forever"

    def test_failure_message_redacts_credentials(self, idle_client, monkeypatch):
        """The error string reaches a browser via /index/status, so it goes
        through _sanitize_error -- the same helper /query's 500 path uses.

        Note what that helper does and does not do: it redacts secret-shaped
        content and any live credential env var, NOT filesystem paths. This
        asserts the contract that exists rather than one it never had.
        """
        monkeypatch.setenv("CYCLAW_API_KEY", "super-secret-key-value")
        with patch("retrieval.indexer.build_index",
                   side_effect=RuntimeError("auth failed for super-secret-key-value")), \
             patch.object(gate, "_init_retrieval"):
            gate._run_index_build()
        assert gate._index_build["state"] == "error"
        assert "super-secret-key-value" not in gate._index_build["error"]
        assert "[REDACTED_SECRET]" in gate._index_build["error"]

    def test_progress_handler_is_removed_even_on_failure(self, idle_client):
        """A leaked handler would keep firing on every later indexer log line
        and slowly accumulate one handler per failed build."""
        idx_logger = logging.getLogger("retrieval.indexer")
        before = len(idx_logger.handlers)
        with patch("retrieval.indexer.build_index", side_effect=RuntimeError("boom")), \
             patch.object(gate, "_init_retrieval"):
            gate._run_index_build()
        assert len(idx_logger.handlers) == before

    def test_hot_init_keeps_old_graph_until_new_graph_is_ready(self, idle_client):
        """_init_retrieval must build into locals and swap globals only at the
        end, so an in-flight /query during a hot rebuild does not see a
        transient 503 INDEX_NOT_FOUND."""
        saved_graph = gate.compiled_graph
        saved_retriever = gate.retriever
        old_graph = object()
        new_graph = object()
        gate.compiled_graph = old_graph
        gate.retriever = object()
        barrier = threading.Event()

        def _slow_build(*, retriever, **kwargs):
            # While the new graph is being built, the old graph must still be live
            assert gate.compiled_graph is old_graph
            barrier.set()
            return new_graph

        try:
            with patch("retrieval.indexer.build_index"), \
                 patch.object(gate, "HybridRetriever") as mock_retriever_cls, \
                 patch.object(gate, "build_graph", side_effect=_slow_build):
                mock_retriever_cls.return_value.close = lambda: None
                gate._init_retrieval()
            assert barrier.wait(timeout=5), "build_graph was not called"
            assert gate.compiled_graph is new_graph
        finally:
            gate.compiled_graph = saved_graph
            gate.retriever = saved_retriever

    def test_hot_init_keeps_serving_if_new_reader_cannot_open(self, idle_client, monkeypatch):
        old_graph, old_reader = object(), object()
        monkeypatch.setattr(gate, "compiled_graph", old_graph)
        monkeypatch.setattr(gate, "retriever", old_reader)
        with patch.object(gate, "HybridRetriever", side_effect=gate.IndexNotFoundError("missing generation")):
            assert not gate._init_retrieval()
        assert gate.compiled_graph is old_graph
        assert gate.retriever is old_reader

    def test_hot_init_releases_old_reader_only_after_worker_finishes(self, idle_client, test_config):
        """An executor can hold the old graph even after the HTTP request times out."""
        import gc
        import json
        from pathlib import Path
        from unittest.mock import Mock

        from retrieval.hybrid_search import HybridRetriever

        cfg, path = test_config
        manifest = Path(cfg["indexing"]["bm25_path"])
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({
            "chunks": ["old"], "tokenized_corpus": [["old"]], "metadata": [{}],
        }), encoding="utf-8")
        backend = Mock(spec=["close"])
        saved = gate.retriever, gate.compiled_graph
        try:
            with patch("retrieval.hybrid_search.get_vector_reader", return_value=backend):
                gate.retriever = HybridRetriever(path)
            # The graph's retrieve node keeps a bound method or partial alive.
            gate.compiled_graph = gate.retriever.hybrid_search
            worker = gate.compiled_graph
            with patch.object(gate, "HybridRetriever"), patch.object(gate, "build_graph"):
                assert gate._init_retrieval()
            backend.close.assert_not_called()
            del worker
            gc.collect()
            backend.close.assert_called_once()
        finally:
            gate.retriever, gate.compiled_graph = saved


class TestIndexProgressHandler:
    """Progress is read from the indexer's own log records.

    build_index takes no callback, so there is nothing to subscribe to. The
    handler matches on record.msg -- the FORMAT STRING, not the rendered text
    -- so it needs no string parsing and survives a wording change that keeps
    the same literal.
    """

    def test_reads_counts_from_the_indexer_progress_record(self):
        gate._index_build.update({"chunks_done": 0, "chunks_total": 0})
        handler = gate._IndexProgressHandler()
        handler.emit(logging.LogRecord(
            "retrieval.indexer", logging.INFO, __file__, 1,
            "Indexed %d/%d chunks", (50, 200), None,
        ))
        assert (gate._index_build["chunks_done"], gate._index_build["chunks_total"]) == (50, 200)

    def test_ignores_unrelated_records(self):
        gate._index_build.update({"chunks_done": 7, "chunks_total": 9})
        handler = gate._IndexProgressHandler()
        handler.emit(logging.LogRecord(
            "retrieval.indexer", logging.INFO, __file__, 1,
            "Done. Semantic backend: %s, BM25: %s", ("chroma", "x.json"), None,
        ))
        assert (gate._index_build["chunks_done"], gate._index_build["chunks_total"]) == (7, 9)

    def test_a_malformed_record_does_not_break_the_build(self):
        """Progress is best-effort: the handler runs inside the indexer's own
        logging call, so raising here would abort a working build."""
        gate._index_build.update({"chunks_done": 7, "chunks_total": 9})
        handler = gate._IndexProgressHandler()
        # The second and third shapes parse a first value and then fail on the
        # second: neither field may move, or the console shows a wrong percentage.
        for args in (("not-a-number",), (3,), (3, "not-a-number")):
            handler.emit(logging.LogRecord(
                "retrieval.indexer", logging.INFO, __file__, 1,
                "Indexed %d/%d chunks", args, None,
            ))  # must not raise
            assert (gate._index_build["chunks_done"], gate._index_build["chunks_total"]) == (7, 9)
