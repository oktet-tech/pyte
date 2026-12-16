# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""TRex ASTF (stateful) API -- engine-side facade.

Mirrors trex.astf.api. The native bundled client runs agent-local:
session() launches ``t-rex-64 -i --astf`` as a tapi_job and drives a
native ASTFClient through a single pyte.remote python session on the
same agent (ZMQ over loopback -- only the RCF port is exposed). Every
Client method ships one self-contained op-function from
pyte.tools.trex._astf_ops, logs a readable step, and returns typed
stats.

This module owns the run's readability: the batch driver shows TRex's
raw stdout, while here the log shows the profile, its tunables, one
formatted progress line per poll, and a rendered summary.
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pyte import log, mi
from pyte._cleanup import cleanup_all
from pyte.errors import ProcessOutputUnsupportedError, RemotePythonError, TrexError, CpuOverloadError
from pyte.process import Output, Process
from pyte.tools.trex import _agent
from pyte.tools.trex import _astf_ops as _ops
from pyte.tools.trex import _astf_stats as _stats
from pyte.tools.trex import console as _console
from pyte.tools.trex._config import ServerOpts

if TYPE_CHECKING:
    from pyte.rpc.server import RpcServer

#: Subpath of the TRex install dir holding the bundled ASTF client.
TREX_ASTF_PYLIB = "automation/trex_control_plane/interactive"
#: Default seconds to wait for the RPC server to accept a connection.
CONNECT_TIMEOUT = 30.0
#: Extra seconds the pyte.remote transport is given on top of a native
#: wait, so the agent-side client is always the one that times out first
#: and can report *why* the traffic did not finish.
WAIT_MARGIN = 30.0

MAX_CPU_UTIL = 85.0

#: Decade thresholds and prefixes for :func:`_rate`, largest first.
_SI_STEPS = ((1e9, "G"), (1e6, "M"), (1e3, "K"), (1.0, ""))

#: MI tool name :meth:`Client.mi_health` publishes under. Its own
#: tool rather than a section of the run's throughput one: these are
#: "did the traffic get hurt" counters, and a reader comparing runs
#: wants them separable from the rates.
MI_HEALTH_TOOL = "trex-astf-health"

#: Client-side counters :meth:`Client.mi_health` publishes on every
#: run, zero or not, as (counter name, MI measurement name).
#:
#: Always emitting them, rather than only when non-zero, is what makes
#: them trendable: a measurement that appears only on the runs where
#: it fired has no baseline to be compared against, so the run where
#: it first fires looks like new data rather than like a regression.
#: A flat line at zero that suddenly lifts is the whole point.
#:
#: These are the counters that say the traffic was damaged, not the
#: ones that say how much of it there was -- volume is already
#: published as throughput measurements by the suites.
MI_HEALTH_COUNTERS = (
    ("tcps_testdrops", "Connections dropped at timeout"),
    ("tcps_conndrops", "Embryonic connections dropped"),
    ("tcps_drops", "Connections dropped"),
    ("tcps_rexmttimeo", "Retransmit timeouts"),
    ("tcps_sndrexmitpack", "Packets retransmitted"),
    ("udps_keepdrops", "UDP flows dropped"),
)


def _op_detail(name: str, args: tuple) -> str:
    """Argument detail for an op's VERB line, or "" when it has none.

    Only arguments that are both small and diagnostic are rendered: a
    multiplier, a timeout, a group count. The stats ops take nothing
    worth printing, and an op that carried a profile source or a
    counter dict would turn one log line into a page.
    """
    if name == "start":
        return " ".join(
            f"{key}={value}" for key, value in
            zip(("mult", "duration", "nc", "latency_pps"), args))
    if name == "wait_on_traffic" and args:
        return f"timeout={args[0]}"
    if name == "get_tg_stats" and args:
        return f"{len(args[0])} template group(s)"
    return ""


def _rate(value: float, unit: str) -> str:
    """``value`` in ``unit``, scaled to the largest prefix that fits.

    A fixed unit cannot render this suite's runs: the vendored ASTF
    profiles run at their own connection rate times a small
    multiplier, which on a 10G link is a few kilobits per second,
    while a rate search climbs into the gigabits. Printing gigabits
    throughout reports the first as a flat 0.00 for every sample --
    which is what the first live run's progress lines looked like,
    and is indistinguishable from no traffic at all.
    """
    for step, prefix in _SI_STEPS:
        if abs(value) >= step:
            return f"{value / step:.2f} {prefix}{unit}"
    return f"0.00 {unit}"


