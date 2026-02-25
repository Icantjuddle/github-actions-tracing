import pytest

from github_actions_tracing.trace import (
    _to_ns,
    _generate_uuid,
    _display_name,
    _build_flow_maps,
    build_trace,
)


class TestToNs:
    def test_ordering(self):
        a = _to_ns("2024-01-01T00:00:00Z")
        b = _to_ns("2024-01-01T00:01:00Z")
        assert b > a

    def test_one_minute_difference(self):
        a = _to_ns("2024-01-01T00:00:00Z")
        b = _to_ns("2024-01-01T00:01:00Z")
        assert b - a == 60 * 10**9

    def test_one_second_difference(self):
        a = _to_ns("2024-01-01T12:30:00Z")
        b = _to_ns("2024-01-01T12:30:01Z")
        assert b - a == 10**9

    def test_returns_int(self):
        assert isinstance(_to_ns("2024-01-01T00:00:00Z"), int)


class TestGenerateUuid:
    def test_deterministic(self):
        a = _generate_uuid(123, 1, 456)
        b = _generate_uuid(123, 1, 456)
        assert a == b

    def test_different_inputs_differ(self):
        a = _generate_uuid(123, 1, 456)
        b = _generate_uuid(123, 1, 789)
        assert a != b

    def test_fits_in_64_bits(self):
        result = _generate_uuid(999999, 99, 888888, 777777)
        assert 0 <= result < 2**64

    def test_defaults(self):
        result = _generate_uuid(1)
        assert isinstance(result, int)


class TestDisplayName:
    def test_success_no_indicator(self):
        assert _display_name("build", "success") == "build"

    def test_failure_indicator(self):
        assert _display_name("build", "failure") == "\u274c build"

    def test_cancelled_indicator(self):
        assert _display_name("build", "cancelled") == "\U0001f6ab build"

    def test_in_progress_no_indicator(self):
        assert _display_name("build", "in_progress") == "build"

    def test_unknown_conclusion_no_indicator(self):
        assert _display_name("build", "something_else") == "build"


class TestBuildFlowMaps:
    def _make_job(self, name, conclusion="success"):
        return {"name": name, "conclusion": conclusion}

    def test_simple_dependency(self):
        attempts = {
            1: {"jobs": [self._make_job("build"), self._make_job("test")]},
        }
        deps = {"test": ["build"]}
        incoming, outgoing = _build_flow_maps(attempts, deps, run_id=100)

        assert ("test", 1) in incoming
        assert ("build", 1) in outgoing
        assert incoming[("test", 1)] == outgoing[("build", 1)]

    def test_no_dependencies(self):
        attempts = {
            1: {"jobs": [self._make_job("build")]},
        }
        incoming, outgoing = _build_flow_maps(attempts, {}, run_id=100)
        assert incoming == {}
        assert outgoing == {}

    def test_cross_attempt_flow(self):
        """Dependency ran in attempt 1, dependent re-ran in attempt 2."""
        attempts = {
            1: {"jobs": [self._make_job("build"), self._make_job("test")]},
            2: {"jobs": [self._make_job("test")]},
        }
        deps = {"test": ["build"]}
        incoming, outgoing = _build_flow_maps(attempts, deps, run_id=100)

        assert ("build", 1) in outgoing
        assert ("test", 1) in incoming
        assert ("test", 2) in incoming

    def test_skipped_jobs_excluded(self):
        attempts = {
            1: {"jobs": [self._make_job("build"), self._make_job("skip", "skipped")]},
        }
        deps = {"skip": ["build"]}
        incoming, outgoing = _build_flow_maps(attempts, deps, run_id=100)
        assert ("skip", 1) not in incoming

    def test_missing_dependency_no_flow(self):
        """If the dependency job doesn't exist, no flow is created."""
        attempts = {
            1: {"jobs": [self._make_job("test")]},
        }
        deps = {"test": ["nonexistent"]}
        incoming, outgoing = _build_flow_maps(attempts, deps, run_id=100)
        assert incoming == {}
        assert outgoing == {}

    def test_multiple_dependencies(self):
        attempts = {
            1: {"jobs": [self._make_job("build"), self._make_job("lint"), self._make_job("test")]},
        }
        deps = {"test": ["build", "lint"]}
        incoming, outgoing = _build_flow_maps(attempts, deps, run_id=100)
        assert len(incoming[("test", 1)]) == 2
        assert ("build", 1) in outgoing
        assert ("lint", 1) in outgoing


def _make_job(name, created_at, started_at, completed_at, conclusion="success", steps=None):
    return {
        "id": hash(name) % 10000,
        "name": name,
        "created_at": created_at,
        "started_at": started_at,
        "completed_at": completed_at,
        "conclusion": conclusion,
        "runner_name": "runner-1",
        "runner_id": 1,
        "html_url": f"https://github.com/test/test/actions/runs/1/job/{hash(name) % 10000}",
        "steps": steps or [
            {
                "name": "Checkout",
                "started_at": started_at,
                "completed_at": completed_at,
                "conclusion": conclusion,
            },
        ],
    }


