"""Decision 0041 A1-A7: the guarded `kubectl logs` stream seam and the continuous orders
collector's supervision, over fake processes behind the real `Kubectl` guard chain. No cluster,
no real process: an injected runner answers `get pods`, an injected streamer starts fakes."""

from __future__ import annotations

import io
import json
import queue
import subprocess
import threading
from datetime import UTC, datetime, timedelta

import pytest

from safeops.cluster import GuardError, Kubectl, Phase, load_cluster_config
from safeops.experiment.qualification import collector as M
from safeops.experiment.qualification import continuity as C
from safeops.experiment.qualification.inspect import InspectionUnavailable

T = datetime(2026, 12, 5, 20, 0, 0, tzinfo=UTC)
NB = T + timedelta(milliseconds=400)
INJ, FIRED, CUT = (T + timedelta(seconds=s) for s in (50, 82, 94))
POOL = json.dumps({"level": "error", "msg": "database connection pool exhausted"})
TRACE = "Traceback (most recent call last):"


def line(s: float, text: str) -> bytes:
    return f"{(T + timedelta(seconds=s)).strftime('%Y-%m-%dT%H:%M:%S.%f')}000Z {text}\n".encode()


def lines(*items) -> bytes:
    return b"".join(line(s, t) for s, t in items)


# --- fakes ----------------------------------------------------------------------------------------


class Pipe:
    """A blocking stdout: read1 waits for fed bytes; end() is EOF."""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self.pending = b""
        self.closed = False

    def feed(self, data: bytes) -> None:
        self.q.put(data)

    def end(self) -> None:
        self.q.put(None)

    def read1(self, n: int) -> bytes:
        while not self.pending:
            item = self.q.get()
            if item is None:
                self.q.put(None)
                return b""
            self.pending = item
        out, self.pending = self.pending[:n], self.pending[n:]
        return out

    def close(self) -> None:
        self.closed = True
        self.end()


class Proc:
    def __init__(self, args, data: bytes = b"", *, live: bool = False, code: int = 0, err=b""):
        self.args = args
        self.stdout = Pipe()
        self.stderr = io.BytesIO(err)
        self.code = code
        self.returncode = None
        self.terminated = False
        self.done = threading.Event()
        if data:
            self.stdout.feed(data)
        if not live:
            self.finish(code)

    def finish(self, code: int = 0) -> None:
        """The child exits: like a real process, both of its pipes reach end of file."""
        self.code = code
        self.returncode = code
        self.stdout.end()
        if isinstance(self.stderr, Pipe):
            self.stderr.end()
        self.done.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.finish(-15)

    kill = terminate


def pod(name, uid, cid, restarts=0, previous=None, running=True):
    status = {"name": "orders", "restartCount": restarts, "containerID": cid,
              "state": {"running": {}} if running else {"waiting": {}}}  # fmt: skip
    if previous:
        status["lastState"] = {"terminated": {"containerID": previous}}
    return {"metadata": {"name": name, "uid": uid}, "status": {"containerStatuses": [status]}}


class Cluster:
    """The reader's `get pods` answers (a queue of topologies, the last repeated) and the stream
    starts, each a scripted Proc."""

    def __init__(self, topologies, script):
        self.topologies = list(topologies)
        self.script = script
        self.procs: list[Proc] = []
        self.gets = 0

    def run(self, args, **kw):
        self.gets += 1
        items = self.topologies.pop(0) if len(self.topologies) > 1 else self.topologies[0]
        return subprocess.CompletedProcess(args, 0, json.dumps({"items": items}), "")

    def stream(self, args, **kw):
        proc = self.script(args, self)
        self.procs.append(proc)
        return proc


def kubectl(tmp_path, cluster) -> Kubectl:
    return Kubectl(
        load_cluster_config(), Phase.READER, runner=cluster.run,
        kubeconfig=tmp_path / "reader.kubeconfig", verify_identity=False, streamer=cluster.stream,
    )  # fmt: skip


