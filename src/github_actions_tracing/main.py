import base64
import json
import re
import threading
import webbrowser
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

import requests
import yaml
from google.protobuf.json_format import MessageToDict
from requests.structures import CaseInsensitiveDict
from watcloud_utils.typer import app

from vendor.generated import perfetto_trace_pb2

from ._version import __version__

@app.command()
def version():
    """
    Print the version of the tool.
    """
    return f"GitHub Actions Tracing version {__version__}"


def generate_uuid(workflow_run_id, attempt_number=-1, job_id=-1, step_id=-1):
    """
    Generate a unique 64-bit identifier for a given workflow, attempt, job or step.
    """
    return hash(f"{workflow_run_id}_{attempt_number}_{job_id}_{step_id}") % (2**64)


# Derived from https://github.com/LiluSoft/Sysview-Perfetto-Converter/blob/2d661c5da6513412a9f793bd97e175287d95b246/perfetto_writer.py#L203
def trace_to_json(trace):
    return json.dumps(MessageToDict(trace))


_OPENER_HTML = (Path(__file__).parent / "perfetto_opener.html").read_text()


def open_in_perfetto(trace_bytes: bytes, title: str):
    html = _OPENER_HTML.replace("{{TRACE_TITLE}}", title).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/trace":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                self.wfile.write(trace_bytes)
            elif self.path == "/shutdown":
                self.send_response(200)
                self.end_headers()
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(html)

        def do_POST(self):
            if self.path == "/shutdown":
                self.send_response(200)
                self.end_headers()
                threading.Thread(target=self.server.shutdown, daemon=True).start()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    print(f"Opening http://127.0.0.1:{port} — click the button to send the trace to Perfetto UI")
    webbrowser.open(f"http://127.0.0.1:{port}")
    server.serve_forever()
    server.server_close()


def run_graphql_query(query, token):
    url = "https://api.github.com/graphql"
    headers = CaseInsensitiveDict()
    headers["Authorization"] = f"Bearer {token}"
    headers["Content-Type"] = "application/json"
    response = requests.post(url, headers=headers, json={"query": query})
    response.raise_for_status()
    return response.json()


def _parse_workflow_jobs(data):
    """
    Parse a workflow YAML string and return the raw jobs dict.
    """
    try:
        workflow = yaml.safe_load(data)
    except yaml.YAMLError as e:
        raise ValueError(f"Failed to parse workflow YAML: {e}")
    return workflow.get("jobs", {})


def get_dependencies(data):
    """
    Retrieve workflow job dependencies from UTF-8 decoded file content.
    """
    jobs = _parse_workflow_jobs(data)
    dependencies = {}

    for job, config in jobs.items():
        name = config.get("name", job)
        needs = config.get("needs", [])
        needs = [needs] if not isinstance(needs, list) else needs
        dependencies[name] = [jobs[n].get("name", n) for n in needs]

    return dependencies


def _expand_matrix_names(job_name, config):
    """
    Expand a job name with its matrix combinations. GitHub names matrix
    jobs as "<job> (<val1>, <val2>, ...)" using the values from each
    matrix include entry or the cartesian product of matrix keys.

    Returns a list of expanded names, or [job_name] if no matrix.
    """
    strategy = config.get("strategy")
    if not strategy or "matrix" not in strategy:
        return [job_name]

    matrix = strategy["matrix"]
    includes = matrix.get("include")
    if includes:
        combos = includes
    else:
        keys = [k for k in matrix if k not in ("include", "exclude")]
        if not keys:
            return [job_name]
        import itertools
        combos = [dict(zip(keys, vals)) for vals in itertools.product(*(matrix[k] for k in keys))]

    return [f"{job_name} ({', '.join(str(v) for v in combo.values())})" for combo in combos]


