from github_actions_tracing.github import _classify_attempt_jobs


class TestClassifyAttemptJobs:
    def test_single_attempt(self):
        jobs = {
            1: [
                {"name": "build", "started_at": "2024-01-01T00:00:00Z", "conclusion": "success"},
                {"name": "test", "started_at": "2024-01-01T00:05:00Z", "conclusion": "success"},
            ]
        }
        result = _classify_attempt_jobs(jobs)
        assert result == {"build": {1}, "test": {1}}

    def test_carried_over_job(self):
        """A job with the same started_at in both attempts was carried over, not re-run."""
        jobs = {
            1: [
                {"name": "build", "started_at": "2024-01-01T00:00:00Z", "conclusion": "success"},
                {"name": "test", "started_at": "2024-01-01T00:05:00Z", "conclusion": "failure"},
            ],
            2: [
                {"name": "build", "started_at": "2024-01-01T00:00:00Z", "conclusion": "success"},
                {"name": "test", "started_at": "2024-01-01T01:00:00Z", "conclusion": "success"},
            ],
        }
        result = _classify_attempt_jobs(jobs)
        assert result["build"] == {1}
        assert result["test"] == {1, 2}

    def test_all_jobs_rerun(self):
        """All jobs have different started_at in attempt 2, so all belong to both."""
        jobs = {
            1: [
                {"name": "build", "started_at": "2024-01-01T00:00:00Z", "conclusion": "failure"},
                {"name": "test", "started_at": "2024-01-01T00:05:00Z", "conclusion": "failure"},
            ],
            2: [
                {"name": "build", "started_at": "2024-01-01T01:00:00Z", "conclusion": "success"},
                {"name": "test", "started_at": "2024-01-01T01:05:00Z", "conclusion": "success"},
            ],
        }
        result = _classify_attempt_jobs(jobs)
        assert result["build"] == {1, 2}
        assert result["test"] == {1, 2}

    def test_skipped_jobs_ignored(self):
        jobs = {
            1: [
                {"name": "build", "started_at": "2024-01-01T00:00:00Z", "conclusion": "success"},
                {"name": "deploy", "started_at": "2024-01-01T00:00:00Z", "conclusion": "skipped"},
            ],
        }
        result = _classify_attempt_jobs(jobs)
        assert "build" in result
        assert "deploy" not in result

    def test_three_attempts(self):
        """Job fails in attempt 1 and 2, succeeds in 3. Carried-over job stays in attempt 1."""
        jobs = {
            1: [
                {"name": "stable", "started_at": "2024-01-01T00:00:00Z", "conclusion": "success"},
                {"name": "flaky", "started_at": "2024-01-01T00:05:00Z", "conclusion": "failure"},
            ],
            2: [
                {"name": "stable", "started_at": "2024-01-01T00:00:00Z", "conclusion": "success"},
                {"name": "flaky", "started_at": "2024-01-01T01:00:00Z", "conclusion": "failure"},
            ],
            3: [
                {"name": "stable", "started_at": "2024-01-01T00:00:00Z", "conclusion": "success"},
                {"name": "flaky", "started_at": "2024-01-01T02:00:00Z", "conclusion": "success"},
            ],
        }
        result = _classify_attempt_jobs(jobs)
        assert result["stable"] == {1}
        assert result["flaky"] == {1, 2, 3}

    def test_empty_attempts(self):
        assert _classify_attempt_jobs({}) == {}

    def test_skipped_across_attempts_not_counted(self):
        """Skipped jobs get new timestamps across attempts but should never be classified."""
        jobs = {
            1: [
                {"name": "conditional", "started_at": "2024-01-01T00:00:00Z", "conclusion": "skipped"},
            ],
            2: [
                {"name": "conditional", "started_at": "2024-01-01T01:00:00Z", "conclusion": "skipped"},
            ],
        }
        result = _classify_attempt_jobs(jobs)
        assert "conditional" not in result