class HostClock:
    """The harness host clock: just after not_before while the collector starts, past the
    decision cutoff once it finalizes (finalize() below moves it)."""

    def __init__(self) -> None:
        self.t = NB + timedelta(milliseconds=100)

    def __call__(self) -> datetime:
        return self.t


def collector(tmp_path, cluster, **kw) -> M.OrdersCollector:
    kw.setdefault("clock", HostClock())
    kw.setdefault("drain_bound_s", 2.0)
    kw.setdefault("audit_timeout_s", 5.0)
    kw.setdefault("grace_s", 1.0)
    return M.OrdersCollector(kubectl(tmp_path, cluster), "testbed", NB, **kw)


def finalize(c, fault="network-latency", endpoints=1):
    if isinstance(c.clock, HostClock):
        c.clock.t = CUT + timedelta(seconds=1)
    return c.finalize(
        fault_id=fault, decision_read_time=CUT, injected_at=INJ, fired_at=FIRED,
        postgres_ready_endpoints=endpoints, gateway_timeout_lines=40, gateway_complete=False,
    )  # fmt: skip


def follows(args) -> bool:
    return "-f" in args


A = [pod("orders-a", "ua", "cid-a")]


def simple(follow: bytes, audit: bytes, *, live=True):
    def script(args, cluster):
        if follows(args):
            return Proc(args, follow, live=live)
        return Proc(args, audit)

    return script


# --- the guarded seam -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ("get", "pods", "-w"),
        ("wait", "--for=condition=Ready", "pod/x"),
        ("exec", "x", "--", "sh"),
        ("attach", "x"),
        ("port-forward", "x", "8080"),
        ("proxy",),
        ("delete", "pod", "x"),
        ("apply", "-f", "x"),
        ("patch", "deployment", "x"),
        ("rollout", "status", "deployment/x"),
        (),
    ],
)
def test_only_logs_may_stream(tmp_path, args):
    started = []
    k = Kubectl(load_cluster_config(), Phase.READER, kubeconfig=tmp_path / "k",
                verify_identity=False, streamer=lambda a, **kw: started.append(a))  # fmt: skip
    with pytest.raises(GuardError):
        k.stream_logs(*args)
    assert started == []


@pytest.mark.parametrize(
    "flag", ["--context=other", "--kubeconfig=/x", "--as=admin", "--token=t", "--server=s", "--raw"]
)
def test_a_stream_can_t_override_the_identity(tmp_path, flag):
    started = []
    k = Kubectl(load_cluster_config(), Phase.READER, kubeconfig=tmp_path / "k",
                verify_identity=False, streamer=lambda a, **kw: started.append(a))  # fmt: skip
    with pytest.raises(GuardError):
        k.stream_logs("logs", "-f", flag, "orders-a")
    assert started == []


def test_the_executor_can_t_stream(tmp_path):
    from safeops.cluster import ClusterConfig  # noqa: F401 - the phase alone refuses

    k = Kubectl(load_cluster_config(), Phase.EXECUTOR, kubeconfig=tmp_path / "e.kubeconfig",
                verify_identity=False, streamer=lambda a, **kw: pytest.fail("started"))  # fmt: skip
    with pytest.raises(GuardError):
        k.stream_logs("logs", "-f", "orders-a")


def test_identity_is_verified_before_any_stream_starts(tmp_path):
    cfg = load_cluster_config()
    kc = tmp_path / "reader.kubeconfig"
    kc.write_text(
        f"contexts: [{{name: {cfg.kube_context}, context: {{cluster: c}}}}]\n"
        "clusters: [{name: c, cluster: {server: 'https://127.0.0.1:6443'}}]\n"
    )
    order = []

    def runner(args, **kw):
        order.append(args[0])
        return subprocess.CompletedProcess(args, 0, "0.0.0.0:1\n", "")  # another server

    k = Kubectl(cfg, Phase.READER, runner=runner, kubeconfig=kc,
                streamer=lambda a, **kw: order.append("stream"))  # fmt: skip
    with pytest.raises(GuardError):
        k.stream_logs("logs", "-f", "orders-a")
    assert order == ["docker"]  # the identity check ran first and refused: no stream started


