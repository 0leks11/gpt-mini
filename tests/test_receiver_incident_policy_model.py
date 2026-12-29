"""Finite synthetic lifecycle model; not a real filesystem or device test."""
from dataclasses import dataclass, replace
from collections import deque
import unittest


@dataclass(frozen=True)
class State:
    marker: str = "clean"
    phase: str = "stopped"
    incident: bool = False
    repaired: bool = False


def successors(s, preopen=True):
    """Model a durable marker and an uncertain rename in either direction."""
    if s.phase == "stopped" and s.marker == "clean":
        yield "start", replace(s, phase="intent")
    if s.phase == "intent":
        if preopen:
            yield "persist running", replace(s, marker="running", phase="running")
            yield "crash before durable intent (old)", replace(s, phase="stopped")
            yield "crash before durable intent (new)", replace(s, marker="running", phase="stopped")
        else:
            yield "start without intent", replace(s, phase="running")
    if s.phase == "running":
        yield "detect corruption", replace(s, phase="incident", incident=True)
        yield "quiesce and verify close", replace(s, phase="closing")
        yield "abrupt death", replace(s, phase="stopped")
    if s.phase == "incident":
        yield "persist quarantine", replace(s, marker="quarantine", phase="stopped")
        yield "crash before quarantine", replace(s, phase="stopped")
    if s.phase == "closing":
        yield "persist clean after close", replace(s, marker="clean", phase="stopped")
        yield "crash before durable clean (old)", replace(s, phase="stopped")
        yield "crash before durable clean (new)", replace(s, marker="clean", phase="stopped")
    if s.phase == "stopped" and s.incident and not s.repaired:
        yield "operator repairs only DB bytes", replace(s, repaired=True)


def violation(s):
    # An incident must not be silently admitted after repair. No recovery
    # operation is modeled: that requires separate operator evidence.
    return (s.incident and s.repaired and s.phase == "running")


def explore(preopen):
    initial = State()
    queue = deque([(initial, ())])
    visited = {initial}
    while queue:
        state, trace = queue.popleft()
        if violation(state):
            return len(visited), trace
        for label, other in successors(state, preopen):
            if other not in visited:
                visited.add(other)
                queue.append((other, trace + (label,)))
    return len(visited), None


class IncidentPolicyModelTest(unittest.TestCase):
    def test_preopen_intent_blocks_silent_restart_after_incident(self):
        states, trace = explore(True)
        self.assertGreaterEqual(states, 10)
        self.assertIsNone(trace)

    def test_write_on_detection_has_an_actual_counterexample(self):
        _, trace = explore(False)
        self.assertIsNotNone(trace)
        self.assertIn("crash before quarantine", trace)
        self.assertIn("operator repairs only DB bytes", trace)

    def test_clean_shutdown_can_restart(self):
        initial = State()
        s = dict(successors(initial))["start"]
        s = dict(successors(s))["persist running"]
        s = dict(successors(s))["quiesce and verify close"]
        s = dict(successors(s))["persist clean after close"]
        self.assertIn("start", dict(successors(s)))
        self.assertFalse(s.incident)

    def test_missing_corrupt_and_quarantine_are_not_initialization(self):
        for marker in ("missing", "corrupt", "quarantine", "running"):
            self.assertNotIn("start", dict(successors(State(marker=marker))))

    def test_preopen_crash_after_marker_replacement_requires_recovery(self):
        s = dict(successors(State()))["start"]
        s = dict(successors(s))["crash before durable intent (new)"]
        self.assertEqual(s.marker, "running")
        self.assertNotIn("start", dict(successors(s)))


if __name__ == "__main__":
    print("preopen", explore(True))
    print("write-on-detection", explore(False))
    unittest.main()
