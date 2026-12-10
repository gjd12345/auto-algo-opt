"""Keep candidate evaluation in a reusable, killable process."""

from __future__ import annotations

import math
import multiprocessing
import time

from .solver_spaces import SolverConfig

DEFAULT_EVAL_TIMEOUT_S = 120.0
_WORKER_START_TIMEOUT_S = 30.0


class EvaluationRuntimeError(RuntimeError):
    def __init__(self, error_type, message):
        super().__init__(message)
        self.error_type = error_type


class EvaluationTimeout(EvaluationRuntimeError):
    def __init__(self, timeout_s):
        super().__init__("timeout", f"evaluation exceeded {timeout_s:g} seconds")


def _worker_main(connection, task, suite, evaluator):
    with connection:
        connection.send(("ready", None))
        while True:
            try:
                config, program, options = connection.recv()
            except EOFError:
                return
            try:
                metrics = evaluator(task, SolverConfig.from_dict(config), program, suite, **options)
            except Exception as exc:
                connection.send(("runtime_error", (type(exc).__name__, str(exc)[:512])))
            else:
                connection.send(("ok", metrics))


class DevEvaluationWorker:
    """Reuse solver imports and JIT state, restarting the process after a timeout."""

    def __init__(self, task, suite, timeout_s, evaluator):
        if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("eval_timeout_s_must_be_positive_and_finite")
        self.task, self.suite, self.timeout_s, self.evaluator = task, suite, timeout_s, evaluator
        self._context = multiprocessing.get_context("spawn")
        self._process = self._connection = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _receive(self, deadline):
        if not self._connection.poll(max(0.0, deadline - time.monotonic())):
            raise EvaluationTimeout(self.timeout_s)
        return self._connection.recv()

    def _start(self):
        deadline = time.monotonic() + _WORKER_START_TIMEOUT_S
        self._connection, child = self._context.Pipe()
        self._process = self._context.Process(
            target=_worker_main, args=(child, self.task, self.suite, self.evaluator), daemon=True,
        )
        with child:
            self._process.start()
        if not self._connection.poll(max(0.0, deadline - time.monotonic())):
            raise EvaluationRuntimeError("worker_start_timeout", "evaluation worker failed to start in time")
        if self._connection.recv() != ("ready", None):
            raise EvaluationRuntimeError("worker_protocol_error", "evaluation worker failed to initialize")

    def evaluate(self, config, program, **options):
        try:
            if self._process is None:
                self._start()
            deadline = time.monotonic() + self.timeout_s
            self._connection.send((config.to_dict(), program, options))
            status, payload = self._receive(deadline)
        except EvaluationRuntimeError:
            self.close(terminate=True)
            raise
        except (OSError, EOFError) as exc:
            self.close(terminate=True)
            raise EvaluationRuntimeError("worker_exited", "evaluation worker exited without a result") from exc

        if status == "runtime_error":
            raise EvaluationRuntimeError(*payload)
        if status != "ok":
            self.close(terminate=True)
            raise EvaluationRuntimeError("worker_protocol_error", "invalid evaluation result")
        return payload

    def close(self, *, terminate=False):
        if self._connection is not None:
            self._connection.close()
            self._connection = None
        process = self._process
        if process is None:
            return
        if process.pid is not None:
            if not terminate:
                process.join(0.25)
            if process.is_alive():
                process.terminate()
                process.join(0.5)
            if process.is_alive():
                process.kill()
                process.join(0.5)
            if process.is_alive():
                raise EvaluationRuntimeError("worker_shutdown_failed", "evaluation worker failed to exit")
        process.close()
        self._process = None