class Client:
    """Engine-side handle to a connected, agent-local ASTF client."""

    def __init__(self, rem, cli, ports: list[int],
                 tmp_dir: str | None = None):
        self._rem = rem
        self._cli = cli
        self._ports = list(ports)
        # Where load_profile() writes the profile source on the agent;
        # None means mkstemp's default. session() reads the agent's
        # published tmp_dir and passes it in -- the op that does the
        # writing runs on the agent and cannot look it up itself.
        self._tmp_dir = tmp_dir
        self._profile = None
        self._tg_names: list[str] | None = None
        self._counter_desc: dict | None = None

    def _call(self, fn, *args, timeout=None):
        """Ship one op-function, translating remote failures to TrexError.

        Every shipped op is announced at VERB under a fixed ``astf op:``
        prefix, so the whole group is one filter away. Only the methods
        that change state open a step bracket, which left the stats
        polls -- the bulk of the traffic in a run -- invisible: a
        bring-up failure gave a traceback and no record of which call
        was in flight. VERB sits below RING, so this is silent at the
        normal level and there for whoever raises it.

        The VERB line and the TrexError below both name ``fn.__name__``,
        so the last op announced is exactly the one the failure names.
        """
        log.verb(" ".join(
            x for x in (f"astf op: {fn.__name__}",
                        _op_detail(fn.__name__, args)) if x))
        try:
            return self._rem.call(fn, self._cli, *args, timeout=timeout)
        except RemotePythonError as exc:
            raise TrexError(f"{fn.__name__} failed: {exc}") from exc

    def reset(self) -> None:
        log.step_push("reset (ASTF ports)")
        self._call(_ops.reset)
        log.step_pop("reset done")

    def load_profile(self, text: str, name: str,
                     tunables: dict | None = None) -> None:
        """Ship a profile source to the agent and load it natively."""
        log.step_push(f"load_profile {name!r}")
        if tunables:
            for key in sorted(tunables):
                log.ring(f"Tunable {key}={tunables[key]}")
        else:
            log.ring("No tunables, profile defaults apply")
        try:
            path = self._rem.call(_ops.write_profile, text, ".py",
                                  self._tmp_dir)
        except RemotePythonError as exc:
            log.step_pop("profile could not be written")
            raise TrexError(
                f"could not write profile {name!r} to the agent: "
                f"{exc}") from exc
        self._profile = path
        try:
            self._rem.call(_ops.load_profile, self._cli, path,
                           tunables or {})
        except RemotePythonError as exc:
            log.step_pop("profile load failed")
            raise TrexError(
                f"TRex rejected profile {name!r} with tunables "
                f"{tunables or {}}: {exc}") from exc
        log.step_pop(f"profile {name!r} loaded")

    def start(self, mult: float = 1.0, duration: float = -1.0,
              nc: bool = False, latency_pps: int = 0) -> None:
        log.step_push(f"start mult={mult} duration={duration} "
                      f"latency_pps={latency_pps}")
        self._call(_ops.start, mult, duration, nc, latency_pps)
        log.ring("Trex: ASTF traffic started")
        log.step_pop("traffic started")

    def stop(self) -> None:
        log.step_push("stop (ASTF traffic)")
        self._call(_ops.stop)
        log.step_pop("stopped")

    def wait_on_traffic(self, timeout: float) -> None:
        """Block until traffic stops.  *timeout* is required and finite.

        The value bounds the native ASTFClient wait; the pyte.remote
        transport carrying it gets ``timeout + WAIT_MARGIN``, so the
        agent-side client times out first and reports why.

        There is deliberately no "wait forever" here: a pyte.remote
        session that times out is left unusable, so an unbounded wait
        could only ever hang a session with no recovery path.  Passing
        None used to mean the 30 s session default, not forever.
        """
        if timeout is None:
            raise ValueError(
                "wait_on_traffic() requires an explicit timeout: a "
                "pyte.remote session cannot wait forever (it is "
                "unusable after a timeout).  Pass duration + a margin.")
        if timeout < 0:
            raise ValueError(
                f"timeout must not be negative, got {timeout!r}")
        log.step_push(f"wait_on_traffic timeout={timeout}")
        self._call(_ops.wait_on_traffic, timeout,
                   timeout=timeout + WAIT_MARGIN)
        log.step_pop("traffic finished")

    def clear_stats(self) -> None:
        self._call(_ops.clear_stats)

    def get_global(self) -> _stats.AstfGlobal:
        return _stats.parse_global(self._call(_ops.get_stats))

    def get_traffic(self) -> _stats.AstfTraffic:
        return _stats.parse_traffic(self._call(_ops.get_traffic_stats))

    def get_latency(self, ports: list[int] | None = None
                    ) -> dict[int, _stats.AstfLatency]:
        raw = self._call(_ops.get_latency_stats)
        ports = self._ports if ports is None else ports
        out = {}
        for p in ports:
            try:
                out[p] = _stats.parse_latency(raw, p)
            except (KeyError, TypeError):
                continue
        return out

    def counter_desc(self) -> dict:
        """TRex's own descriptors for the traffic counters, cached.

        Fetched once per Client, like the template-group names: the
        native client holds them for the life of its connection. An
        empty mapping is cached too -- a TRex that does not surface
        them will not start doing so mid-run, and asking again every
        summary would trade a readable table for nothing.

        Never raises. Descriptors decorate a diagnostic; a run that
        measured what it was asked to measure must not fail because
        the help text for its counters could not be fetched.
        """
        if self._counter_desc is None:
            try:
                raw = self._call(_ops.get_counter_desc)
            except TrexError as exc:
                log.warn(f"Could not read TRex counter descriptions, "
                         f"the counter table loses its help column "
                         f"and its error marking: {exc}")
                raw = []
            self._counter_desc = _stats.parse_counter_desc(raw)
        return self._counter_desc

    def log_counters(self, traffic: _stats.AstfTraffic | None = None,
                     skip_zero: bool = True) -> None:
        """RING both sides' counters as a table, TRex's own layout.

        In its own step bracket, so a hundred-odd rows collapse in RGT
        rather than burying the summary they follow.

        Pass ``traffic`` to render a snapshot already in hand; without
        it one is fetched. The batch driver gets this for free by
        RINGing TRex's raw stdout, which the interactive server never
        writes -- every one of these counters crosses as RPC instead,
        and until this existed they were fetched, reduced to a handful
        of scalars and then dropped.
        """
        traffic = self.get_traffic() if traffic is None else traffic
        text = _stats.format_counters(traffic, self.counter_desc(),
                                      skip_zero=skip_zero)
        log.step_push("ASTF counters")
        log.ring(text or "every counter is zero")
        log.step_pop("counters logged")

    def mi_health(self, traffic: _stats.AstfTraffic | None = None,
                  tool: str = MI_HEALTH_TOOL) -> None:
        """Publish the run's health counters as MI measurements.

        :data:`MI_HEALTH_COUNTERS` by name, always, plus one total
        over every error counter of either side. The total is what
        keeps the set honest: a TRex version that adds an error
        counter nobody here listed still moves a number that has a
        history behind it, instead of firing only into the log table.

        Separate from :meth:`log_summary` on purpose. The table and
        the summary are diagnostics a reader reaches for; these
        measurements are part of the test's result, so which tests
        publish them -- and under which tool name -- stays the
        suite's decision.
        """
        traffic = self.get_traffic() if traffic is None else traffic
        errors = traffic.flow_table_errors(self.counter_desc())
        with mi.Logger(tool) as logger:
            for name, label in MI_HEALTH_COUNTERS:
                logger.add(mi.Meas.UNITLESS, label, mi.Aggr.SINGLE,
                           float(traffic.client.get(name, 0)),
                           mi.Mult.PLAIN)
            logger.add(mi.Meas.UNITLESS, "Error counters (total)",
                       mi.Aggr.SINGLE, float(sum(errors.values())),
                       mi.Mult.PLAIN)

    def get_template_stats(self) -> list[_stats.TemplateStats]:
        if self._tg_names is None:
            self._tg_names = self._call(_ops.get_tg_names)
        if not self._tg_names:
            return []
        return _stats.parse_tg_stats(
            self._call(_ops.get_tg_stats, self._tg_names))

    def poll(self, every: float = 1.0,
             until: Callable[[], bool] | None = None, *,
             console: Output | None = None,
             screen_every: float | None = None
             ) -> _stats.Series:
        """Sample until ``until()`` is false, RINGing one line a tick.

        Returns the accumulated Series, so callers never collect
        snapshots themselves.

        In its own step bracket, like every other long op. A
        Configurator-owned server keeps its console in a file, out of
        the log, but on an agent without the process output settings
        (see :func:`start_server`) the agent logs it at whatever
        nesting level is current, and an unbracketed poll is the one
        window where that flood would land beside the step's own lines
        instead of one level deeper under them.

        With ``console`` (an :class:`~pyte.process.Output` on the
        server's console file) and ``screen_every``, the newest
        complete console screen is logged at most that often. A screen
        is logged once: when none completed since the last one, nothing
        is logged. The file is read only when a screen is due, and a
        read that fails is one WARN and the end of the console for this
        poll: the traffic is still watched.
        """
        series = _stats.Series()
        t0 = time.time()
        pending = ""
        last_screen_t = 0.0
        log.step_push("watch the traffic")
        try:
            while until is None or until():
                glob = self.get_global()

                if glob.cpu_util >= MAX_CPU_UTIL:
                    raise CpuOverloadError(f"{glob.cpu_util=} >= {MAX_CPU_UTIL=}", series=series)

                traffic = self.get_traffic()
                now = time.time() - t0
                series.add(_stats.Snapshot(t=now, glob=glob,
                                           traffic=traffic))
                log.ring(
                    f"t={now:6.1f}s active={glob.active_flows} "
                    f"est={glob.est_flows} "
                    f"tx={_rate(glob.tx_bps, 'bps')}/"
                    f"{_rate(glob.tx_pps, 'pps')} "
                    f"rx={_rate(glob.rx_bps, 'bps')}/"
                    f"{_rate(glob.rx_pps, 'pps')} "
                    f"drops={traffic.drop_pct:.2f}%")
                if (console is not None and screen_every is not None
                        and now - last_screen_t >= screen_every):
                    # Read only when a screen is due: the file keeps
                    # what was written in between.
                    try:
                        chunk = console.new()
                    except Exception as exc:  # noqa: BLE001  opt-in
                        # A diagnostic must not cost the watch.
                        log.warn(f"Stopped reading the TRex console: "
                                 f"{exc}")
                        console = None
                    else:
                        pending += chunk
                        screen = _console.last_screen(pending)
                        if screen is not None:
                            log.ring(f"TRex console at t={now:.0f}s\n"
                                     f"{screen}")
                            last_screen_t = now
                        # Keep only what can still become a screen:
                        # from the last marker, which opens the next
                        # one (so a logged screen cannot repeat), or
                        # with no marker the tail a marker split
                        # between reads may start in.
                        cut = pending.rfind(_console.CLEAR)
                        pending = (pending[cut:] if cut >= 0 else
                                   pending[-(len(_console.CLEAR) - 1):])
                if every:
                    time.sleep(every)
        finally:
            # Not only for symmetry: an exception raised mid-watch
            # would otherwise leave the nesting pushed, shifting
            # everything the test logs afterwards one level deeper.
            log.step_pop("traffic watched")
        return series

    def log_summary(self, series: _stats.Series, t0: float,
                    t1: float) -> None:
        """RING a rendered end-of-run summary block."""
        log.step_push("log_summary (ASTF run summary)")
        log.ring(f"Steady-state window {t0:.1f}s .. {t1:.1f}s")
        for attr, unit in (("tx_bps", "bps"), ("rx_bps", "bps"),
                           ("tx_pps", "pps"), ("rx_pps", "pps"),
                           ("active_flows", "flows")):
            log.ring(f"{attr}: mean "
                     f"{_rate(series.mean(attr, t0, t1), unit)}, "
                     f"median "
                     f"{_rate(series.median(attr, t0, t1), unit)}")
        traffic = self.get_traffic()
        log.ring(f"Connections: attempted {traffic.connect_attempts}, "
                 f"established {traffic.connects}, "
                 f"closed {traffic.closes}, "
                 f"dropped {traffic.drops} "
                 f"({traffic.drop_pct:.2f}%)")
        # The line above is the client side, which is what
        # AstfTraffic's connection properties and the drop percentage
        # the tests key on all read. The server's own view is logged
        # beside it rather than folded in: the two count different
        # events (a server accepts where a client attempts, and it
        # counts UDP under udps_accepts where the client counts
        # udps_connects) so they cannot be summed, but a device that
        # drops connections the client never notices shows up as a
        # difference here and nowhere else.
        srv = traffic.server
        log.ring("Server side: accepted "
                 f"{int(srv.get('tcps_accepts', 0))}, connects "
                 f"{int(srv.get('tcps_connects', 0))}, closed "
                 f"{int(srv.get('tcps_closed', 0))}, drops "
                 f"{int(srv.get('tcps_drops', 0))}, conndrops "
                 f"{int(srv.get('tcps_conndrops', 0))}, udp accepted "
                 f"{int(srv.get('udps_accepts', 0))}, udp closed "
                 f"{int(srv.get('udps_closed', 0))}")
        for port, lat in sorted(self.get_latency().items()):
            log.ring(f"Latency port {port}: avg {lat.avg:.1f}us, "
                     f"max {lat.max:.1f}us, jitter {lat.jitter:.1f}us, "
                     f"p95 {lat.percentile(95):.1f}us")
        errs = traffic.flow_table_errors(self.counter_desc())
        if errs:
            for name in sorted(errs):
                log.warn(f"Flow table error {name}: {errs[name]}")
        else:
            log.ring("Flow table errors: none")
        for tmpl in self.get_template_stats():
            log.ring(f"Template {tmpl.name}: {tmpl.counters}")
        self.log_counters(traffic)
        log.step_pop("summary logged")