def _resolve_reusable_workflow_deps(jobs, owner, repo, ref, headers):
    """
    Fetch reusable (called) workflows and merge their internal job
    dependencies into the parent dependency map. Jobs inside a called
    workflow appear in the GitHub API as "<caller> / <child_job>", so we
    prefix accordingly.

    Also expands parent-level dependencies on a caller job (e.g.
    Check-LS-Build -> Build-LS) to point at the leaf jobs inside the
    called workflow, since there is no single API job named "Build-LS".

    Matrix jobs are expanded into their individual variants so that flow
    arrows connect to the actual API job names.
    """
    dependencies = {}
    caller_to_children = {}
    # Maps a base name to its matrix-expanded names for dependency expansion
    matrix_expansions = {}

    for job_key, config in jobs.items():
        caller_name = config.get("name", job_key)
        needs = config.get("needs", [])
        needs = [needs] if not isinstance(needs, list) else needs
        resolved_needs = [jobs[n].get("name", n) for n in needs]

        if "uses" not in config:
            dependencies[caller_name] = resolved_needs
            continue

        uses = config["uses"]
        if not uses.startswith("./"):
            dependencies[caller_name] = resolved_needs
            continue

        workflow_path = uses[2:]
        try:
            content_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{workflow_path}?ref={ref}"
            resp = requests.get(content_url, headers=headers)
            resp.raise_for_status()
            child_content = base64.b64decode(resp.json()["content"]).decode("utf-8")
            child_jobs = _parse_workflow_jobs(child_content)
        except Exception:
            dependencies[caller_name] = resolved_needs
            continue

        child_names = {}
        child_deps = {}
        child_expanded = {}
        for child_key, child_config in child_jobs.items():
            child_name = child_config.get("name", child_key)
            child_names[child_key] = child_name
            child_needs = child_config.get("needs", [])
            child_needs = [child_needs] if not isinstance(child_needs, list) else child_needs
            child_deps[child_key] = child_needs
            expanded = _expand_matrix_names(child_name, child_config)
            child_expanded[child_key] = expanded
            if len(expanded) > 1:
                matrix_expansions[f"{caller_name} / {child_name}"] = [
                    f"{caller_name} / {e}" for e in expanded
                ]

        depended_on = set()
        for child_key in child_jobs:
            for variant in child_expanded[child_key]:
                prefixed = f"{caller_name} / {variant}"

                child_resolved = []
                for n in child_deps[child_key]:
                    depended_on.add(n)
                    for dep_variant in child_expanded[n]:
                        child_resolved.append(f"{caller_name} / {dep_variant}")

                if not child_resolved:
                    child_resolved = list(resolved_needs)
                dependencies[prefixed] = child_resolved

        leaf_jobs = [
            f"{caller_name} / {variant}"
            for k in child_jobs
            if k not in depended_on
            for variant in child_expanded[k]
        ]
        caller_to_children[caller_name] = leaf_jobs

    for name, needs in dependencies.items():
        expanded = []
        for dep in needs:
            if dep in caller_to_children:
                expanded.extend(caller_to_children[dep])
            elif dep in matrix_expansions:
                expanded.extend(matrix_expansions[dep])
            else:
                expanded.append(dep)
        dependencies[name] = expanded

    return dependencies


