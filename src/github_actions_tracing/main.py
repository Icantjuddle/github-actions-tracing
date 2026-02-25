"""CLI entry point for github-actions-tracing.

Provides commands to fetch GitHub Actions workflow data, build Perfetto
trace files, and optionally open them directly in the Perfetto UI.
"""

import json

from watcloud_utils.typer import app

from ._version import __version__
from .github import get_data
from .perfetto import open_in_perfetto
from .trace import build_trace, trace_to_json


@app.command()
def version():
    """Print the version of the tool."""
    return f"GitHub Actions Tracing version {__version__}"


@app.command()
def create_trace_file(
    data=None,
    data_json=None,
    output_file="github_actions.perfetto-trace",
    output_debug_json=None,
    perfetto: bool = False,
):
    """Create a Perfetto trace file from workflow run data.

    Accepts either a data dict (when called programmatically) or a path
    to a JSON file via data_json. Builds the trace protobuf, writes it
    to disk, and optionally opens it in Perfetto UI.

    Reference: https://perfetto.dev/docs/reference/synthetic-track-event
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

    trace = build_trace(attempts, data["dependencies"], data["run"])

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
    """Generate a Perfetto trace file from a GitHub Actions workflow run URL.

    Fetches workflow data from the GitHub API and creates a trace file.
    Use --perfetto to open the result directly in Perfetto UI.
    """
    print(f"Fetching data from {github_url}")
    data = get_data(github_url, github_token)
    print("Creating trace file")
    create_trace_file(
        data=data, output_file=output_file, output_debug_json=output_debug_json, perfetto=perfetto,
    )


if __name__ == "__main__":
    app()
