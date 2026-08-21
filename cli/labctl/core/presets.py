"""
Preset stacks — a named set of services to enable, so a working lab is one
command instead of a full pass through the wizard.

Built-ins live here so `labctl init --preset minimal` works on a fresh clone
with no extra files. A file at config/presets/<name>.yaml overrides or adds to
them, which is how a user ships their own stack.
"""

from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .exceptions import HomeLabError

PRESETS_DIR = Path("config/presets")

# Service IDs only — dependencies are resolved by DependencyGraph at init time,
# so postgresql/redis do not need listing where a service already requires them.
BUILTIN_PRESETS: Dict[str, Dict[str, Any]] = {
    "minimal": {
        "profile": "prod",
        "description": "Reverse proxy plus one lightweight app — the smallest useful lab",
        "services": ["traefik", "uptime_kuma"],
    },
    "monitoring": {
        "profile": "prod",
        "description": "Metrics and alerting: Prometheus, Grafana, uptime checks",
        "services": ["traefik", "prometheus", "grafana", "uptime_kuma"],
    },
    "collab": {
        "profile": "prod",
        "description": "Self-hosted files, passwords and docs",
        "services": ["traefik", "nextcloud", "vaultwarden", "bookstack"],
    },
    "dev": {
        "profile": "dev",
        "description": "Databases and dashboards for local development (staging certs)",
        "services": ["traefik", "postgresql", "redis", "monitoring", "grafana"],
    },
}


def available_presets(presets_dir: Optional[Path] = None) -> Dict[str, str]:
    """Preset name → description, built-ins plus any user files."""
    found = {name: str(body.get("description", "")) for name, body in BUILTIN_PRESETS.items()}
    target = presets_dir or PRESETS_DIR
    if target.exists():
        for path in sorted(target.glob("*.y*ml")):
            try:
                body = yaml.safe_load(path.read_text()) or {}
            # A malformed user preset should not stop the rest being listed
            except yaml.YAMLError:  # nosec B112
                continue
            found[path.stem] = str(body.get("description", "user-defined"))
    return found


def load_preset(name: str, presets_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load a preset by name, preferring a user file over the built-in.

    Returns a dict with 'profile', 'services' and 'overrides'.
    """
    target = presets_dir or PRESETS_DIR
    body: Optional[Dict[str, Any]] = None

    for suffix in (".yaml", ".yml"):
        candidate = target / f"{name}{suffix}"
        if candidate.exists():
            try:
                body = yaml.safe_load(candidate.read_text()) or {}
            except yaml.YAMLError as exc:
                raise HomeLabError(f"Preset {candidate} is not valid YAML: {exc}")
            break

    if body is None:
        body = BUILTIN_PRESETS.get(name)

    if body is None:
        known = ", ".join(sorted(available_presets(target)))
        raise HomeLabError(f"Unknown preset '{name}'. Available: {known}")

    services: List[str] = list(body.get("services") or [])
    if not services:
        raise HomeLabError(f"Preset '{name}' lists no services")

    return {
        "profile": body.get("profile", "prod"),
        "services": services,
        "overrides": dict(body.get("overrides") or {}),
    }


def preset_seed(preset: Dict[str, Any], known_services: Dict[str, Any]) -> Dict[str, Any]:
    """Turn a preset into the ``services`` seed the wizard treats as pre-enabled.

    Unknown IDs are rejected rather than silently skipped: a typo in a preset
    would otherwise produce a smaller stack than asked for, with no warning.
    """
    unknown = [sid for sid in preset["services"] if sid not in known_services]
    if unknown:
        raise HomeLabError(
            f"Preset references unknown service(s): {', '.join(unknown)}. "
            f"Known: {', '.join(sorted(known_services))}"
        )

    seed: Dict[str, Any] = {}
    for sid in preset["services"]:
        seed[sid] = {"enabled": True, **preset["overrides"].get(sid, {})}
    return seed