def _make_run(run_id=1, attempt=1, run_number=42):
    return {
        "id": run_id,
        "run_attempt": attempt,
        "run_number": run_number,
        "display_title": "Test Workflow",
    }


class TestBuildTrace:
    def test_single_job_single_attempt(self):
        job = _make_job("build", "2024-01-01T00:00:00Z", "2024-01-01T00:00:10Z", "2024-01-01T00:01:00Z")
        attempts = {1: {"run": _make_run(), "jobs": [job]}}
        trace = build_trace(attempts, {}, _make_run())

        assert len(trace.packet) > 0
        names = [p.track_event.name for p in trace.packet if p.track_event.name]
        assert "build" in names
        assert "Waiting for runner" in names
        assert "Running" in names
        assert "Checkout" in names

    def test_skipped_job_excluded(self):
        job = _make_job("build", "2024-01-01T00:00:00Z", "2024-01-01T00:00:10Z", "2024-01-01T00:01:00Z", conclusion="skipped")
        attempts = {1: {"run": _make_run(), "jobs": [job]}}
        trace = build_trace(attempts, {}, _make_run())

        names = [p.track_event.name for p in trace.packet if p.track_event.name]
        assert "build" not in names

    def test_failure_indicator_in_name(self):
        job = _make_job("build", "2024-01-01T00:00:00Z", "2024-01-01T00:00:10Z", "2024-01-01T00:01:00Z", conclusion="failure")
        attempts = {1: {"run": _make_run(), "jobs": [job]}}
        trace = build_trace(attempts, {}, _make_run())

        names = [p.track_event.name for p in trace.packet if p.track_event.name]
        assert any("\u274c" in n for n in names)

    def test_multiple_attempts_separate_process_tracks(self):
        job1 = _make_job("build", "2024-01-01T00:00:00Z", "2024-01-01T00:00:10Z", "2024-01-01T00:01:00Z")
        job2 = _make_job("build", "2024-01-01T01:00:00Z", "2024-01-01T01:00:10Z", "2024-01-01T01:01:00Z")
        attempts = {
            1: {"run": _make_run(attempt=1), "jobs": [job1]},
            2: {"run": _make_run(attempt=2), "jobs": [job2]},
        }
        trace = build_trace(attempts, {}, _make_run())

        process_names = [
            p.track_descriptor.process.process_name
            for p in trace.packet
            if p.track_descriptor.process.process_name
        ]
        assert len(process_names) == 2
        assert "attempt 1" in process_names[0]
        assert "attempt 2" in process_names[1]

    def test_dependency_flows_present(self):
        build = _make_job("build", "2024-01-01T00:00:00Z", "2024-01-01T00:00:10Z", "2024-01-01T00:01:00Z")
        test = _make_job("test", "2024-01-01T00:00:00Z", "2024-01-01T00:01:10Z", "2024-01-01T00:02:00Z")
        attempts = {1: {"run": _make_run(), "jobs": [build, test]}}
        deps = {"test": ["build"]}
        trace = build_trace(attempts, deps, _make_run())

        flow_ids = []
        terminating_ids = []
        for p in trace.packet:
            flow_ids.extend(p.track_event.flow_ids)
            terminating_ids.extend(p.track_event.terminating_flow_ids)

        assert len(flow_ids) > 0
        assert len(terminating_ids) > 0
        assert set(flow_ids) == set(terminating_ids)

    def test_debug_annotations_on_job(self):
        job = _make_job("build", "2024-01-01T00:00:00Z", "2024-01-01T00:00:10Z", "2024-01-01T00:01:00Z")
        attempts = {1: {"run": _make_run(), "jobs": [job]}}
        trace = build_trace(attempts, {}, _make_run())

        annotations = {}
        for p in trace.packet:
            for ann in p.track_event.debug_annotations:
                annotations[ann.name] = ann.string_value

        assert "conclusion" in annotations
        assert annotations["conclusion"] == "success"
        assert "url" in annotations

    def test_multiple_steps(self):
        steps = [
            {"name": "Checkout", "started_at": "2024-01-01T00:00:10Z", "completed_at": "2024-01-01T00:00:20Z", "conclusion": "success"},
            {"name": "Build", "started_at": "2024-01-01T00:00:20Z", "completed_at": "2024-01-01T00:00:50Z", "conclusion": "success"},
            {"name": "Test", "started_at": "2024-01-01T00:00:50Z", "completed_at": "2024-01-01T00:01:00Z", "conclusion": "failure"},
        ]
        job = _make_job("ci", "2024-01-01T00:00:00Z", "2024-01-01T00:00:10Z", "2024-01-01T00:01:00Z", steps=steps)
        attempts = {1: {"run": _make_run(), "jobs": [job]}}
        trace = build_trace(attempts, {}, _make_run())

        names = [p.track_event.name for p in trace.packet if p.track_event.name]
        assert "Checkout" in names
        assert "Build" in names
        assert any("Test" in n for n in names)

    def test_empty_attempts(self):
        trace = build_trace({}, {}, _make_run())
        assert len(trace.packet) == 0
