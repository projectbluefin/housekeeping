#!/usr/bin/env python3
"""Sync active projectbluefin native issues and PRs to GitHub Project #2.

Stdlib-only script intended to run from GitHub Actions with GH_TOKEN set to
an org-scoped token that has read access to issues/PRs and write access to
organization projects.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

ORG = "projectbluefin"
PROJECT_NUMBER = 2
API_BASE = "https://api.github.com"

STATUS_RULES: list[tuple[str, set[str]]] = [
    ("Waiting on PR", {"stage/040-covered-by-pr", "hive/waiting-on-pr", "has-open-pr"}),
    ("In Progress", {"stage/020-claimed", "hive/claimed-by-human", "hive/claimed-by-scanner"}),
    ("Needs Decision", {"stage/045-needs-decision", "needs-decision", "decision-needed"}),
    ("Needs Human", {"needs-human"}),
    ("Actionable", {"stage/010-actionable"}),
]

STATUS_OPTIONS = [
    ("Waiting on PR", "BLUE"),
    ("In Progress", "YELLOW"),
    ("PR Review", "PURPLE"),
    ("Needs Decision", "ORANGE"),
    ("Needs Human", "RED"),
    ("Actionable", "GREEN"),
]

TRACK_MAP: dict[str, set[str]] = {
    "Dakota": {"dakota", "dakota-iso", "fsdk-containers"},
    "Server": {"server", "knuckle", "bluespeed", "homeserver"},
    "Common & Tooling": {
        "common",
        "actions",
        "chairlift",
        "bluefin-report",
        "renovate-config",
        "iso",
        "finpilot",
    },
    "QA": {"testsuite", "lab"},
    "Hive & Docs": {"contribute", "knowledge-mcp", "documentation", "website"},
}

EXCLUDED_REPOS = ("utah", "utah-packages")
EXCLUDED_REPO_FILTER = " ".join(f"-repo:{ORG}/{r}" for r in EXCLUDED_REPOS)

TRACK_OPTIONS = [(name, "GRAY") for name in (*TRACK_MAP.keys(), "Other")]
PRIORITY_OPTIONS = [("P0", "RED"), ("Normal", "GRAY")]
KIND_OPTIONS = [("Issue", "BLUE"), ("PR", "PURPLE")]

# Separate short queries stay well under GitHub Search API's query length limit.
ISSUE_QUERIES = [
    (
        f"org:{ORG} is:issue is:open archived:false -label:stage/005-excluded "
        f"{EXCLUDED_REPO_FILTER} "
        "label:stage/040-covered-by-pr,hive/waiting-on-pr,has-open-pr"
    ),
    (
        f"org:{ORG} is:issue is:open archived:false -label:stage/005-excluded "
        f"{EXCLUDED_REPO_FILTER} "
        "label:stage/020-claimed,hive/claimed-by-human,hive/claimed-by-scanner"
    ),
    (
        f"org:{ORG} is:issue is:open archived:false -label:stage/005-excluded "
        f"{EXCLUDED_REPO_FILTER} "
        "label:stage/045-needs-decision,needs-decision,decision-needed,"
        "needs-human,stage/010-actionable"
    ),
]

PR_QUERY = (
    f"org:{ORG} is:pr is:open -is:draft -author:app/renovate "
    f"-author:app/dependabot archived:false {EXCLUDED_REPO_FILTER} review:required"
)


class GitHubClient:
    def __init__(self, token: str) -> None:
        self.token = token

    def request_json(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "projectbluefin-status-board-sync",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GitHub API {method} {url} failed ({exc.code}): {body}") from exc

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        res = self.request_json(
            "POST",
            f"{API_BASE}/graphql",
            {"query": query, "variables": variables or {}},
        )
        if res.get("errors"):
            raise RuntimeError(f"GraphQL errors: {json.dumps(res['errors'])}")
        return res["data"]

    def search_all(self, query: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            encoded = urllib.parse.urlencode({"q": query, "per_page": 100, "page": page})
            res = self.request_json("GET", f"{API_BASE}/search/issues?{encoded}")
            batch = res.get("items", [])
            items.extend(batch)
            if len(batch) < 100 or len(items) >= 1000:
                break
            page += 1
        return items


def classify_track(repo_name: str) -> str:
    for track, repos in TRACK_MAP.items():
        if repo_name in repos:
            return track
    return "Other"


def classify_item(item: dict[str, Any]) -> dict[str, str] | None:
    labels = {lbl["name"] for lbl in item.get("labels", [])}
    is_pr = "pull_request" in item
    repo_name = item["repository_url"].rsplit("/", 1)[-1]

    if is_pr:
        status = "PR Review"
    else:
        status = ""
        for candidate, match_labels in STATUS_RULES:
            if labels & match_labels:
                status = candidate
                break
        if not status:
            return None

    return {
        "Status": status,
        "Track": classify_track(repo_name),
        "Priority": "P0" if "priority/critical-urgent" in labels else "Normal",
        "Kind": "PR" if is_pr else "Issue",
    }


def fetch_project(client: GitHubClient) -> dict[str, Any]:
    query = """
    query($org: String!, $number: Int!) {
      organization(login: $org) {
        projectV2(number: $number) {
          id
          title
          fields(first: 50) {
            nodes {
              ... on ProjectV2SingleSelectField {
                id
                name
                options {
                  id
                  name
                  color
                  description
                }
              }
            }
          }
        }
      }
    }
    """
    data = client.graphql(query, {"org": ORG, "number": PROJECT_NUMBER})
    project = data["organization"]["projectV2"]
    if not project:
        raise RuntimeError(f"Project #{PROJECT_NUMBER} not found in org {ORG}")
    return project


def fetch_project_items(client: GitHubClient, project_id: str) -> list[dict[str, Any]]:
    query = """
    query($projectId: ID!, $cursor: String) {
      node(id: $projectId) {
        ... on ProjectV2 {
          items(first: 100, after: $cursor) {
            pageInfo {
              hasNextPage
              endCursor
            }
            nodes {
              id
              content {
                ... on Issue {
                  id
                  state
                  url
                }
                ... on PullRequest {
                  id
                  state
                  url
                }
              }
              fieldValues(first: 20) {
                nodes {
                  ... on ProjectV2ItemFieldSingleSelectValue {
                    name
                    field {
                      ... on ProjectV2SingleSelectField {
                        name
                      }
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
    """
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        data = client.graphql(query, {"projectId": project_id, "cursor": cursor})
        conn = data["node"]["items"]
        items.extend(conn["nodes"])
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor = conn["pageInfo"]["endCursor"]
    return items


def ensure_fields(
    client: GitHubClient,
    project: dict[str, Any],
    dry_run: bool,
) -> dict[str, tuple[str, dict[str, str]]]:
    desired_specs: dict[str, list[tuple[str, str]]] = {
        "Status": STATUS_OPTIONS,
        "Track": TRACK_OPTIONS,
        "Priority": PRIORITY_OPTIONS,
        "Kind": KIND_OPTIONS,
    }

    existing: dict[str, dict[str, Any]] = {}
    for node in project["fields"]["nodes"]:
        if node and "name" in node and "options" in node:
            existing[node["name"]] = node

    resolved: dict[str, tuple[str, dict[str, str]]] = {}

    for field_name, required_options in desired_specs.items():
        if field_name not in existing:
            if dry_run:
                print(f"[dry-run] would create single-select field: {field_name}")
                resolved[field_name] = ("dry-run", {name: name for name, _ in required_options})
                continue
            mutation = """
            mutation($projectId: ID!, $name: String!, $options: [ProjectV2SingleSelectFieldOptionInput!]!) {
              createProjectV2Field(input: {
                projectId: $projectId,
                dataType: SINGLE_SELECT,
                name: $name,
                singleSelectOptions: $options
              }) {
                projectV2Field {
                  ... on ProjectV2SingleSelectField {
                    id
                    name
                    options { id name }
                  }
                }
              }
            }
            """
            options_input = [
                {"name": name, "color": color, "description": ""}
                for name, color in required_options
            ]
            data = client.graphql(
                mutation,
                {"projectId": project["id"], "name": field_name, "options": options_input},
            )
            field = data["createProjectV2Field"]["projectV2Field"]
            resolved[field_name] = (
                field["id"],
                {opt["name"]: opt["id"] for opt in field["options"]},
            )
            print(f"created field: {field_name}")
            continue

        field = existing[field_name]
        opt_map = {opt["name"]: opt["id"] for opt in field["options"]}
        missing = [(name, color) for name, color in required_options if name not in opt_map]
        if missing:
            if dry_run:
                print(f"[dry-run] would add options to {field_name}: {[m[0] for m in missing]}")
                for name, _ in missing:
                    opt_map[name] = name
            else:
                # Preserve existing options (including id/color/description) and append missing ones.
                existing_inputs = [
                    {
                        "id": opt["id"],
                        "name": opt["name"],
                        "color": opt.get("color") or "GRAY",
                        "description": opt.get("description") or "",
                    }
                    for opt in field["options"]
                ]
                new_inputs = [
                    {"name": name, "color": color, "description": ""}
                    for name, color in missing
                ]
                mutation = """
                mutation($fieldId: ID!, $name: String!, $options: [ProjectV2SingleSelectFieldOptionInput!]!) {
                  updateProjectV2Field(input: {
                    fieldId: $fieldId,
                    name: $name,
                    singleSelectOptions: $options
                  }) {
                    projectV2Field {
                      ... on ProjectV2SingleSelectField {
                        id
                        options { id name }
                      }
                    }
                  }
                }
                """
                data = client.graphql(
                    mutation,
                    {
                        "fieldId": field["id"],
                        "name": field_name,
                        "options": existing_inputs + new_inputs,
                    },
                )
                updated = data["updateProjectV2Field"]["projectV2Field"]
                opt_map = {opt["name"]: opt["id"] for opt in updated["options"]}
                print(f"added options to {field_name}: {[m[0] for m in missing]}")

        resolved[field_name] = (field["id"], opt_map)

    return resolved


def add_item(client: GitHubClient, project_id: str, content_id: str) -> str:
    mutation = """
    mutation($projectId: ID!, $contentId: ID!) {
      addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {
        item { id }
      }
    }
    """
    data = client.graphql(mutation, {"projectId": project_id, "contentId": content_id})
    return data["addProjectV2ItemById"]["item"]["id"]


def set_single_select(
    client: GitHubClient,
    project_id: str,
    item_id: str,
    field_id: str,
    option_id: str,
) -> None:
    mutation = """
    mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
      updateProjectV2ItemFieldValue(input: {
        projectId: $projectId,
        itemId: $itemId,
        fieldId: $fieldId,
        value: {singleSelectOptionId: $optionId}
      }) {
        projectV2Item { id }
      }
    }
    """
    client.graphql(
        mutation,
        {
            "projectId": project_id,
            "itemId": item_id,
            "fieldId": field_id,
            "optionId": option_id,
        },
    )


def delete_item(client: GitHubClient, project_id: str, item_id: str) -> None:
    mutation = """
    mutation($projectId: ID!, $itemId: ID!) {
      deleteProjectV2Item(input: {projectId: $projectId, itemId: $itemId}) {
        deletedItemId
      }
    }
    """
    client.graphql(mutation, {"projectId": project_id, "itemId": item_id})


def prune_empty_options(
    client: GitHubClient,
    project: dict[str, Any],
    field_name: str,
    desired_names: set[str],
    used_names: set[str],
    dry_run: bool,
) -> list[str]:
    field = next(
        (
            node
            for node in project["fields"]["nodes"]
            if node and node.get("name") == field_name and "options" in node
        ),
        None,
    )
    if not field:
        return []

    keep: list[dict[str, Any]] = []
    removed: list[str] = []

    for opt in field["options"]:
        if opt["name"] in desired_names or opt["name"] in used_names:
            keep.append(opt)
        else:
            removed.append(opt["name"])

    if not removed:
        return []

    if dry_run:
        print(f"[dry-run] would remove empty {field_name} options: {removed}")
        return removed

    mutation = """
    mutation($fieldId: ID!, $name: String!, $options: [ProjectV2SingleSelectFieldOptionInput!]!) {
      updateProjectV2Field(input: {
        fieldId: $fieldId,
        name: $name,
        singleSelectOptions: $options
      }) {
        projectV2Field {
          ... on ProjectV2SingleSelectField {
            id
            options { id name }
          }
        }
      }
    }
    """
    options_input = [
        {
            "id": opt["id"],
            "name": opt["name"],
            "color": opt.get("color") or "GRAY",
            "description": opt.get("description") or "",
        }
        for opt in keep
    ]
    client.graphql(
        mutation,
        {
            "fieldId": field["id"],
            "name": field_name,
            "options": options_input,
        },
    )
    print(f"removed empty {field_name} options: {removed}")
    return removed


def write_summary(lines: list[str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    text = "\n".join(lines) + "\n"
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(text)
    print(text)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        print("error: GH_TOKEN is required", file=sys.stderr)
        return 1

    client = GitHubClient(token)

    desired: dict[str, dict[str, Any]] = {}
    issue_count = 0
    for q in ISSUE_QUERIES:
        for item in client.search_all(q):
            fields = classify_item(item)
            if fields is None:
                continue
            node_id = item["node_id"]
            if node_id not in desired:
                desired[node_id] = {"url": item["html_url"], "fields": fields}
                issue_count += 1

    pr_count = 0
    for item in client.search_all(PR_QUERY):
        fields = classify_item(item)
        if fields is None:
            continue
        node_id = item["node_id"]
        if node_id not in desired:
            desired[node_id] = {"url": item["html_url"], "fields": fields}
            pr_count += 1

    if issue_count == 0 and pr_count == 0:
        print("error: search returned 0 matching issues and PRs; refusing to clear board", file=sys.stderr)
        return 1

    project = fetch_project(client)
    field_defs = ensure_fields(client, project, dry_run=args.dry_run)
    existing_items = fetch_project_items(client, project["id"])

    by_content_id: dict[str, dict[str, Any]] = {}
    for proj_item in existing_items:
        content = proj_item.get("content")
        if content and content.get("id"):
            by_content_id[content["id"]] = proj_item

    added = 0
    updated = 0
    removed = 0

    for content_id, entry in desired.items():
        target_fields: dict[str, str] = entry["fields"]
        proj_item = by_content_id.get(content_id)

        if proj_item is None:
            added += 1
            if args.dry_run:
                print(f"[dry-run] add {entry['url']} -> {target_fields}")
                continue
            item_id = add_item(client, project["id"], content_id)
            for fname, value in target_fields.items():
                field_id, opt_map = field_defs[fname]
                set_single_select(client, project["id"], item_id, field_id, opt_map[value])
            print(f"added {entry['url']} -> {target_fields['Status']}")
            continue

        current_fields: dict[str, str] = {}
        for fv in proj_item.get("fieldValues", {}).get("nodes", []):
            if fv and fv.get("field") and fv["field"].get("name") and fv.get("name"):
                current_fields[fv["field"]["name"]] = fv["name"]

        diffs = {
            fname: value
            for fname, value in target_fields.items()
            if current_fields.get(fname) != value
        }
        if diffs:
            updated += 1
            if args.dry_run:
                print(f"[dry-run] update {entry['url']} -> {diffs}")
                continue
            for fname, value in diffs.items():
                field_id, opt_map = field_defs[fname]
                set_single_select(client, project["id"], proj_item["id"], field_id, opt_map[value])
            print(f"updated {entry['url']} -> {diffs}")

    # Only prune OPEN items that dropped out of the status rules.
    # Leave CLOSED/MERGED items for the board's built-in Done/auto-archive workflows.
    for content_id, proj_item in by_content_id.items():
        if content_id in desired:
            continue
        content = proj_item["content"]
        if content.get("state") != "OPEN":
            continue
        removed += 1
        if args.dry_run:
            print(f"[dry-run] remove {content.get('url', content_id)}")
            continue
        delete_item(client, project["id"], proj_item["id"])
        print(f"removed {content.get('url', content_id)}")

    status_counts = collections.Counter(v["fields"]["Status"] for v in desired.values())
    track_counts = collections.Counter(v["fields"]["Track"] for v in desired.values())

    used_status_names = set(status_counts.keys())
    used_track_names = set(track_counts.keys())
    for content_id, proj_item in by_content_id.items():
        if content_id in desired:
            continue
        if proj_item["content"].get("state") == "OPEN":
            continue
        for fv in proj_item.get("fieldValues", {}).get("nodes", []):
            if not fv or not fv.get("field") or not fv.get("name"):
                continue
            fname = fv["field"].get("name")
            if fname == "Status":
                used_status_names.add(fv["name"])
            elif fname == "Track":
                used_track_names.add(fv["name"])

    removed_status_options = prune_empty_options(
        client,
        project,
        field_name="Status",
        desired_names={name for name, _ in STATUS_OPTIONS},
        used_names=used_status_names,
        dry_run=args.dry_run,
    )
    removed_track_options = prune_empty_options(
        client,
        project,
        field_name="Track",
        desired_names={name for name, _ in TRACK_OPTIONS},
        used_names=used_track_names,
        dry_run=args.dry_run,
    )

    mode = "DRY RUN" if args.dry_run else "LIVE"
    summary = [
        f"### Status Board Sync ({mode})",
        "",
        f"- **Tracked:** {len(desired)} ({issue_count} issues, {pr_count} PRs)",
        f"- **Added:** {added} | **Updated:** {updated} | **Removed:** {removed}",
        *(
            [f"- **Removed empty Status columns:** {', '.join(removed_status_options)}"]
            if removed_status_options
            else []
        ),
        *(
            [f"- **Removed empty Track columns:** {', '.join(removed_track_options)}"]
            if removed_track_options
            else []
        ),
        "",
        "| Status | Count |",
        "|---|---:|",
        *[f"| {name} | {status_counts.get(name, 0)} |" for name, _ in STATUS_OPTIONS],
        "",
        "| Track | Count |",
        "|---|---:|",
        *[f"| {name} | {track_counts.get(name, 0)} |" for name, _ in TRACK_OPTIONS if track_counts.get(name, 0)],
    ]
    write_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
