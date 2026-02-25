"""Perfetto trace construction from GitHub Actions workflow data.

Converts GitHub Actions job/step timing data into Perfetto protobuf
trace packets. Each workflow attempt becomes a process track, each job
becomes a thread track with "Waiting for runner" and "Running" sub-slices,
and each step becomes a nested slice within the running phase.
"""

import json
from datetime import datetime

from google.protobuf.json_format import MessageToDict

from vendor.generated import perfetto_trace_pb2

# A trusted packet sequence ID is required to identify the thread generating
# trace events. Since we use a single logical sequence, this is arbitrary.
# See: https://github.com/google/perfetto/issues/124
_TRUSTED_PACKET_SEQUENCE_ID = 42

_CONCLUSION_INDICATORS = {
    "success": "",
    "failure": "\u274c",
    "cancelled": "\U0001F6AB",
}

_SLICE_BEGIN = perfetto_trace_pb2.TrackEvent.Type.TYPE_SLICE_BEGIN
_SLICE_END = perfetto_trace_pb2.TrackEvent.Type.TYPE_SLICE_END


def _to_ns(iso):
    """Convert an ISO 8601 timestamp to nanoseconds since the Unix epoch."""
    return int(datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").timestamp() * 1e9)


def _generate_uuid(workflow_run_id, attempt_number=-1, job_id=-1, step_id=-1):
    """Generate a unique 64-bit identifier for a trace element.

    Uses a deterministic hash so the same inputs always produce the same
    UUID, which is needed for cross-attempt flow connections.
    """
    return hash(f"{workflow_run_id}_{attempt_number}_{job_id}_{step_id}") % (2**64)


def trace_to_json(trace):
    """Serialize a Perfetto Trace protobuf to a JSON string for debugging."""
    return json.dumps(MessageToDict(trace))


def _display_name(name, conclusion):
    """Build a display name with a conclusion indicator prefix if applicable."""
    indicator = _CONCLUSION_INDICATORS.get(conclusion, "")
    return f"{indicator} {name}" if indicator else name


def _add_slice_begin(trace, track_uuid, timestamp_ns, name=None, categories=None, annotations=None):
    """Add a TYPE_SLICE_BEGIN packet to the trace.

    This is the common pattern used for starting job slices, step slices,
    and phase slices (waiting/running). Optional name, categories, and
    debug annotations can be attached.

    Returns the packet so callers can append flow IDs or other fields.
    """
    packet = trace.packet.add()
    packet.trusted_packet_sequence_id = _TRUSTED_PACKET_SEQUENCE_ID
    packet.timestamp = timestamp_ns
    packet.track_event.track_uuid = track_uuid
    packet.track_event.type = _SLICE_BEGIN
    if name:
        packet.track_event.name = name
    if categories:
        packet.track_event.categories.extend(categories)
    if annotations:
        for key, value in annotations.items():
            ann = packet.track_event.debug_annotations.add()
            ann.name = key
            ann.string_value = value
    return packet


def _add_slice_end(trace, track_uuid, timestamp_ns):
    """Add a TYPE_SLICE_END packet to the trace.

    Returns the packet so callers can append flow IDs if needed.
    """
    packet = trace.packet.add()
    packet.trusted_packet_sequence_id = _TRUSTED_PACKET_SEQUENCE_ID
    packet.timestamp = timestamp_ns
    packet.track_event.track_uuid = track_uuid
    packet.track_event.type = _SLICE_END
    return packet


def _add_job_to_trace(trace, job, attempt_run, job_index, attempt_uuid, attempt_pid, attempt_num, incoming_flows, outgoing_flows):
    """Add all trace packets for a single job: descriptor, slices, steps, flows."""
    job_create_ns = _to_ns(job["created_at"])
    job_end_ns = _to_ns(job["completed_at"])

    first_step = job["steps"][0] if job["steps"] else None
    job_start_ns = min(
        _to_ns(job["started_at"]),
        _to_ns(first_step["started_at"]) if first_step else _to_ns(job["started_at"]),
    )

    job_uuid = _generate_uuid(attempt_run["id"], attempt_run["run_attempt"], job["id"])

    # Track descriptor — registers this job as a thread under the attempt process
    desc = trace.packet.add()
    desc.trusted_packet_sequence_id = _TRUSTED_PACKET_SEQUENCE_ID
    desc.track_descriptor.uuid = job_uuid
    desc.track_descriptor.parent_uuid = attempt_uuid
    desc.track_descriptor.thread.pid = attempt_pid
    desc.track_descriptor.thread.tid = job_index
    desc.track_descriptor.thread.thread_name = f"{job['runner_name']} ({job['runner_id']})"

    # Outermost job slice
    job_conclusion = job.get("conclusion") or "in_progress"
    job_packet = _add_slice_begin(
        trace, job_uuid, job_create_ns,
        name=_display_name(job["name"], job_conclusion),
        categories=["job", "slice"],
        annotations={"conclusion": job_conclusion, "url": job.get("html_url", "")},
    )
    for flow_uuid in incoming_flows.get((job["name"], attempt_num), []):
        job_packet.track_event.terminating_flow_ids.append(flow_uuid)

    # "Waiting for runner" sub-slice
    _add_slice_begin(trace, job_uuid, job_create_ns, name="Waiting for runner", categories=["job", "slice"])
    _add_slice_end(trace, job_uuid, job_start_ns)

    # "Running" sub-slice containing steps
    _add_slice_begin(trace, job_uuid, job_start_ns, name="Running", categories=["job", "instant"])

    for step in job["steps"]:
        step_conclusion = step.get("conclusion") or "in_progress"
        _add_slice_begin(
            trace, job_uuid, _to_ns(step["started_at"]),
            name=_display_name(step["name"], step_conclusion),
            categories=["step", "slice"],
            annotations={"conclusion": step_conclusion},
        )
        _add_slice_end(trace, job_uuid, _to_ns(step["completed_at"]))

    _add_slice_end(trace, job_uuid, job_end_ns)

    # Close outermost job slice
    end_packet = _add_slice_end(trace, job_uuid, job_end_ns)
    for flow_uuid in outgoing_flows.get((job["name"], attempt_num), []):
        end_packet.track_event.flow_ids.append(flow_uuid)


def _build_flow_maps(attempts, dependencies, run_id):
    """Build attempt-aware flow maps for dependency arrows.

    For each (dependency, dependent) pair, finds the latest attempt the
    dependency runs in that is <= the dependent's attempt, and creates a
    flow UUID connecting those specific attempt instances.

    Returns (incoming_flows, outgoing_flows) dicts keyed by
    (job_name, attempt_num) with lists of flow UUIDs as values.
    """
    job_attempts = {}
    for attempt_num in sorted(attempts.keys()):
        for job in attempts[attempt_num]["jobs"]:
            if job.get("conclusion") != "skipped":
                job_attempts.setdefault(job["name"], []).append(attempt_num)

    incoming_flows = {}
    outgoing_flows = {}
    for dependent, dep_list in dependencies.items():
        for dep_attempt in job_attempts.get(dependent, []):
            for dependency in dep_list:
                src_attempts = job_attempts.get(dependency, [])
                src_attempt = max(
                    (a for a in src_attempts if a <= dep_attempt),
                    default=None,
                )
                if src_attempt is None:
                    continue
                flow_uuid = _generate_uuid(
                    run_id, src_attempt, dep_attempt,
                    hash(f"{dependency}_{dependent}") % (2**32),
                )
                outgoing_flows.setdefault((dependency, src_attempt), []).append(flow_uuid)
                incoming_flows.setdefault((dependent, dep_attempt), []).append(flow_uuid)

    return incoming_flows, outgoing_flows


def build_trace(attempts, dependencies, run_data):
    """Build a complete Perfetto Trace protobuf from workflow attempt data.

    Creates a process track per attempt, with thread tracks for each job.
    Dependency flows connect jobs across attempts where applicable.

    Returns the Trace protobuf object.
    """
    trace = perfetto_trace_pb2.Trace()
    incoming_flows, outgoing_flows = _build_flow_maps(attempts, dependencies, run_data["id"])

    for attempt_num in sorted(attempts.keys()):
        attempt_data = attempts[attempt_num]
        attempt_run = attempt_data["run"]
        attempt_jobs = sorted(attempt_data["jobs"], key=lambda j: j["created_at"])

        attempt_uuid = _generate_uuid(attempt_run["id"], attempt_num)
        attempt_pid = attempt_run["run_number"] * 100 + attempt_num

        # Process track descriptor for this attempt
        proc = trace.packet.add()
        proc.sequence_flags = perfetto_trace_pb2.TracePacket.SequenceFlags.SEQ_INCREMENTAL_STATE_CLEARED
        proc.trusted_packet_sequence_id = _TRUSTED_PACKET_SEQUENCE_ID
        proc.track_descriptor.uuid = attempt_uuid
        proc.track_descriptor.process.pid = attempt_pid
        proc.track_descriptor.process.process_name = (
            f"{attempt_run['display_title']} run {attempt_run['id']} attempt {attempt_num} - "
        )

        job_index = 0
        for job in attempt_jobs:
            if job.get("conclusion") == "skipped":
                continue
            _add_job_to_trace(
                trace, job, attempt_run, job_index, attempt_uuid, attempt_pid,
                attempt_num, incoming_flows, outgoing_flows,
            )
            job_index += 1

    return trace