def _fetch_attempt_jobs(base_run_url, attempt_number, headers):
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
    """
    Determine which attempt(s) each job actually ran in. When a workflow is
    re-run, the GitHub API returns carried-over jobs in later attempts with
    updated created_at but the same started_at/completed_at from the original
    attempt. We detect this by comparing started_at across attempts.

    A job that was re-run will have different started_at values across
    attempts and should appear in each attempt where it actually executed.
    A carried-over job keeps the same started_at and belongs only to the
    earliest attempt. Skipped jobs are ignored since they never actually ran.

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


@app.command()
def get_data(github_url, github_token=None):
    """
    Retrieve data from a GitHub Actions workflow run URL.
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

    # Fetch all attempts so we can assign each job to the attempt where it
    # actually ran. See README for details on the re-run timestamp problem.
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
        parent_jobs = _parse_workflow_jobs(decoded_content_data)
        dependencies_data = _resolve_reusable_workflow_deps(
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


def to_ns(iso):
    """
    Convert an ISO 8601 timestamp to nanoseconds since the Unix epoch.
    """
    return int(datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").timestamp() * 1e9)


# A trusted packet sequence ID is required to identify the thread that's generating
# the trace events. Since we are not using multiple threads, we set it to an arbitrary
# value.
# Discussion: https://github.com/google/perfetto/issues/124
TRUSTED_PACKET_SEQUENCE_ID = 42

_CONCLUSION_INDICATORS = {
    "success": "",
    "failure": "\u274c",
    "cancelled": "\U0001F6AB",
}


def _add_attempt_to_trace(trace, attempt_run, jobs, dependencies, attempt_uuid, attempt_pid, incoming_flows, outgoing_flows):
    jobs = sorted(jobs, key=lambda job: job["created_at"])
    attempt_num = attempt_run["run_attempt"]

    for job_i, job in enumerate(jobs):
        if job["conclusion"] in ["skipped"]:
            continue

        job_create_ns = to_ns(job["created_at"])
        job_end_ns = to_ns(job["completed_at"])

        first_step = job["steps"][0] if job["steps"] else None
        job_start_ns = min(
            to_ns(job["started_at"]),
            to_ns(first_step["started_at"]) if first_step else to_ns(job["started_at"]),
        )

        job_uuid = generate_uuid(
            attempt_run["id"], attempt_run["run_attempt"], job["id"]
        )
        job_descriptor_packet = trace.packet.add()
        job_descriptor_packet.trusted_packet_sequence_id = TRUSTED_PACKET_SEQUENCE_ID
        job_descriptor_packet.track_descriptor.uuid = job_uuid
        job_descriptor_packet.track_descriptor.parent_uuid = attempt_uuid
        job_descriptor_packet.track_descriptor.thread.pid = attempt_pid
        job_descriptor_packet.track_descriptor.thread.tid = job_i
        job_descriptor_packet.track_descriptor.thread.thread_name = (
            f"{job['runner_name']} ({job['runner_id']})"
        )

        job_create_packet = trace.packet.add()
        job_create_packet.trusted_packet_sequence_id = TRUSTED_PACKET_SEQUENCE_ID
        job_create_packet.timestamp = job_create_ns
        job_create_packet.track_event.track_uuid = job_uuid
        job_create_packet.track_event.type = (
            perfetto_trace_pb2.TrackEvent.Type.TYPE_SLICE_BEGIN
        )
        job_conclusion = job.get("conclusion") or "in_progress"
        job_indicator = _CONCLUSION_INDICATORS.get(job_conclusion, "")
        job_display_name = f"{job_indicator} {job['name']}" if job_indicator else job["name"]
        job_create_packet.track_event.name = job_display_name
        job_create_packet.track_event.categories.extend(["job", "slice"])

        conclusion_annotation = job_create_packet.track_event.debug_annotations.add()
        conclusion_annotation.name = "conclusion"
        conclusion_annotation.string_value = job_conclusion

        url_annotation = job_create_packet.track_event.debug_annotations.add()
        url_annotation.name = "url"
        url_annotation.string_value = job.get("html_url", "")

        for flow_uuid in incoming_flows.get((job["name"], attempt_num), []):
            job_create_packet.track_event.terminating_flow_ids.append(flow_uuid)

        job_waiting_start_packet = trace.packet.add()
        job_waiting_start_packet.trusted_packet_sequence_id = TRUSTED_PACKET_SEQUENCE_ID
        job_waiting_start_packet.timestamp = job_create_ns
        job_waiting_start_packet.track_event.track_uuid = job_uuid
        job_waiting_start_packet.track_event.type = (
            perfetto_trace_pb2.TrackEvent.Type.TYPE_SLICE_BEGIN
        )
        job_waiting_start_packet.track_event.name = "Waiting for runner"
        job_waiting_start_packet.track_event.categories.extend(["job", "slice"])

        job_waiting_end_packet = trace.packet.add()
        job_waiting_end_packet.trusted_packet_sequence_id = TRUSTED_PACKET_SEQUENCE_ID
        job_waiting_end_packet.timestamp = job_start_ns
        job_waiting_end_packet.track_event.track_uuid = job_uuid
        job_waiting_end_packet.track_event.type = (
            perfetto_trace_pb2.TrackEvent.Type.TYPE_SLICE_END
        )

        job_running_packet = trace.packet.add()
        job_running_packet.trusted_packet_sequence_id = TRUSTED_PACKET_SEQUENCE_ID
        job_running_packet.timestamp = job_start_ns
        job_running_packet.track_event.track_uuid = job_uuid
        job_running_packet.track_event.type = (
            perfetto_trace_pb2.TrackEvent.Type.TYPE_SLICE_BEGIN
        )
        job_running_packet.track_event.name = "Running"
        job_running_packet.track_event.categories.extend(["job", "instant"])

        for step in job["steps"]:
            step_start_ns = to_ns(step["started_at"])
            step_end_ns = to_ns(step["completed_at"])

            step_start_packet = trace.packet.add()
            step_start_packet.trusted_packet_sequence_id = TRUSTED_PACKET_SEQUENCE_ID
            step_start_packet.timestamp = step_start_ns
            step_start_packet.track_event.track_uuid = job_uuid
            step_start_packet.track_event.type = (
                perfetto_trace_pb2.TrackEvent.Type.TYPE_SLICE_BEGIN
            )
            step_conclusion_val = step.get("conclusion") or "in_progress"
            step_indicator = _CONCLUSION_INDICATORS.get(step_conclusion_val, "")
            step_display_name = f"{step_indicator} {step['name']}" if step_indicator else step["name"]
            step_start_packet.track_event.name = step_display_name
            step_start_packet.track_event.categories.extend(["step", "slice"])

            step_conclusion = step_start_packet.track_event.debug_annotations.add()
            step_conclusion.name = "conclusion"
            step_conclusion.string_value = step_conclusion_val

            step_end_packet = trace.packet.add()
            step_end_packet.trusted_packet_sequence_id = TRUSTED_PACKET_SEQUENCE_ID
            step_end_packet.timestamp = step_end_ns
            step_end_packet.track_event.track_uuid = job_uuid
            step_end_packet.track_event.type = (
                perfetto_trace_pb2.TrackEvent.Type.TYPE_SLICE_END
            )

        job_running_end_packet = trace.packet.add()
        job_running_end_packet.trusted_packet_sequence_id = TRUSTED_PACKET_SEQUENCE_ID
        job_running_end_packet.timestamp = job_end_ns
        job_running_end_packet.track_event.track_uuid = job_uuid
        job_running_end_packet.track_event.type = (
            perfetto_trace_pb2.TrackEvent.Type.TYPE_SLICE_END
        )

        job_end_packet = trace.packet.add()
        job_end_packet.trusted_packet_sequence_id = TRUSTED_PACKET_SEQUENCE_ID
        job_end_packet.timestamp = job_end_ns
        job_end_packet.track_event.track_uuid = job_uuid
        job_end_packet.track_event.type = (
            perfetto_trace_pb2.TrackEvent.Type.TYPE_SLICE_END
        )

        for flow_uuid in outgoing_flows.get((job["name"], attempt_num), []):
            job_end_packet.track_event.flow_ids.append(flow_uuid)


@app.command()
def create_trace_file(
    data=None,
    data_json=None,
    output_file="github_actions.perfetto-trace",
    output_debug_json=None,
    perfetto: bool = False,
):
    """
    Create a Perfetto trace file from the given data.

    References:
    - https://perfetto.dev/docs/reference/synthetic-track-event
    """
    if not data:
        with open(data_json) as f:
            data = json.load(f)

    attempts = data.get("attempts")
    if not attempts:
        attempts = {
            data["run"]["run_attempt"]: {
                "run": data["run"],
                "jobs": data["jobs"],
            }
        }
    else:
        attempts = {int(k): v for k, v in attempts.items()}

    trace = perfetto_trace_pb2.Trace()

    # Build a map of which attempts each job appears in (non-skipped only)
    job_attempts = {}
    for attempt_num in sorted(attempts.keys()):
        for job in attempts[attempt_num]["jobs"]:
            if job.get("conclusion") != "skipped":
                job_attempts.setdefault(job["name"], []).append(attempt_num)

    # Build attempt-aware flow maps. For each (dependency, dependent) pair,
    # we find the latest attempt the dependency runs in that is <= the
    # dependent's attempt, and create a flow connecting those specific
    # attempt instances.
    # incoming_flows: (job_name, attempt_num) -> [flow_uuids to terminate]
    # outgoing_flows: (job_name, attempt_num) -> [flow_uuids to emit]
    incoming_flows = {}
    outgoing_flows = {}
    for dependent, dep_list in data["dependencies"].items():
        for dep_attempt in job_attempts.get(dependent, []):
            for dependency in dep_list:
                src_attempts = job_attempts.get(dependency, [])
                src_attempt = max(
                    (a for a in src_attempts if a <= dep_attempt),
                    default=None,
                )
                if src_attempt is None:
                    continue
                flow_uuid = generate_uuid(
                    data["run"]["id"], src_attempt, dep_attempt,
                    hash(f"{dependency}_{dependent}") % (2**32),
                )
                outgoing_flows.setdefault((dependency, src_attempt), []).append(flow_uuid)
                incoming_flows.setdefault((dependent, dep_attempt), []).append(flow_uuid)

    for attempt_num in sorted(attempts.keys()):
        attempt_data = attempts[attempt_num]
        attempt_run = attempt_data["run"]
        attempt_jobs = attempt_data["jobs"]

        attempt_uuid = generate_uuid(attempt_run["id"], attempt_num)
        attempt_pid = attempt_run["run_number"] * 100 + attempt_num

        attempt_process_packet = trace.packet.add()
        attempt_process_packet.sequence_flags = (
            perfetto_trace_pb2.TracePacket.SequenceFlags.SEQ_INCREMENTAL_STATE_CLEARED
        )
        attempt_process_packet.trusted_packet_sequence_id = TRUSTED_PACKET_SEQUENCE_ID
        attempt_process_packet.track_descriptor.uuid = attempt_uuid
        attempt_process_packet.track_descriptor.process.pid = attempt_pid
        attempt_process_packet.track_descriptor.process.process_name = (
            f"{attempt_run['display_title']} run {attempt_run['id']} attempt {attempt_num} - "
        )

        _add_attempt_to_trace(
            trace, attempt_run, attempt_jobs, data["dependencies"],
            attempt_uuid, attempt_pid, incoming_flows, outgoing_flows,
        )

    if output_debug_json:
        with open(output_debug_json, "w") as f:
            f.write(trace_to_json(trace))
        print(f"Trace Debug JSON written to {output_debug_json}")

    trace_bytes = trace.SerializeToString()

    with open(output_file, "wb") as f:
        f.write(trace_bytes)

    print(
        f"Trace file written to {output_file}. You can view it using the Perfetto UI (https://ui.perfetto.dev/)."
    )

    if perfetto:
        title = f"{data['run']['display_title']} run {data['run']['id']} attempt {data['run']['run_attempt']}"
        open_in_perfetto(trace_bytes, title)


@app.command()
def generate_trace(
    github_url,
    github_token=None,
    output_file="github_actions.perfetto-trace",
    output_debug_json=None,
    perfetto: bool = False,
):
    """
    Generate a Perfetto trace file from a GitHub Actions workflow run URL.
    """

    try:
        print(f"Fething data from {github_url}")
        data = get_data(github_url, github_token)
        print("Creating trace file")
        create_trace_file(
            data=data, output_file=output_file, output_debug_json=output_debug_json, perfetto=perfetto,
        )
    except requests.exceptions.RequestException as e:
        print(f"Network error: {e}")
        raise
    except ValueError as e:
        print(f"Input error: {e}")
        raise
    except Exception as e:
        print(f"Unexpected error: {e}")
        raise


if __name__ == "__main__":
    app()
