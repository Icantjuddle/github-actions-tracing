"""Workflow YAML parsing and job dependency resolution.

Parses GitHub Actions workflow YAML files to extract job dependency
graphs, expands matrix strategy combinations, and resolves dependencies
through reusable (called) workflows.
"""

import base64
import itertools

import requests
import yaml


def _normalize_needs(needs):
    """Normalize a job's 'needs' field to a list.

    GitHub Actions allows 'needs' to be either a single string or a list
    of strings. This helper ensures we always work with a list.
    """
    if isinstance(needs, list):
        return needs
    return [needs] if needs else []


def parse_workflow_jobs(data):
    """Parse a workflow YAML string and return the raw jobs dict.

    Raises ValueError if the YAML is malformed.
    """
    try:
        workflow = yaml.safe_load(data)
    except yaml.YAMLError as e:
        raise ValueError(f"Failed to parse workflow YAML: {e}")
    return workflow.get("jobs", {})


def get_dependencies(data):
    """Extract job dependency mapping from a workflow YAML string.

    Returns a dict mapping each job's display name to a list of its
    dependency display names, based on the 'needs' field in the YAML.
    """
    jobs = parse_workflow_jobs(data)
    dependencies = {}

    for job, config in jobs.items():
        name = config.get("name", job)
        needs = _normalize_needs(config.get("needs", []))
        dependencies[name] = [jobs[n].get("name", n) for n in needs]

    return dependencies


def _expand_matrix_names(job_name, config):
    """Expand a job name with its matrix strategy combinations.

    GitHub names matrix jobs as "<job> (<val1>, <val2>, ...)" using the
    values from each matrix include entry or the cartesian product of
    matrix keys.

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
        combos = [dict(zip(keys, vals)) for vals in itertools.product(*(matrix[k] for k in keys))]

    return [f"{job_name} ({', '.join(str(v) for v in combo.values())})" for combo in combos]


def resolve_reusable_workflow_deps(jobs, owner, repo, ref, headers):
    """Resolve dependencies across reusable (called) workflows.

    Jobs inside a called workflow appear in the GitHub API as
    "<caller> / <child_job>". This function fetches each called workflow's
    YAML, extracts its internal dependency graph, and prefixes child job
    names with the caller name to match the API convention.

    Parent-level dependencies on a caller job (e.g. Check-LS-Build
    depending on Build-LS) are expanded to point at the leaf jobs inside
    the called workflow, since there is no single API job for the caller.

    Matrix jobs are expanded into their individual variants so that flow
    arrows connect to the actual API job names.
    """
    dependencies = {}
    caller_to_leaves = {}
    matrix_expansions = {}

    for job_key, config in jobs.items():
        caller_name = config.get("name", job_key)
        needs = _normalize_needs(config.get("needs", []))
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
            child_jobs = parse_workflow_jobs(child_content)
        except Exception:
            dependencies[caller_name] = resolved_needs
            continue

        child_deps = {}
        child_expanded = {}
        for child_key, child_config in child_jobs.items():
            child_name = child_config.get("name", child_key)
            child_deps[child_key] = _normalize_needs(child_config.get("needs", []))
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
        caller_to_leaves[caller_name] = leaf_jobs

    for name, needs in dependencies.items():
        expanded = []
        for dep in needs:
            if dep in caller_to_leaves:
                expanded.extend(caller_to_leaves[dep])
            elif dep in matrix_expansions:
                expanded.extend(matrix_expansions[dep])
            else:
                expanded.append(dep)
        dependencies[name] = expanded

    return dependencies