def test_the_stream_uses_the_explicit_kubeconfig_context_and_binary_pipes(tmp_path):
    seen = {}

    def streamer(args, **kw):
        seen.update(args=args, **kw)
        return "p"

    cfg = load_cluster_config()
    k = Kubectl(cfg, Phase.READER, kubeconfig=tmp_path / "k", verify_identity=False,
                streamer=streamer)  # fmt: skip
    k.stream_logs("logs", "-f", "orders-a")
    assert seen["args"][:5] == ["kubectl", "--kubeconfig", str(tmp_path / "k"), "--context",
                                cfg.kube_context]  # fmt: skip
    assert seen["stdout"] is subprocess.PIPE and seen["stdin"] is subprocess.DEVNULL
    assert "text" not in seen and "universal_newlines" not in seen  # raw bytes


# --- startup (A2) ---------------------------------------------------------------------------------


def test_followers_start_from_not_before_for_every_orders_container(tmp_path):
    cl = Cluster([[pod("orders-a", "ua", "a"), pod("orders-b", "ub", "b")]], simple(b"", b""))
    c = collector(tmp_path, cl)
    c.start()
    fl = [p.args for p in cl.procs]
    assert len(fl) == 2 and all(follows(a) and "--timestamps" in a for a in fl)
    assert all("--since-time=2026-12-05T20:00:00Z" in a for a in fl)  # not_before, floored
    assert {a[a.index("-c") + 1] for a in fl} == {"orders"}
    c.close()


def test_records_logged_before_attach_are_recovered_through_since_time(tmp_path):
    early = lines((0.5, TRACE))  # after not_before, before the follower attached
    cl = Cluster([A], simple(early + lines((60, TRACE)), early + lines((60, TRACE))))
    c = collector(tmp_path, cl)
    c.start()
    e = finalize(c)
    assert e.complete and e.instances[0].follower_records == 2


def test_a_follower_that_fails_at_start_stops_before_any_workload(tmp_path):
    cl = Cluster([A], lambda args, c: Proc(args, code=1, err=b"error: forbidden\n"))
    c = collector(tmp_path, cl)
    with pytest.raises(InspectionUnavailable, match="exited"):
        c.start()
    assert c.closed


def test_a_container_that_isn_t_running_can_t_be_followed(tmp_path):
    cl = Cluster([[pod("orders-a", "ua", None, running=False)]], simple(b"", b""))
    with pytest.raises(InspectionUnavailable, match="running"):
        collector(tmp_path, cl).start()
    assert cl.procs == []


def test_an_unreadable_topology_is_an_evidence_read_stop(tmp_path):
    def broken(args, **kw):
        return subprocess.CompletedProcess(args, 1, "", "error: the server is unavailable")

    k = Kubectl(
        load_cluster_config(), Phase.READER, runner=broken, kubeconfig=tmp_path / "k",
        verify_identity=False, streamer=lambda a, **kw: pytest.fail("streamed"),
    )  # fmt: skip
    with pytest.raises(InspectionUnavailable, match="unreadable"):
        M.OrdersCollector(k, "testbed", NB).start()


# --- finalization: the whole-interval audit and the drain (A4, A5) --------------------------------


def test_a_quiet_stream_finalizes_complete_with_no_drain(tmp_path):
    cl = Cluster([A], simple(b"", b""))
    c = collector(tmp_path, cl)
    c.start()
    e = finalize(c)
    assert e.complete and e.drain_result == "not_needed" and e.delayed
    assert all(p.returncode is not None for p in cl.procs)  # nothing left running


def test_in_flight_records_are_drained_from_the_same_follower_not_called_a_gap(tmp_path):
    early, late = lines((51, TRACE), (60, POOL)), lines((93.9, TRACE))
    follower = {}

    def script(args, cluster):
        if follows(args):
            follower["p"] = Proc(args, early, live=True)
            return follower["p"]
        threading.Timer(0.2, lambda: follower["p"].stdout.feed(late)).start()
        return Proc(args, early + late)

    cl = Cluster([A], script)
    c = collector(tmp_path, cl)
    c.start()
    e = finalize(c)
    assert e.drain_result == "completed" and e.complete and not e.instances[0].gap
    assert (
        e.instances[0].newest_follower_ts_after_drain
        > e.instances[0].newest_follower_ts_before_drain
    )


