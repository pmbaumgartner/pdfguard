"""Spike only: starts spike_worker.py, holds it to a time and a memory limit, and records what each request cost."""

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from pdfguard._footprint import footprint

MIB = 2**20
WORKER = str(Path(__file__).with_name("spike_worker.py"))
POLL_S = 0.005


class Stopped(Exception):
    """The worker was killed for a limit ("timeout", "memory") or died ("crash")."""

    def __init__(self, reason: str, cost: dict[str, Any]) -> None:
        super().__init__(reason)
        self.reason = reason
        self.cost = cost


class Worker:
    def __init__(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-P", WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self.pending = b""

    def __enter__(self) -> "Worker":
        return self

    def __exit__(self, *exception: object) -> None:
        self.kill()

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe is not None:
                pipe.close()

    def footprint(self) -> int:
        return footprint(self.process.pid)

    def ask(self, op: str, timeout_s: float = 60.0, memory_mib: int = 2560, **arguments: Any) -> dict[str, Any]:
        """The worker's answer, with what it cost: "wall" and "cpu" seconds, and "base" and "peak" MiB held before
        and at most during. Raises Stopped, with the cost so far, if a limit was passed or the worker died; raises
        RuntimeError for an error the worker reported."""
        assert self.process.stdin is not None and self.process.stdout is not None
        base = peak = self.footprint()
        began = time.perf_counter()
        reason = None
        try:
            self.process.stdin.write(json.dumps({"op": op, **arguments}).encode() + b"\n")
            out = self.process.stdout.fileno()
            while b"\n" not in self.pending:
                ready, _, _ = select.select([out], [], [], POLL_S)
                peak = max(peak, self.footprint())
                if peak > memory_mib * MIB:
                    reason = "memory"
                elif time.perf_counter() - began > timeout_s:
                    reason = "timeout"
                elif ready:
                    chunk = os.read(out, 65536)
                    if not chunk:
                        reason = "crash"
                    self.pending += chunk
                if reason:
                    break
        except OSError:
            reason = "crash"
        cost = {"wall": round(time.perf_counter() - began, 4), "base": base // MIB, "peak": peak // MIB}
        if reason:
            self.kill()
            raise Stopped(reason, cost)
        line, _, self.pending = self.pending.partition(b"\n")
        reply = json.loads(line)
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return {**(reply["ok"] or {}), **cost, "cpu": reply["cpu"], "inner": reply["wall"]}


def attempt(worker: Worker, op: str, **arguments: Any) -> dict[str, Any]:
    """ask(), with a limit or an error reported in the result instead of raised: {"stopped": REASON, ...}."""
    try:
        return worker.ask(op, **arguments)
    except Stopped as stopped:
        return {"stopped": stopped.reason, **stopped.cost}
    except RuntimeError as error:
        return {"error": str(error)}