@dataclass(frozen=True)
class ServerInfo:
    """Everything needed to reach a running TRex, and nothing live.

    Deliberately all strings, ints and None: a prologue publishes these
    to the Configurator and a later test reads them back in a process
    that never saw :func:`start_server`. Anything holding a live handle
    could not make that crossing.
    """

    ta: str
    process: str
    cfg_path: str
    workdir: str
    sync_port: int
    async_port: int
    nports: int
    tmp_dir: str | None = None
    console_path: str = ""


def _write_cfg_on_agent(pco: RpcServer, opts: ServerOpts,
                        tmp_dir: str | None) -> str:
    """Write the platform cfg YAML on the agent, return its path."""
    from pyte import remote
    from pyte.tools.trex import _ops as _stl_ops
    with remote.python(pco) as rem:
        return rem.call(_stl_ops.write_cfg, opts.cfg_yaml(), tmp_dir)


def _wait_sync_port(pco: RpcServer, opts: ServerOpts,
                    timeout: float) -> None:
    """Block until an ASTF client can connect, or raise TrexError.

    Readiness is a successful connect, not a banner in the console:
    the agent's own filters on an /agent/process entry cannot be read,
    and the console file that can be is polled, not waited on, and is
    missing on an agent without the process output settings. This is
    the same check :func:`session` makes, and it has to hold before
    any test is allowed to attach.
    """
    from pyte import remote
    with remote.python(pco) as rem:
        try:
            cli = rem.call(
                _ops.bootstrap,
                os.path.join(opts.workdir, TREX_ASTF_PYLIB),
                "127.0.0.1", opts.sync_port, opts.async_port, timeout,
                timeout=timeout + WAIT_MARGIN)
        except RemotePythonError as exc:
            raise TrexError(
                f"TRex ASTF server did not come up on {pco.ta}: "
                f"{exc}") from exc
        try:
            rem.call(_ops.disconnect, cli)
        except Exception:           # noqa: BLE001  probe teardown
            pass