def test_a_stalled_follower_expires_the_drain_and_stops(tmp_path):
    early = lines((51, TRACE))
    cl = Cluster([A], simple(early, early + lines((93, TRACE))))  # alive, never delivers it
    c = collector(tmp_path, cl, drain_bound_s=0.3)
    c.start()
    e = finalize(c)
    assert e.drain_result == "expired" and not e.complete
    assert C.DRAIN_EXPIRED in e.incomplete_reasons and e.drain_bound_s == 0.3
    assert not e.delayed and not e.unavailable


def test_a_skipped_middle_chunk_is_detected_and_never_merged(tmp_path):
    retained = lines((51, TRACE), (60, POOL), (90, TRACE))
    captured = lines((51, TRACE), (90, TRACE))
    cl = Cluster([A], simple(captured, retained))
    c = collector(tmp_path, cl, drain_bound_s=0.3)
    c.start()
    e = finalize(c)
    assert not e.complete and e.instances[0].missing_records == 1
    assert e.failures.whole_interval_count == 0  # the skipped failure isn't evidence


def test_a_follower_that_ended_with_a_record_missing_stops_without_waiting(tmp_path):
    retained = lines((51, TRACE), (93, TRACE))
    cl = Cluster([A], simple(lines((51, TRACE)), retained, live=False))
    c = collector(tmp_path, cl, drain_bound_s=60.0, max_reattach=0)
    c.start()
    e = finalize(c)
    assert e.drain_result == "ended" and not e.complete


def test_retained_history_shorter_than_the_capture_stops(tmp_path):
    captured = lines((51, TRACE), (60, TRACE))
    cl = Cluster([A], simple(captured, lines((60, TRACE))))  # the kubelet rotated 51 away
    c = collector(tmp_path, cl)
    c.start()
    e = finalize(c)
    assert not e.instances[0].retention_covers and not e.complete


def test_records_already_consumed_survive_a_later_rotation_if_retention_still_covers(tmp_path):
    captured = lines((51, TRACE), (60, POOL))
    cl = Cluster([A], simple(captured, captured))
    c = collector(tmp_path, cl)
    c.start()
    e = finalize(c)
    assert e.complete and e.failures.pre_alert_count == 1


# --- byte bounds, counted on raw bytes ------------------------------------------------------------


def test_exactly_the_bound_is_allowed_and_bound_plus_one_is_a_hit(tmp_path):
    rec = line(60, "é" * 10)  # multibyte: the bound counts bytes, never characters
    for extra, hit in ((b"", False), (b"x", True)):
        cl = Cluster([A], simple(rec + extra, rec))
        c = collector(tmp_path, cl, bound=len(rec))
        c.start()
        e = finalize(c)
        assert e.instances[0].follower_bound_hit is hit and e.complete is (not hit)
        assert e.instances[0].follower_bytes == len(rec) + len(extra)


def test_a_retained_read_over_the_bound_stops(tmp_path):
    rec = line(60, TRACE)
    cl = Cluster([A], simple(rec, rec + rec))
    c = collector(tmp_path, cl, bound=len(rec) + 5)
    c.start()
    e = finalize(c)
    assert e.instances[0].audit_bound_hit and not e.complete


def test_a_retained_read_that_fails_stops(tmp_path):
    def script(args, cluster):
        if follows(args):
            return Proc(args, live=True)
        return Proc(args, code=1, err=b"Error from server: boom\n")

    c = collector(tmp_path, Cluster([A], script))
    c.start()
    e = finalize(c)
    assert not e.complete and "boom" in (e.instances[0].audit_error or "")


# --- restarts and replacement (A6), detected without any polling loop -----------------------------


