"""Generate a pinned tool allowlist from the installed HolmesGPT version."""
from pathlib import Path
import json
import sys

from holmes.plugins.toolsets import load_builtin_toolsets

config = {
    "cluster_name": "ai-gateway-39.96.30.100",
    "max_steps": 3,
    "toolsets": {toolset.name: {"enabled": False} for toolset in load_builtin_toolsets()},
}
config["toolsets"]["ai-gateway/health"] = {
    "enabled": True,
    "description": "Read-only AI gateway process status; no arbitrary commands or parameters",
    "tags": ["core", "cli"],
    "tools": [{
        "name": "get_ai_gateway_process_health",
        "description": "Get current ai-gateway.service state, exit status and automatic restart count",
        "command": "systemctl show ai-gateway.service --property=ActiveState,SubState,NRestarts,ExecMainStatus",
    }],
}
Path(sys.argv[1]).write_text(json.dumps(config, ensure_ascii=False, indent=2))
print(f"Generated config: {len(config['toolsets'])-1} builtin toolsets disabled; ai-gateway/health enabled")