#: How much of the console a failed bring-up logs: the newest bytes.
_BRINGUP_TAIL = 64 * 1024


def _log_console_tail(pco: RpcServer, path: str) -> None:
    """Log the end of the console of a TRex that did not come up.

    The console file is the only record of why: the agent does not log
    what goes there, and stop_server() removes the file. Never raises
    on a failed read, which is one WARN: the bring-up failure being
    unwound is what the reader needs, not this.
    """
    try:
        text = Output(pco, path, cap=_BRINGUP_TAIL).new()
    except Exception as exc:       # noqa: BLE001  diagnostics only
        log.warn(f"Could not read the TRex console {path}: {exc}")
        return
    log.step_push("TRex console: bring-up output")
    log.ring(_console.strip_ansi(text) or "The console is empty")
    log.step_pop("TRex console logged")


def start_server(pco: RpcServer, opts: ServerOpts,
                 name: str = "trex",
                 connect_timeout: float = CONNECT_TIMEOUT) -> ServerInfo:
    """Start a TRex the Configurator owns, and wait for it to answer.

    Not a context manager, unlike :func:`session`: the prologue that
    calls this and the epilogue that calls :func:`stop_server` are
    separate Tester processes, so no Python scope can span the
    server's life. The pairing is held by the Configurator entry
    instead, which is the whole point -- see :class:`ServerInfo`.

    The process runs the TRex binary directly rather than behind
    ``sh -c``: ``/agent/process`` models workdir and env natively,
    which is all session()'s shell wrapper supplies, and a wrapper
    would make status and kill act on the shell instead of on TRex.

    TRex's console goes to a file next to the cfg file, kept out of
    the log, and :attr:`ServerInfo.console_path` names it. An agent
    built from a TE without the process output settings cannot do
    that: it logs the console as it is written, the bring-up warns
    once, and ``console_path`` is empty.
    """
    log.step_push(f"TRex ASTF: bring up on {pco.ta} as process {name!r}")
    tmp_dir = _agent.tmp_dir(pco.ta)
    cfg_path = _write_cfg_on_agent(pco, opts, tmp_dir)
    log.ring(f"TRex cfg: {cfg_path}")
    # The console redraws a table every second; in a file it can be
    # read back as screens instead of flooding the log. Named after the
    # cfg file, which mkstemp made unique: the agent truncates the file
    # at each start and stop_server() deletes it, so two servers must
    # never share one.
    console_path = os.path.splitext(cfg_path)[0] + "-console.txt"
    launch = dict(args=opts.argv(cfg_path), env=opts.env(),
                  workdir=opts.workdir)
    try:
        proc = Process.create(pco.ta, name, opts.trex_exec,
                              stdout_file=console_path,
                              stdout_log_level="none", **launch)
    except ProcessOutputUnsupportedError:
        # Readable without the file, only louder: the agent logs the
        # console as it is written, as it did before the file existed.
        log.warn(f"TRex console goes to the log: agent {pco.ta} has no "
                 f"process output settings")
        console_path = ""
        proc = Process.create(pco.ta, name, opts.trex_exec, **launch)
    info = ServerInfo(ta=pco.ta, process=name, cfg_path=cfg_path,
                      workdir=opts.workdir, sync_port=opts.sync_port,
                      async_port=opts.async_port,
                      nports=len(opts.ports), tmp_dir=tmp_dir,
                      console_path=console_path)
    proc.start()
    try:
        _wait_sync_port(pco, opts, connect_timeout)
    except BaseException as exc:
        # A server that never answered is not one an epilogue will be
        # asked to clean up, so it is cleaned up here instead.
        #
        # primary= is load-bearing: without it a teardown failure is
        # raised in place of the exception being unwound, and the
        # answer to "why did TRex not come up" is replaced by a
        # complaint about the cleanup that followed. The console is
        # read first: stopping removes it.
        steps = [lambda: stop_server(info, pco)]
        if info.console_path:
            steps.insert(0, lambda: _log_console_tail(pco,
                                                      info.console_path))
        cleanup_all(*steps, primary=exc)
        log.step_pop(f"TRex ASTF bring-up failed on {pco.ta}")
        raise
    log.step_pop(f"TRex ASTF ready on {pco.ta}")
    return info