def test_a_restart_is_reattached_and_both_instances_are_audited(tmp_path):
    old, new = lines((51, TRACE), (55, POOL)), lines((70, TRACE))
    first = {}

    def script(args, cluster):
        if follows(args):
            if "p" not in first:
                first["p"] = Proc(args, old, live=True)
                return first["p"]
            return Proc(args, new, live=True)  # the re-attached follower: the new instance
        return Proc(args, old if "--previous" in args else new)

    restarted = [pod("orders-a", "ua", "cid-b", restarts=1, previous="cid-a")]
    cl = Cluster([A, restarted], script)
    c = collector(tmp_path, cl)
    c.start()
    first["p"].finish(0)  # the container exited: the follower reached end of stream
    for _ in range(100):
        if c.reattachments:
            break
        threading.Event().wait(0.02)
    e = finalize(c)
    kinds = sorted((i.instance, i.transition, i.audit_previous) for i in e.instances)
    assert kinds == [("current", "restart", False), ("previous", "restart", True)]
    assert e.reattachments == 1 and e.topology_changed and e.complete
    assert e.failures.pre_alert_count == 1


def test_a_restart_whose_new_instance_was_never_followed_stops_if_it_logged(tmp_path):
    old = lines((51, TRACE))

    def script(args, cluster):
        if follows(args):
            return Proc(args, old, live=True)
        return Proc(args, old if "--previous" in args else lines((70, TRACE)))

    restarted = [pod("orders-a", "ua", "cid-b", restarts=1, previous="cid-a")]
    c = collector(tmp_path, Cluster([A, restarted], script), drain_bound_s=0.2)
    c.start()
    e = finalize(c)
    assert not e.complete and any(i.missing_records for i in e.instances)


def test_more_than_one_restart_leaves_the_followed_instance_unreadable(tmp_path):
    twice = [pod("orders-a", "ua", "cid-c", restarts=2, previous="cid-b")]
    c = collector(tmp_path, Cluster([A, twice], simple(b"", b"")))
    c.start()
    e = finalize(c)
    prev = next(i for i in e.instances if i.instance == "previous")
    assert not prev.audit_performed and not e.complete


def test_a_replaced_pod_with_a_gone_log_stops(tmp_path):
    replaced = [pod("orders-z", "uz", "cid-z")]
    c = collector(tmp_path, Cluster([A, replaced], simple(lines((51, TRACE)), b"")))
    c.start()
    e = finalize(c)
    assert {i.transition for i in e.instances} == {"pod_gone", "new_pod"} and not e.complete


def test_an_added_pod_never_followed_is_incomplete_even_when_quiet(tmp_path):
    """2026-12-06 clarification: an empty retained log is no proof of continuous coverage."""
    grown = [*A, pod("orders-b", "ub", "cid-b")]
    rec = lines((51, TRACE))

    def script(args, cluster):
        if follows(args):
            return Proc(args, rec, live=True)
        return Proc(args, rec if "orders-a" in args else b"")

    c = collector(tmp_path, Cluster([A, grown], script))
    c.start()
    e = finalize(c)
    added = next(i for i in e.instances if i.pod == "orders-b")
    assert added.transition == "new_pod" and added.attachments == 0
    assert added.retained_records == 0 and not added.complete
    assert e.topology_changed and not e.complete
    assert f"orders-b/current: {C.NO_FOLLOWER}" in e.incomplete_reasons


def test_a_quiet_restarted_container_never_followed_is_incomplete(tmp_path):
    restarted = [pod("orders-a", "ua", "cid-b", restarts=1, previous="cid-a")]
    # the follower stays attached to cid-a's stream (no end of stream, so no re-attach)
    c = collector(tmp_path, Cluster([A, restarted], simple(b"", b"")))
    c.start()
    e = finalize(c)
    current = next(i for i in e.instances if i.instance == "current")
    assert current.container_id == "cid-b" and current.attachments == 0
    assert current.retained_records == 0 and not current.complete and not e.complete


