# Karpenter Nodes Agent Checker

Find Karpenter-provisioned EKS nodes that need Sysdig agent installation.

Reliably track dynamic Karpenter-provisioned nodes. This tool cross-references the EC2 instance inventory against connected Sysdig agents to surface Karpenter EKS nodes with no connected agent — i.e., nodes that need manual agent installation, untainting, or other remediation.

## Prerequisites

- Python 3.7+
- `requests` library (`pip install requests`)
- A Sysdig Secure API token

## Usage

```bash
# Via command line flag
python3 find_unmonitored_karpenter_nodes.py --SECURE_API_TOKEN "your-token-here"

# Via environment variable
SECURE_API_TOKEN="your-token-here" python3 find_unmonitored_karpenter_nodes.py

# With custom output path
python3 find_unmonitored_karpenter_nodes.py --SECURE_API_TOKEN "your-token-here" --output results.csv

# With custom Sysdig region (default: eu1.app.sysdig.com)
python3 find_unmonitored_karpenter_nodes.py --SECURE_API_TOKEN "your-token-here" --base-url "app.au1.sysdig.com"
```

## Output

Generates two files:

- **CSV** — tabular data for scripting/spreadsheets
- **HTML** — interactive table with search, column sorting, and pagination (DataTables)

### Columns

| Column | Source | Description |
|--------|--------|-------------|
| `hostname` | EC2Instance | Node hostname (private DNS) |
| `instanceId` | EC2Instance | EC2 instance ID (e.g. `i-06b6113a860eeb36f`) |
| `zones` | EC2Instance | Availability zones |
| `createdAt` | EC2Instance | Instance creation time |
| `firstSeen` | EC2Instance | First seen by Sysdig |
| `lastSeen` | EC2Instance | Last seen by Sysdig |
| `agentLastSeen` | Agents API | Last agent heartbeat (empty = never connected) |

## How It Works

1. **Fetch connected agents** — queries the Sysdig agents API (`status=Connected`) and deduplicates by hostname
2. **Fetch Karpenter EKS nodes** — runs a sYSQL query for EC2 instances tagged with both `karpenter` and `eks` labels
3. **Compare** — identifies EC2 instances whose hostname is not in the connected agents set
4. **Look up hidden agents** — queries each unmonitored hostname individually to find disconnected agents (hidden from normal pagination) and populate `agentLastSeen`

## Notes

- Disconnected agents are excluded from normal pagination.  The lookup step works around this.
- `agentLastSeen` empty means the agent was **never connected**. A date means the agent was connected but is now **disconnected**.