def stop_server(info: ServerInfo, pco: RpcServer | None = None) -> None:
    """Stop the process, then remove its cfg file and console file.

    The order is load-bearing, and is the one session()'s teardown
    keeps for the same reason: TRex reopens its config while shutting
    down, so the process has to be gone before the files are.

    ``pco`` is needed only to remove the two files; omit it to leave
    them in place. Every step is attempted even when an earlier one
    failed, because a process left running is what breaks the *next*
    session.
    """
    from pyte import remote
    from pyte.tools.trex import _ops as _stl_ops
    proc = Process(info.ta, info.process)

    def _stop() -> None:
        if proc.exists:
            proc.stop()
            proc.destroy()

    def _remove_files() -> None:
        if pco is None:
            return
        with remote.python(pco) as rem:
            rem.call(_stl_ops.remove_file, info.cfg_path)
            if info.console_path:
                rem.call(_stl_ops.remove_file, info.console_path)

    cleanup_all(_stop, _remove_files)


@contextmanager
def attach(pco: RpcServer, info: ServerInfo,
           connect_timeout: float = CONNECT_TIMEOUT) -> Iterator[Client]:
    """Connect a client to an already-running TRex.

    A context manager, unlike :func:`start_server`, because this does
    live inside one test: the client is opened and closed within it,
    while the server it talks to outlives every test in the session.

    The server's liveness is checked before connecting, so that a
    server which died in an earlier iteration is reported as exactly
    that, with its exit status, rather than as a connect timeout that
    says nothing about why.
    """
    from pyte import remote
    proc = Process(info.ta, info.process)
    if not proc.exists:
        raise TrexError(
            f"no TRex process {info.process!r} on {info.ta}: the "
            f"session prologue did not bring one up")
    if not proc.running:
        kind, value = proc.exit_status
        raise TrexError(
            f"the session's TRex on {info.ta} is not running "
            f"(exit_status type {kind}, value {value}): it died in an "
            f"earlier iteration")
    log.step_push(f"TRex ASTF: attach on {info.ta}")
    popped = False
    # The detach bracket opens inside the remote session and closes
    # after it, so the session's own teardown rows land in it, and it
    # closes however the detach ends: a bracket left open shifts the
    # rest of the test one level deeper.
    detaching = False
    detached = False
    try:
        with remote.python(pco) as rem:
            try:
                cli = rem.call(
                    _ops.bootstrap,
                    os.path.join(info.workdir, TREX_ASTF_PYLIB),
                    "127.0.0.1", info.sync_port, info.async_port,
                    connect_timeout, timeout=connect_timeout + WAIT_MARGIN)
            except RemotePythonError as exc:
                log.step_pop(f"TRex ASTF attach failed on {info.ta}")
                raise TrexError(
                    f"could not attach to the TRex on {info.ta}: "
                    f"{exc}") from exc
            client = Client(rem, cli, list(range(info.nports)),
                            tmp_dir=info.tmp_dir)
            try:
                # Takes the ports by force and clears whatever the
                # previous iteration left loaded, so each test starts
                # from an owned and empty state on a server it did not
                # start itself.
                client.reset()
                log.step_pop(f"TRex ASTF attached on {info.ta}")
                popped = True
                yield client
            finally:
                if not popped:
                    log.step_pop(f"TRex ASTF attach failed on {info.ta}")
                log.step_push(f"TRex ASTF: detach from {info.ta}")
                detaching = True
                ok = True
                if client._profile is not None:
                    try:
                        rem.call(_ops.remove_file, client._profile)
                    except Exception:   # noqa: BLE001  teardown
                        ok = False
                try:
                    client._call(_ops.disconnect)
                except Exception:       # noqa: BLE001  teardown
                    ok = False
                detached = ok
    finally:
        if detaching:
            log.step_pop("TRex ASTF detached" if detached
                         else "TRex ASTF detach failed")


