#!/usr/bin/env python3
"""Find Karpenter-provisioned EKS nodes needing Sysdig agent installation."""

import argparse
import csv
import html
import os
import sys
import time
from datetime import datetime
from urllib.parse import quote

import requests

DEFAULT_BASE_URL = "eu1.app.sysdig.com"

AGENTS_PATH = "/api/cloud/v2/dataSources/agents"

SYSQL_QUERY = (
    "MATCH EC2Instance  "
    "MATCH EC2Instance HAS AS h1 Label AS karpLabel  "
    "MATCH EC2Instance HAS AS h2 Label AS eksLabel"
    "  WHERE karpLabel.name CONTAINS 'karpenter' AND eksLabel.name CONTAINS 'eks'"
    "  RETURN DISTINCT EC2Instance, [EC2Instance IN Zone | Zone.name] AS Zones, "
    "[EC2Instance HAS Label WHERE Label.name CONTAINS 'karpenter' | Label.name] AS karpenterLabels, "
    "[EC2Instance HAS Label WHERE Label.name CONTAINS 'eks' | Label.name] AS eksLabels"
    "  LIMIT 10000;"
)


def get_token(args):
    return args.SECURE_API_TOKEN or os.environ.get("SECURE_API_TOKEN")


def format_date(value):
    """Convert ISO datetime to 'YYYY-MM-DD HH:MM:SS (GMT)' format."""
    if not value:
        return ""
    try:
        # Handle various ISO formats
        value = str(value).replace("+00:00", "Z").replace("Z", "+00:00")
        dt = datetime.fromisoformat(value)
        return dt.strftime("%Y-%m-%d %H:%M:%S (GMT)")
    except (ValueError, TypeError):
        return value


def fetch_agents(token, base_url):
    """Fetch all agents, deduplicating by hostname (API pagination is unreliable).

    A hostname is considered connected if *any* of its agent entries has connected=True.
    """
    agents = {}  # hostname -> detail dict (prefer connected=True entries)
    offset = 0
    limit = 50

    while True:
        url = f"https://{base_url}{AGENTS_PATH}?limit={limit}&offset={offset}&status=Connected"
        resp = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=60)
        if resp.status_code == 401:
            print("Error: Invalid API token (401 Unauthorized). Check --SECURE_API_TOKEN or the SECURE_API_TOKEN environment variable.", file=sys.stderr)
            sys.exit(1)
        resp.raise_for_status()
        data = resp.json()

        total_count = data.get("agentStats", {}).get("totalCount", 0)
        details = data.get("details", [])
        if not details:
            break

        for d in details:
            h = d["labels"]["hostname"]
            # Keep connected=True entries over disconnected ones
            if d.get("connected") is True:
                agents[h] = d
            elif h not in agents:
                agents[h] = d

        print(f"  agents: fetched {len(details)} entries (offset={offset}, unique so far: {len(agents)}, reported totalCount: {total_count})")

        # Stop when offset+limit covers the reported total
        if offset + limit >= total_count:
            break

        offset += limit
        time.sleep(0.5)

    return list(agents.values())


def fetch_ec2_instances(token, base_url):
    """Fetch EC2 instances via sYSQL query."""
    encoded_query = quote(SYSQL_QUERY, safe="")
    url = f"https://{base_url}/api/sysql/v2/query?q={encoded_query}"

    resp = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=120)
    if resp.status_code == 401:
        print("Error: Invalid API token (401 Unauthorized). Check --SECURE_API_TOKEN or the SECURE_API_TOKEN environment variable.", file=sys.stderr)
        sys.exit(1)
    resp.raise_for_status()
    data = resp.json()

    items = data.get("items", [])
    print(f"  ec2: fetched {len(items)} instances")
    return items


