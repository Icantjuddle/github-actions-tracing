"""GitHub API interactions for fetching workflow run data.

Handles URL parsing, authentication, fetching job data across multiple
attempts, and classifying jobs to the attempt where they actually ran.
"""

import base64
import re

import requests

from .dependencies import parse_workflow_jobs, resolve_reusable_workflow_deps


def _fetch_attempt_jobs(base_run_url, attempt_number, headers):
    """Fetch run metadata and job list for a single workflow attempt.

    Returns a (run_data, jobs_list) tuple. Both requests use per_page=100
    to ensure all jobs are returned in a single page for most workflows.
    """
    attempt_url = f"{base_run_url}/attempts/{attempt_number}"
    run_response = requests.get(attempt_url + "?per_page=100", headers=headers)
    run_response.raise_for_status()
    run_data = run_response.json()

    jobs_url = f"{attempt_url}/jobs"
    jobs_response = requests.get(jobs_url + "?per_page=100", headers=headers)
    jobs_response.raise_for_status()
    jobs_data = jobs_response.json().get("jobs", [])

    return run_data, jobs_data


def _classify_attempt_jobs(all_attempts_jobs):
    """Determine which attempt(s) each job actually ran in.

    When a workflow is re-run, the GitHub API returns carried-over jobs in
    later attempts with updated created_at but the same started_at /
    completed_at from the original attempt. We detect this by comparing
    started_at across attempts.

    A job that was re-run will have different started_at values across
    attempts and should appear in each attempt where it actually executed.
    A carried-over job keeps the same started_at and belongs only to the
    earliest attempt. Skipped jobs are ignored since they never ran.

    Returns a dict mapping job name to a set of attempt numbers.
    """
    result = {}
    seen_starts = {}
    for attempt_num in sorted(all_attempts_jobs.keys()):
        for job in all_attempts_jobs[attempt_num]:
            name = job["name"]
            if job.get("conclusion") == "skipped":
                continue
            started = job["started_at"]
            if name not in seen_starts or seen_starts[name] != started:
                seen_starts[name] = started
                result.setdefault(name, set()).add(attempt_num)
    return result


def get_data(github_url, github_token=None):
    """Fetch all data needed to build a trace from a GitHub Actions run URL.

    Parses the URL to extract owner/repo/run_id/attempt, fetches job data
    for every attempt up to the target, classifies jobs to their actual
    attempts, and resolves workflow dependencies from the YAML source.

    Returns a dict with keys: run, jobs, attempts, dependencies.
    """
    match = re.match(
        r"https://github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/actions/runs/(?P<run_id>\d+)(?:/attempts/(?P<attempt>\d+))?",
        github_url,
    )
    if not match:
        raise ValueError("Invalid GitHub Actions URL format")

    owner = match.group("owner")
    repo = match.group("repo")
    run_id = match.group("run_id")
    attempt = match.group("attempt")

    headers = {}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    base_run_url = f"https://api.github.com/repos/{owner}/{repo}/actions/runs/{run_id}"

    if attempt:
        target_attempt = int(attempt)
    else:
        run_response = requests.get(base_run_url + "?per_page=100", headers=headers)
        run_response.raise_for_status()
        target_attempt = run_response.json().get("run_attempt", 1)

    all_attempts_jobs = {}
    all_attempts_run_data = {}
    for attempt_num in range(1, target_attempt + 1):
        run_data, jobs_data = _fetch_attempt_jobs(base_run_url, attempt_num, headers)
        all_attempts_run_data[attempt_num] = run_data
        all_attempts_jobs[attempt_num] = jobs_data

    run_data = all_attempts_run_data[target_attempt]
    if not run_data:
        raise ValueError("Failed to retrieve workflow run data.")

    job_ownership = _classify_attempt_jobs(all_attempts_jobs)

    attempts = {}
    for attempt_num in range(1, target_attempt + 1):
        jobs_for_attempt = [
            job for job in all_attempts_jobs[attempt_num]
            if attempt_num in job_ownership.get(job["name"], set())
        ]
        if jobs_for_attempt:
            attempts[attempt_num] = {
                "run": all_attempts_run_data[attempt_num],
                "jobs": jobs_for_attempt,
            }

    ref = run_data["head_sha"]
    path = run_data["path"].split("@")[0] if "@" in run_data["path"] else run_data["path"]

    content_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={ref}"
    content_response = requests.get(content_url, headers=headers)

    try:
        content_response.raise_for_status()
        encoded_content_data = content_response.json().get("content")
        decoded_content_data = base64.b64decode(encoded_content_data).decode("utf-8")
        parent_jobs = parse_workflow_jobs(decoded_content_data)
        dependencies_data = resolve_reusable_workflow_deps(
            parent_jobs, owner, repo, ref, headers,
        )
    except Exception:
        dependencies_data = {}

    return {
        "run": run_data,
        "jobs": all_attempts_jobs[target_attempt],
        "attempts": attempts,
        "dependencies": dependencies_data,
    }