def test_a_quiet_restarted_container_that_was_followed_is_complete(tmp_path):
    first = {}

    def script(args, cluster):
        if follows(args):
            if "p" not in first:
                first["p"] = Proc(args, b"", live=True)
                return first["p"]
            return Proc(args, b"", live=True)  # re-attached to cid-b: quiet but followed
        return Proc(args, b"")

    restarted = [pod("orders-a", "ua", "cid-b", restarts=1, previous="cid-a")]
    c = collector(tmp_path, Cluster([A, restarted], script))
    c.start()
    first["p"].finish(0)
    for _ in range(100):
        if c.reattachments:
            break
        threading.Event().wait(0.02)
    e = finalize(c)
    assert all(i.attachments >= 1 for i in e.instances) and e.complete


# --- stderr is drained continuously and kept bounded --------------------------------------------


def test_a_flood_of_stderr_never_blocks_the_follower_and_only_a_tail_is_kept(tmp_path):
    procs = {}

    def script(args, cluster):
        if follows(args):
            p = Proc(args, lines((51, TRACE)), live=True)
            p.stderr = Pipe()
            procs["f"] = p
            return p
        return Proc(args, lines((51, TRACE), (60, TRACE)))

    c = collector(tmp_path, Cluster([A], script))
    c.start()
    f = procs["f"]
    for _ in range(200):  # 2 MB of stderr while stdout keeps flowing
        f.stderr.feed(b"w" * 10_239 + b"\n")
    f.stderr.feed(b"error: the last line\n")
    f.stdout.feed(lines((60, TRACE)))
    stream = c.attachments[0].stream
    for _ in range(200):
        if stream.err_bytes >= 200 * 10_240:
            break
        threading.Event().wait(0.01)
    assert stream.err_bytes > 2_000_000 and len(stream.err) <= M.MAX_STDERR
    assert stream.bytes < 1_000  # stderr is never counted against the stdout bound
    e = finalize(c)
    assert e.complete and e.instances[0].follower_records == 2
    assert not stream.err_thread.is_alive() and not stream.thread.is_alive()


def test_a_follower_error_reads_its_kept_stderr_tail(tmp_path):
    def script(args, cluster):
        if follows(args):
            return Proc(args, b"", code=1, err=b"x" * 50_000 + b"\nerror: forbidden\n")
        return Proc(args, b"")

    c = collector(tmp_path, Cluster([A], script))
    with pytest.raises(InspectionUnavailable, match="exited"):
        c.start()
    stream = c.attachments[0].stream
    stream.thread.join(2)
    assert stream.error() == "error: forbidden" and len(stream.err) <= M.MAX_STDERR


# --- finalize once, and teardown on every path ----------------------------------------------------


def test_finalize_runs_exactly_once(tmp_path):
    c = collector(tmp_path, Cluster([A], simple(b"", b"")))
    c.start()
    finalize(c)
    with pytest.raises(RuntimeError, match="once"):
        finalize(c)


def test_close_terminates_and_reaps_every_follower_and_closes_its_pipes(tmp_path):
    cl = Cluster([[pod("orders-a", "ua", "a"), pod("orders-b", "ub", "b")]], simple(b"", b""))
    c = collector(tmp_path, cl)
    c.start()
    c.close()
    assert all(p.terminated and p.returncode is not None and p.stdout.closed for p in cl.procs)
    assert all(not a.stream.thread.is_alive() for a in c.attachments)
    c.close()  # idempotent


def test_no_follower_survives_an_interruption(tmp_path):
    cl = Cluster([A], simple(b"", b""))
    c = collector(tmp_path, cl)
    with pytest.raises(KeyboardInterrupt):
        try:
            c.start()
            raise KeyboardInterrupt
        finally:
            c.close()
    assert all(p.returncode is not None for p in cl.procs)


def test_qualification_code_never_starts_a_process_itself():
    """Every kubectl the collector runs goes through safeops.cluster.Kubectl (0041 A1)."""
    from pathlib import Path

    root = Path(M.__file__).parent
    for name in ("collector.py", "continuity.py"):
        source = (root / name).read_text()
        assert "subprocess" not in source and "Popen" not in source, name
    for path in root.glob("*.py"):
        assert "Popen" not in path.read_text(), path.name