@contextmanager
def session(pco: RpcServer, opts: ServerOpts,
            connect_timeout: float = CONNECT_TIMEOUT
            ) -> Iterator[Client]:
    """Launch ``t-rex-64 -i --astf`` on pco's agent, yield a Client.

    Bring-up: open one pyte.remote session, write the cfg-YAML into the
    agent's own temp directory (see :func:`_agent.tmp_dir`, which also
    supplies the Client with somewhere to put a loaded profile), launch
    TRex as a tapi_job, bootstrap the native ASTFClient over loopback,
    then acquire the ports. Teardown disconnects the client, destroys
    the job and removes the temp files on every exit path -- in that
    order, see the innermost ``finally`` below.
    """
    from pyte import remote
    from pyte.tools.trex import _ops as _stl_ops
    ports = list(range(len(opts.ports)))
    log.step_push(f"TRex ASTF: bring up on {pco.ta} "
                  f"({len(ports)} ports)")
    job = None
    popped = False
    primary = None
    # Read once, on the engine: both temp files land in the same place
    # and a missing knob warns once rather than per profile load.
    tmp_dir = _agent.tmp_dir(pco.ta)
    try:
        with remote.python(pco) as rem:
            cfg_path = rem.call(_stl_ops.write_cfg, opts.cfg_yaml(),
                                tmp_dir)
            log.ring(f"TRex cfg: {cfg_path}")
            try:
                job = pco.job("/bin/sh",
                              ["-c", opts.shell_command(cfg_path)])
                job.stdout.log(level="RING")
                job.stderr.log(level="WARN")
                job.start()
                try:
                    cli = rem.call(
                        _ops.bootstrap,
                        os.path.join(opts.workdir, TREX_ASTF_PYLIB),
                        "127.0.0.1", opts.sync_port, opts.async_port,
                        connect_timeout,
                        timeout=connect_timeout + 15)
                except RemotePythonError as exc:
                    raise TrexError(
                        f"TRex ASTF server did not come up on "
                        f"{pco.ta}: {exc}") from exc
                log.ring("Trex: ASTF client connected")
                # Which compatibility shims fired and which were not
                # needed. Each of them is independently guarded so an
                # unnecessary one cannot break bring-up, which also
                # means a broken one leaves no trace unless it says so
                # -- and a live bring-up has already been debugged the
                # hard way for want of exactly these lines.
                try:
                    report = rem.call(_ops.shim_report, cli)
                    for note in report.get("notes", ()):
                        log.ring(f"TRex shim: {note}")
                except Exception:       # noqa: BLE001 diagnostics only
                    log.ring("Trex: no compatibility-shim report")
                client = Client(rem, cli, ports, tmp_dir=tmp_dir)
                # A freshly connected client owns nothing: every
                # command that changes state, load_profile included,
                # answers "must acquire the context for this
                # operation" until the ports are taken. reset() takes
                # them by force and clears whatever an earlier client
                # left loaded, so the session starts from a known
                # state as well as an owned one. A failure here
                # leaves ``popped`` false, so the outer teardown says
                # bring-up failed and destroys the job.
                client.reset()
                log.step_pop(f"TRex ASTF ready on {pco.ta}")
                popped = True
                try:
                    yield client
                finally:
                    if client._profile is not None:
                        try:
                            rem.call(_ops.remove_file, client._profile)
                        except Exception:   # noqa: BLE001 teardown
                            pass
                    try:
                        # Through the client rather than rem.call, so
                        # the last op of a session is announced like
                        # every other one -- a teardown that hangs is
                        # otherwise indistinguishable from a body that
                        # never returned.
                        client._call(_ops.disconnect)
                    except Exception:       # noqa: BLE001 teardown
                        pass
            except BaseException as exc:
                primary = exc
                raise
            finally:
                # The order of these two is load-bearing. TRex reopens
                # the config it was started with while shutting down
                # (cleanup_servers()), so the process has to be gone
                # before the file is. Removing it first put a
                # FileNotFoundError traceback -- plus a second one
                # from TRex 3.06's own error handler -- into the log
                # of every run, passing runs included.
                #
                # job.destroy() goes through cleanup_all so a teardown
                # failure is attached to the exception being unwound
                # rather than replacing it; the removal below stays
                # swallowed whole, so a failed unlink can neither mask
                # a real error nor become one.
                if job is not None:
                    cleanup_all(job.destroy, primary=primary)
                # The mkstemp'd cfg would otherwise accumulate on a
                # shared DUT, one file per session.
                try:
                    rem.call(_stl_ops.remove_file, cfg_path)
                except Exception:           # noqa: BLE001 teardown
                    pass
    finally:
        if not popped:
            log.step_pop(f"TRex ASTF bring-up failed on {pco.ta}")
