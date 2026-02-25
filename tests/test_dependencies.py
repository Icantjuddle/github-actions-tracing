import pytest

from github_actions_tracing.dependencies import (
    _normalize_needs,
    parse_workflow_jobs,
    get_dependencies,
    _expand_matrix_names,
)


class TestNormalizeNeeds:
    def test_list_passthrough(self):
        assert _normalize_needs(["a", "b"]) == ["a", "b"]

    def test_empty_list(self):
        assert _normalize_needs([]) == []

    def test_single_string(self):
        assert _normalize_needs("build") == ["build"]

    def test_none(self):
        assert _normalize_needs(None) == []

    def test_empty_string(self):
        assert _normalize_needs("") == []


class TestParseWorkflowJobs:
    def test_basic(self):
        yaml_str = "jobs:\n  build:\n    runs-on: ubuntu-latest\n"
        jobs = parse_workflow_jobs(yaml_str)
        assert "build" in jobs

    def test_no_jobs_key(self):
        assert parse_workflow_jobs("on: push\n") == {}

    def test_invalid_yaml(self):
        with pytest.raises(ValueError, match="Failed to parse"):
            parse_workflow_jobs(":\n  - :\n  invalid: [")

    def test_multiple_jobs(self):
        yaml_str = """
jobs:
  build:
    runs-on: ubuntu-latest
  test:
    runs-on: ubuntu-latest
  deploy:
    runs-on: ubuntu-latest
"""
        jobs = parse_workflow_jobs(yaml_str)
        assert set(jobs.keys()) == {"build", "test", "deploy"}


class TestGetDependencies:
    def test_no_dependencies(self):
        yaml_str = """
jobs:
  build:
    runs-on: ubuntu-latest
  test:
    runs-on: ubuntu-latest
"""
        deps = get_dependencies(yaml_str)
        assert deps == {"build": [], "test": []}

    def test_single_string_needs(self):
        yaml_str = """
jobs:
  build:
    runs-on: ubuntu-latest
  test:
    runs-on: ubuntu-latest
    needs: build
"""
        deps = get_dependencies(yaml_str)
        assert deps["test"] == ["build"]

    def test_list_needs(self):
        yaml_str = """
jobs:
  build:
    runs-on: ubuntu-latest
  lint:
    runs-on: ubuntu-latest
  test:
    runs-on: ubuntu-latest
    needs: [build, lint]
"""
        deps = get_dependencies(yaml_str)
        assert set(deps["test"]) == {"build", "lint"}

    def test_uses_display_names(self):
        yaml_str = """
jobs:
  build:
    name: Build Project
    runs-on: ubuntu-latest
  test:
    name: Run Tests
    runs-on: ubuntu-latest
    needs: build
"""
        deps = get_dependencies(yaml_str)
        assert "Run Tests" in deps
        assert deps["Run Tests"] == ["Build Project"]

    def test_chain_dependencies(self):
        yaml_str = """
jobs:
  build:
    runs-on: ubuntu-latest
  test:
    runs-on: ubuntu-latest
    needs: build
  deploy:
    runs-on: ubuntu-latest
    needs: test
"""
        deps = get_dependencies(yaml_str)
        assert deps["build"] == []
        assert deps["test"] == ["build"]
        assert deps["deploy"] == ["test"]


class TestExpandMatrixNames:
    def test_no_strategy(self):
        assert _expand_matrix_names("build", {"runs-on": "ubuntu-latest"}) == ["build"]

    def test_no_matrix_in_strategy(self):
        assert _expand_matrix_names("build", {"strategy": {}}) == ["build"]

    def test_include_entries(self):
        config = {
            "strategy": {
                "matrix": {
                    "include": [
                        {"os": "ubuntu", "version": "20.04"},
                        {"os": "ubuntu", "version": "22.04"},
                    ]
                }
            }
        }
        result = _expand_matrix_names("build", config)
        assert result == ["build (ubuntu, 20.04)", "build (ubuntu, 22.04)"]

    def test_cartesian_product(self):
        config = {
            "strategy": {
                "matrix": {
                    "os": ["ubuntu", "windows"],
                    "node": [16, 18],
                }
            }
        }
        result = _expand_matrix_names("test", config)
        assert len(result) == 4
        assert "test (ubuntu, 16)" in result
        assert "test (ubuntu, 18)" in result
        assert "test (windows, 16)" in result
        assert "test (windows, 18)" in result

    def test_empty_matrix_keys(self):
        config = {"strategy": {"matrix": {"include": [], "exclude": []}}}
        assert _expand_matrix_names("build", config) == ["build"]

    def test_single_value_matrix(self):
        config = {
            "strategy": {
                "matrix": {
                    "os": ["ubuntu"],
                }
            }
        }
        result = _expand_matrix_names("build", config)
        assert result == ["build (ubuntu)"]