def lookup_agent_last_seen(token, base_url, hostnames):
    """Look up agentLastSeen for hostnames hidden from normal pagination (disconnected agents)."""
    base = f"https://{base_url}{AGENTS_PATH}"
    results = {}

    for i, h in enumerate(hostnames):
        resp = requests.get(f"{base}?limit=1&offset=0&filter={h}",
                            headers={"Authorization": f"Bearer {token}"}, timeout=60)
        if resp.status_code == 401:
            print("Error: Invalid API token (401 Unauthorized).", file=sys.stderr)
            sys.exit(1)
        data = resp.json()
        details = data.get("details", [])
        if details:
            results[h] = details[0].get("agentLastSeen", "")

        # Progress indicator
        if (i + 1) % 20 == 0 or i + 1 == len(hostnames):
            print(f"  agent lookup: {i+1}/{len(hostnames)} hostnames checked")

        time.sleep(0.2)

    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--SECURE_API_TOKEN",
        default=None,
        help="Sysdig bearer token (or set SECURE_API_TOKEN env var)",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Sysdig base URL (default: {DEFAULT_BASE_URL})",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Output CSV path (default: karpenter_nodes_needing_agent_<timestamp>.csv)",
    )
    args = parser.parse_args()

    token = get_token(args)
    if not token:
        print("Error: provide --SECURE_API_TOKEN or set the SECURE_API_TOKEN environment variable", file=sys.stderr)
        sys.exit(1)

    print("Fetching connected agents...")
    agent_details = fetch_agents(token, args.base_url)

    print("Fetching Karpenter EKS EC2 instances...")
    ec2_items = fetch_ec2_instances(token, args.base_url)

    # Build lookup of connected agents by hostname
    connected_agents = {}
    for d in agent_details:
        if d.get("connected") is True:
            h = d["labels"]["hostname"]
            connected_agents[h] = d

    print(f"\nConnected agent hostnames: {len(connected_agents)}")

    # Find EC2 instances without connected agents
    needing_agent = []
    for item in ec2_items:
        ec2 = item.get("EC2Instance", {})
        hostname = ec2.get("hostname", "")

        if hostname and hostname not in connected_agents:
            needing_agent.append({
                "hostname": hostname,
                "instanceId": ec2.get("name", ""),
                "zones": "; ".join(item.get("Zones", [])),
                "createdAt": ec2.get("createdAt", ""),
                "firstSeen": ec2.get("firstSeen", ""),
                "lastSeen": ec2.get("lastSeen", ""),
                "agentLastSeen": "",
            })

    print(f"Karpenter EKS nodes needing agent installation: {len(needing_agent)}")

    if not needing_agent:
        print("All Karpenter EKS nodes have connected agents.")
        return

    # Look up agentLastSeen for hidden disconnected agents
    print("Looking up agent status for unmonitored nodes...")
    unmonitored_hostnames = [r["hostname"] for r in needing_agent]
    agent_lookup = lookup_agent_last_seen(token, args.base_url, unmonitored_hostnames)
    found_hidden = sum(1 for r in needing_agent if r["hostname"] in agent_lookup)
    if found_hidden:
        print(f"  Found {found_hidden} hidden disconnected agents with agentLastSeen")

    # Fill in agentLastSeen from lookup
    for row in needing_agent:
        if row["hostname"] in agent_lookup:
            row["agentLastSeen"] = agent_lookup[row["hostname"]]

    # Write CSV
    if not args.output:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        args.output = f"karpenter_nodes_needing_agent_{ts}.csv"

    fieldnames = ["hostname", "instanceId", "zones", "createdAt", "firstSeen", "lastSeen", "agentLastSeen"]
    # Format dates for output
    formatted = []
    for row in needing_agent:
        formatted.append({
            "hostname": row["hostname"],
            "instanceId": row["instanceId"],
            "zones": row["zones"],
            "createdAt": format_date(row["createdAt"]),
            "firstSeen": format_date(row["firstSeen"]),
            "lastSeen": format_date(row["lastSeen"]),
            "agentLastSeen": format_date(row["agentLastSeen"]),
        })

    with open(args.output, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(formatted)

    print(f"Results written to {args.output}")

    # Write HTML
    base = os.path.splitext(args.output)[0]
    html_path = f"{base}.html"
    write_html(html_path, formatted)
    print(f"Results written to {html_path}")


HTML_TEMPLATE = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Karpenter EKS Nodes Needing Agent Installation</title>
<link rel="stylesheet" href="https://cdn.datatables.net/1.13.6/css/jquery.dataTables.min.css">
<script src="https://code.jquery.com/jquery-3.7.1.min.js"></script>
<script src="https://cdn.datatables.net/1.13.6/js/jquery.dataTables.min.js"></script>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; margin: 2rem; background: #f8f9fa; }}
  h1 {{ color: #212529; font-size: 1.5rem; }}
  .summary {{ color: #6c757d; margin-bottom: 1rem; font-size: 0.9rem; }}
  table.dataTable {{ width: 100% !important; }}
  .dataTables_wrapper {{ color: #212529; }}
  .dataTables_filter input, .dataTables_length select {{ border: 1px solid #ced4da; border-radius: 4px; padding: 4px 8px; }}
  th {{ background: #343a40 !important; color: white !important; }}
</style>
</head>
<body>
<h1>Karpenter EKS Nodes Needing Agent Installation</h1>
<p class="summary">{summary}</p>
<table id="nodes" class="display">
  <thead>
    <tr>{headers}</tr>
  </thead>
  <tbody>
    {rows}
  </tbody>
</table>
<script>
$(document).ready(function() {{
  $('#nodes').DataTable({{ pageLength: 25 }});
}});
</script>
</body>
</html>
"""


def write_html(path, rows):
    fieldnames = ["hostname", "instanceId", "zones", "createdAt", "firstSeen", "lastSeen", "agentLastSeen"]
    display = ["Hostname", "Instance ID", "Zones", "Created At", "First Seen", "Inventory Last Seen", "Agent Last Seen"]

    headers = "".join(f"<th>{h}</th>" for h in display)
    rows_html = []
    for r in rows:
        cells = "".join(f"<td>{html.escape(str(r.get(f, '')))}</td>" for f in fieldnames)
        rows_html.append(f"  <tr>{cells}</tr>")

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    summary = f"Generated {ts} — {len(rows)} Karpenter EKS nodes needing Sysdig agent installation."

    content = HTML_TEMPLATE.format(
        summary=summary,
        headers=headers,
        rows="\n".join(rows_html),
    )
    with open(path, "w") as f:
        f.write(content)


if __name__ == "__main__":
    main()
