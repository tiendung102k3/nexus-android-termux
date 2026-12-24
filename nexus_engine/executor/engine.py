"""Continuous Executor: autonomous multi-step action runner driven by Visual State Engine."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from nexus_engine.executor.policy import SafetyPolicy
from nexus_engine.state.vse import StateSnapshot, UiPhase, VisualStateEngine


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING_AI = "waiting_ai"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ActionAdapter(Protocol):
    async def tap(self, x: int, y: int) -> None: ...
    async def swipe(self, x0: int, y0: int, x1: int, y1: int, duration_ms: int = 260) -> None: ...
    async def type_text(self, text: str) -> str: ...
    async def press_key(self, keycode: int) -> None: ...
    async def launch_app(self, package: str) -> None: ...
    async def back(self) -> None: ...


@dataclass
class EscalationPacket:
    reason: str
    step_index: int
    action: str
    phase: str
    fingerprint: str
    recent_transitions: list[dict[str, Any]]
    options: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "step_index": self.step_index,
            "action": self.action,
            "phase": self.phase,
            "fingerprint": self.fingerprint,
            "recent_transitions": self.recent_transitions,
            "options": self.options,
        }


@dataclass
class ExecutorTaskRecord:
    task_id: str
    device_id: str
    goal: str
    steps: list[dict[str, Any]]
    status: TaskStatus = TaskStatus.QUEUED
    current_step: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    step_logs: list[dict[str, Any]] = field(default_factory=list)
    escalation: EscalationPacket | None = None
    error: str | None = None

    def to_summary(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "device_id": self.device_id,
            "goal": self.goal,
            "status": self.status.value,
            "progress": f"{self.current_step}/{len(self.steps)}",
            "current_step": self.current_step,
            "total_steps": len(self.steps),
            "elapsed_ms": round(((self.finished_at or time.time()) - self.started_at) * 1000.0, 1),
            "escalation": self.escalation.to_dict() if self.escalation else None,
            "error": self.error,
            "recent_steps": self.step_logs[-5:],
        }


class ContinuousExecutor:
    """Runs declarative action plans against live VSE state without per-step AI round-trips."""

    def __init__(
        self,
        device_id: str,
        vse: VisualStateEngine,
        adapter: ActionAdapter,
        policy: SafetyPolicy | None = None,
    ) -> None:
        self.device_id = device_id
        self.vse = vse
        self.adapter = adapter
        self.policy = policy or SafetyPolicy()

        self._tasks: dict[str, ExecutorTaskRecord] = {}
        self._active_task_id: str | None = None
        self._pause_event = asyncio.Event()
        self._pause_event.set()
        self._cancel_event = asyncio.Event()
        self._cancel_requested = False
        self._ai_response_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._runner: asyncio.Task[None] | None = None

    def list_tasks(self) -> list[dict[str, Any]]:
        return [r.to_summary() for r in self._tasks.values()]

    def get_task(self, task_id: str) -> ExecutorTaskRecord | None:
        return self._tasks.get(task_id)

    def start_task(self, goal: str, steps: list[dict[str, Any]]) -> ExecutorTaskRecord:
        if len(steps) > self.policy.max_steps_per_task:
            raise ValueError(f"Task has {len(steps)} steps, exceeds policy limit {self.policy.max_steps_per_task}")
        if self._runner and not self._runner.done():
            raise RuntimeError(f"Device {self.device_id} already has an active task ({self._active_task_id})")

        task_id = f"task_{uuid.uuid4().hex[:8]}"
        record = ExecutorTaskRecord(task_id=task_id, device_id=self.device_id, goal=goal, steps=list(steps))
        self._tasks[task_id] = record
        self._active_task_id = task_id
        self._cancel_requested = False
        self._cancel_event.clear()
        self._pause_event.set()
        # Drain any stale AI response
        while not self._ai_response_queue.empty():
            self._ai_response_queue.get_nowait()

        self._runner = asyncio.create_task(self._run_loop(record))
        return record

    def pause(self) -> bool:
        if not self._active_task_id:
            return False
        rec = self._tasks.get(self._active_task_id)
        if not rec or rec.status != TaskStatus.RUNNING:
            return False
        self._pause_event.clear()
        rec.status = TaskStatus.PAUSED
        return True

    def resume(self) -> bool:
        if not self._active_task_id:
            return False
        rec = self._tasks.get(self._active_task_id)
        if not rec or rec.status != TaskStatus.PAUSED:
            return False
        rec.status = TaskStatus.RUNNING
        self._pause_event.set()
        return True

    def cancel(self) -> bool:
        if not self._active_task_id:
            return False
        self._cancel_requested = True
        self._cancel_event.set()
        self._pause_event.set()
        self._ai_response_queue.put_nowait({"decision": "abort"})
        return True

    async def _wait_vse_interruptible(
        self,
        predicate: Any,
        timeout: float,
    ) -> StateSnapshot | None:
        wait_task = asyncio.create_task(self.vse.wait_for(predicate, timeout=timeout))
        cancel_task = asyncio.create_task(self._cancel_event.wait())
        done, pending = await asyncio.wait({wait_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
            try:
                await p
            except asyncio.CancelledError:
                pass
        if cancel_task in done and self._cancel_requested:
            return None
        return wait_task.result()

    def respond_escalation(self, decision: str, override_step: dict[str, Any] | None = None) -> bool:
        if not self._active_task_id:
            return False
        rec = self._tasks.get(self._active_task_id)
        if not rec or rec.status != TaskStatus.WAITING_AI:
            return False
        self._ai_response_queue.put_nowait({"decision": decision, "override_step": override_step})
        return True

    async def wait_done(self, task_id: str, timeout: float = 30.0) -> ExecutorTaskRecord:
        deadline = time.monotonic() + timeout
        while True:
            rec = self._tasks[task_id]
            if rec.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
                return rec
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Task {task_id} still {rec.status.value}")
            await asyncio.sleep(0.01)

    async def _escalate(self, rec: ExecutorTaskRecord, idx: int, action: str, reason: str) -> dict[str, Any]:
        snap = self.vse.current
        rec.escalation = EscalationPacket(
            reason=reason,
            step_index=idx,
            action=action,
            phase=snap.phase.value if snap else UiPhase.UNKNOWN.value,
            fingerprint=snap.fingerprint if snap else "0" * 16,
            recent_transitions=self.vse.recent_transitions(limit=3),
            options=["retry", "skip", "abort", "override"],
        )
        rec.status = TaskStatus.WAITING_AI
        resp = await self._ai_response_queue.get()
        rec.escalation = None
        if not self._cancel_requested:
            rec.status = TaskStatus.RUNNING
        return resp

    async def _run_loop(self, rec: ExecutorTaskRecord) -> None:
        rec.status = TaskStatus.RUNNING
        try:
            idx = 0
            while idx < len(rec.steps):
                if self._cancel_requested:
                    rec.status = TaskStatus.CANCELLED
                    rec.finished_at = time.time()
                    return

                await self._pause_event.wait()
                if self._cancel_requested:
                    rec.status = TaskStatus.CANCELLED
                    rec.finished_at = time.time()
                    return

                rec.current_step = idx
                step = dict(rec.steps[idx])
                action = str(step.get("action", "")).strip()
                t0 = time.monotonic()

                # Safety policy check
                snap = self.vse.current
                ok, reason = self.policy.check_action(action, step, snap.foreground_pkg if snap else None)
                if not ok:
                    resp = await self._escalate(rec, idx, action, reason or "policy_blocked")
                    decision = resp.get("decision", "abort")
                    if decision == "skip":
                        rec.step_logs.append({"step": idx, "action": action, "status": "skipped_by_ai"})
                        idx += 1
                        continue
                    if decision == "override" and resp.get("override_step"):
                        rec.steps[idx] = dict(resp["override_step"])
                        continue
                    rec.status = TaskStatus.FAILED
                    rec.error = reason
                    rec.finished_at = time.time()
                    return

                # Anomaly check (FLAG_SECURE / blank frame)
                if self.policy.stop_on_secure_blank and snap and snap.phase == UiPhase.SECURE_BLANK:
                    resp = await self._escalate(rec, idx, action, "secure_blank_detected")
                    decision = resp.get("decision", "abort")
                    if decision == "retry":
                        continue
                    if decision == "skip":
                        idx += 1
                        continue
                    rec.status = TaskStatus.FAILED
                    rec.error = "secure_blank_detected"
                    rec.finished_at = time.time()
                    return

                # Execute with retry budget
                max_attempts = int(step.get("retries", self.policy.max_retries_per_step)) + 1
                success = False
                last_err: str | None = None
                detail: str | None = None
                for attempt in range(1, max_attempts + 1):
                    try:
                        detail = await self._execute_single(step)
                        # Post-action adaptive wait if configured
                        if step.get("wait_settled", False):
                            timeout = float(step.get("wait_timeout_s", 3.0))
                            got = await self._wait_vse_interruptible(lambda s: s.settled, timeout=timeout)
                            if self._cancel_requested:
                                rec.status = TaskStatus.CANCELLED
                                rec.finished_at = time.time()
                                return
                            if got is None:
                                raise TimeoutError("UI did not settle before wait_timeout_s")
                        elif step.get("expect_phase"):
                            wanted = UiPhase(str(step["expect_phase"]))
                            timeout = float(step.get("wait_timeout_s", 3.0))
                            got = await self._wait_vse_interruptible(lambda s: s.phase == wanted, timeout=timeout)
                            if self._cancel_requested:
                                rec.status = TaskStatus.CANCELLED
                                rec.finished_at = time.time()
                                return
                            if got is None:
                                raise TimeoutError(f"Expected phase {wanted.value} not reached")
                        success = True
                        break
                    except Exception as exc:
                        last_err = str(exc)
                        if attempt < max_attempts and not self._cancel_requested:
                            await asyncio.sleep(0.05)

                if self._cancel_requested:
                    rec.status = TaskStatus.CANCELLED
                    rec.finished_at = time.time()
                    return

                if not success:
                    resp = await self._escalate(rec, idx, action, last_err or "step_failed")
                    decision = resp.get("decision", "abort")
                    if decision == "retry":
                        continue
                    if decision == "skip":
                        rec.step_logs.append({"step": idx, "action": action, "status": "skipped_after_error"})
                        idx += 1
                        continue
                    if decision == "override" and resp.get("override_step"):
                        rec.steps[idx] = dict(resp["override_step"])
                        continue
                    rec.status = TaskStatus.FAILED
                    rec.error = last_err
                    rec.finished_at = time.time()
                    return

                rec.step_logs.append(
                    {
                        "step": idx,
                        "action": action,
                        "status": "ok",
                        "detail": detail,
                        "ms": round((time.monotonic() - t0) * 1000.0, 1),
                    }
                )
                idx += 1

            rec.current_step = len(rec.steps)
            rec.status = TaskStatus.COMPLETED
            rec.finished_at = time.time()
        except Exception as exc:
            rec.status = TaskStatus.FAILED
            rec.error = str(exc)
            rec.finished_at = time.time()

    async def _execute_single(self, step: dict[str, Any]) -> str:
        action = str(step.get("action", "")).strip()
        if action == "tap":
            await self.adapter.tap(int(step["x"]), int(step["y"]))
            return f"tap({step['x']},{step['y']})"
        if action == "swipe":
            await self.adapter.swipe(
                int(step["x0"]),
                int(step["y0"]),
                int(step["x1"]),
                int(step["y1"]),
                int(step.get("duration_ms", 260)),
            )
            return f"swipe({step['x0']},{step['y0']}->{step['x1']},{step['y1']})"
        if action == "type_text":
            mode = await self.adapter.type_text(str(step["text"]))
            return f"type_text({mode})"
        if action == "press_key":
            await self.adapter.press_key(int(step["keycode"]))
            return f"press_key({step['keycode']})"
        if action == "launch_app":
            await self.adapter.launch_app(str(step["package"]))
            return f"launch_app({step['package']})"
        if action == "back":
            await self.adapter.back()
            return "back"
        if action == "wait_state":
            timeout = float(step.get("timeout_s", 5.0))
            if "phase" in step:
                wanted = UiPhase(str(step["phase"]))
                got = await self._wait_vse_interruptible(lambda s: s.phase == wanted, timeout=timeout)
                if self._cancel_requested:
                    return "cancelled"
                if got is None:
                    raise TimeoutError(f"Timeout waiting for phase={wanted.value}")
                return f"phase={got.phase.value}"
            got = await self._wait_vse_interruptible(lambda s: s.settled, timeout=timeout)
            if self._cancel_requested:
                return "cancelled"
            if got is None:
                raise TimeoutError("Timeout waiting for UI settled")
            return f"settled seq={got.seq}"
        if action == "tap_target":
            snap = self.vse.current
            tid = step.get("track_id")
            label = str(step.get("label", "")).strip().lower()
            if snap is not None:
                for el in snap.key_elements:
                    if (tid is not None and el.tid == int(tid)) or (label and label in el.label.lower()):
                        cx = (el.box[0] + el.box[2]) // 2
                        cy = (el.box[1] + el.box[3]) // 2
                        await self.adapter.tap(cx, cy)
                        return f"tap_target(tid={el.tid},{cx},{cy})"
            if "fallback_x" in step and "fallback_y" in step:
                fx, fy = int(step["fallback_x"]), int(step["fallback_y"])
                await self.adapter.tap(fx, fy)
                return f"tap_target_fallback({fx},{fy})"
            raise LookupError(f"Target not found (track_id={tid}, label={label!r})")
        if action == "assert_state":
            snap = self.vse.current
            if snap is None:
                raise AssertionError("No visual state available")
            if "phase" in step and snap.phase != UiPhase(str(step["phase"])):
                raise AssertionError(f"Expected phase {step['phase']}, got {snap.phase.value}")
            if "settled" in step and snap.settled != bool(step["settled"]):
                raise AssertionError(f"Expected settled={step['settled']}, got {snap.settled}")
            if "label" in step:
                want = str(step["label"]).lower()
                if not any(want in el.label.lower() for el in snap.key_elements):
                    raise AssertionError(f"Expected element label containing {want!r}")
            return f"assert_ok(phase={snap.phase.value})"
        if action == "scroll_until":
            target_label = str(step.get("label", "")).strip().lower()
            max_swipes = int(step.get("max_swipes", 6))
            x0, y0 = int(step.get("x0", 540)), int(step.get("y0", 1700))
            x1, y1 = int(step.get("x1", 540)), int(step.get("y1", 700))
            duration_ms = int(step.get("duration_ms", 260))
            for attempt in range(max_swipes):
                if self._cancel_requested:
                    return "cancelled"
                snap = self.vse.current
                if snap is not None and target_label and any(target_label in el.label.lower() for el in snap.key_elements):
                    return f"scroll_found({target_label}) after {attempt} swipes"
                before_hash = snap.fingerprint if snap else ""
                await self.adapter.swipe(x0, y0, x1, y1, duration_ms)
                await self._wait_vse_interruptible(lambda s: s.settled, timeout=float(step.get("wait_timeout_s", 1.5)))
                after = self.vse.current
                after_hash = after.fingerprint if after else ""
                if after is not None and target_label and any(target_label in el.label.lower() for el in after.key_elements):
                    return f"scroll_found({target_label}) after {attempt + 1} swipes"
                if before_hash and after_hash and self.vse.register_scroll_attempt(before_hash, after_hash):
                    raise StopIteration(f"Reached end of scrollable list before finding {target_label!r}")
            raise TimeoutError(f"scroll_until exhausted {max_swipes} swipes without finding {target_label!r}")
        if action == "conditional":
            snap = self.vse.current
            if_phase = UiPhase(str(step["if_phase"]))
            branch = step.get("then_steps", []) if (snap and snap.phase == if_phase) else step.get("else_steps", [])
            results: list[str] = []
            for sub_step in branch:
                results.append(await self._execute_single(dict(sub_step)))
            return f"conditional({if_phase.value})->{len(results)}_ops"
        if action == "extract_state":
            snap = self.vse.current
            return f"phase={snap.phase.value if snap else 'UNKNOWN'},fp={snap.fingerprint if snap else ''}"
        raise ValueError(f"Unsupported step action: {action}")
