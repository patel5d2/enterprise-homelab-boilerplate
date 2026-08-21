"""
Add command - import an upstream docker-compose service into a labctl schema.

Turns a compose snippet found online into config/services-v2/<id>.yaml, then
proves the result by generating a compose file from it.
"""

import re
import shutil
import subprocess  # nosec B404 - only used to run `docker compose config` on our own output
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from rich.console import Console

from ...core.compose import ComposeGenerator
from ...core.exceptions import HomeLabError
from ...core.services.schema import (
    ServiceSchema,
    load_service_schemas,
    validate_service_schema,
)
from ..wizard.orchestrator import _is_secret_field

console = Console()

SCHEMAS_DIR = Path("config/services-v2")

# Ports a web UI is plausibly served on, used to pick which published port gets
# the Traefik router. Anything else (databases, DNS, metrics) gets no route.
_NON_WEB_PORTS = {22, 25, 53, 3306, 5432, 6379, 27017, 11211}


class _Quoted(str):
    """A string that must survive a YAML round-trip as a string.

    Port mappings need this: dumped bare, '53:53' reads back as the integer 3233.
    """


yaml.add_representer(
    _Quoted,
    lambda dumper, value: dumper.represent_scalar("tag:yaml.org,2002:str", str(value), style='"'),
)


def _read_source(source: str) -> str:
    """Read compose YAML from a path, URL, or stdin ('-')."""
    if source == "-":
        return sys.stdin.read()
    if source.startswith(("http://", "https://")):
        import requests  # imported lazily so offline use never pays for it

        response = requests.get(source, timeout=30)
        response.raise_for_status()
        return response.text
    path = Path(source)
    if not path.exists():
        raise HomeLabError(f"Compose source not found: {source}")
    return path.read_text()


def _unsexagesimal(value: int) -> str:
    """Recover a 'host:container' port that YAML parsed as a base-60 integer.

    Unquoted `53:53` is sexagesimal in YAML 1.1, so PyYAML hands back 3233 and
    the port mapping is silently destroyed. Upstream files quote inconsistently,
    so this is a routine case for imports rather than an edge case.
    """
    return f"{value // 60}:{value % 60}"


def _normalise_ports(raw: Any) -> List[str]:
    """Return port mappings as quoted strings, whatever form upstream used."""
    ports = []
    for entry in raw or []:
        if isinstance(entry, int):
            ports.append(_Quoted(_unsexagesimal(entry)))
        elif isinstance(entry, dict):
            # Long syntax: {target: 80, published: 8080}
            published = entry.get("published", entry.get("target"))
            target = entry.get("target")
            ports.append(_Quoted(f"{published}:{target}" if published and target else str(target)))
        else:
            ports.append(_Quoted(str(entry)))
    return ports


def _env_items(raw: Any) -> List[Tuple[str, str]]:
    """Normalise compose `environment` (list of K=V, or a mapping) to pairs."""
    if isinstance(raw, dict):
        return [(k, "" if v is None else str(v)) for k, v in raw.items()]
    items = []
    for entry in raw or []:
        text = str(entry)
        key, _, value = text.partition("=")
        items.append((key.strip(), value.strip()))
    return items


def _field_key(env_key: str) -> str:
    """Env var name → schema field key (KEY_NAME → key_name)."""
    key = re.sub(r"[^a-zA-Z0-9_]", "_", env_key).lower()
    return key if re.match(r"^[a-z]", key) else f"f_{key}"


def _web_port(ports: List[str]) -> Optional[str]:
    """Container-side port to route Traefik at, or None if nothing looks web-ish."""
    for mapping in ports:
        parts = mapping.split(":")
        container_side = parts[-1].split("/")[0]
        if container_side.isdigit() and int(container_side) not in _NON_WEB_PORTS:
            return container_side
    return None


def _build_schema(service_id: str, block: Dict[str, Any], category: str) -> Dict[str, Any]:
    """Convert one upstream compose service block into a schema dict."""
    if not block.get("image"):
        raise HomeLabError(
            f"Service '{service_id}' has no 'image' (build-only services are not supported)"
        )

    name = service_id.replace("_", " ").replace("-", " ").title()

    fields: List[Dict[str, Any]] = [
        {
            "key": "enabled",
            "label": f"Enable {name}",
            "type": "boolean",
            "description": f"Enable {name}",
            "default": False,
            "required": True,
        }
    ]
    environment: List[Dict[str, Any]] = []

    for env_key, env_value in _env_items(block.get("environment")):
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_.]*$", env_key):
            console.print(f"[yellow]⚠ Skipped unusable environment name '{env_key}'[/yellow]")
            continue

        key = _field_key(env_key)
        while key in {f["key"] for f in fields}:
            # Two env names can differ only by case (FOO and Foo) and collapse to
            # one field key; keep both settings rather than dropping one.
            key = f"{key}_"
        field: Dict[str, Any] = {
            "key": key,
            "label": key.replace("_", " ").strip().capitalize(),
            "description": f"Value for {env_key}",
        }
        if _is_secret_field(key):
            field.update({"type": "password", "generate": True, "length": 32})
        else:
            field.update({"type": "string", "default": env_value})
        fields.append(field)
        environment.append({"key": env_key, "from_field": key})

    ports = _normalise_ports(block.get("ports"))
    compose: Dict[str, Any] = {
        "image": block["image"],
        "container_name": block.get("container_name", service_id.replace("_", "-")),
        "restart": block.get("restart", "unless-stopped"),
        "networks": ["traefik"],
    }
    if ports:
        compose["ports"] = ports
    if block.get("volumes"):
        compose["volumes"] = [str(v) for v in block["volumes"]]
    if environment:
        compose["environment"] = environment
    for passthrough in ("command", "entrypoint", "cap_add", "devices", "privileged"):
        if block.get(passthrough):
            compose[passthrough] = block[passthrough]

    web_port = _web_port(ports)
    if web_port:
        router = service_id.replace("_", "-")
        fields.append(
            {
                "key": "subdomain",
                "label": "Subdomain",
                "type": "string",
                "description": f"Subdomain for {name}",
                "default": router,
            }
        )
        compose["labels"] = [
            "traefik.enable=true",
            f"traefik.http.routers.{router}.rule=Host(`${{subdomain}}.${{global:domain}}`)",
            f"traefik.http.routers.{router}.tls.certresolver=letsencrypt",
            f"traefik.http.services.{router}.loadbalancer.server.port={web_port}",
        ]

    return {
        "id": service_id,
        "name": name,
        "category": category,
        "description": f"{name} (imported from upstream docker-compose)",
        # alpha: nothing about an imported file has been run yet, only validated.
        "maturity": "alpha",
        "required_capabilities": [],
        "dependencies": [],
        "fields": fields,
        "compose": compose,
        "defaults": {"dev": {"enabled": False}, "prod": {"enabled": False}},
    }


def _verify(service_id: str, schemas_dir: Path) -> None:
    """Prove the written schema loads, generates, and (if docker is here) validates."""
    schemas = load_service_schemas(schemas_dir, reload=True)
    if service_id not in schemas:
        raise HomeLabError(f"Schema for '{service_id}' did not load back from {schemas_dir}")

    errors = validate_service_schema(schemas[service_id], all_service_ids=set(schemas))
    if errors:
        raise HomeLabError(f"Schema lint failed: {'; '.join(errors)}")

    config = {
        "core": {"domain": "homelab.local", "email": "admin@homelab.local"},
        "services": {service_id: {"enabled": True}},
        "env_vars": {},
        "custom_env": {},
    }
    compose = ComposeGenerator(config, schemas={service_id: schemas[service_id]}).generate_compose()
    if service_id not in compose["services"]:
        raise HomeLabError(f"Generator produced no service for '{service_id}'")

    rendered = yaml.dump(compose)
    leaked = re.findall(r"\$\{[a-z][a-z0-9_]*\}", rendered)
    if leaked:
        raise HomeLabError(f"Generated compose has unresolved placeholders: {sorted(set(leaked))}")

    if not shutil.which("docker"):
        console.print("[dim]⊘ docker not found — skipped `docker compose config` check[/dim]")
        return

    with tempfile.TemporaryDirectory() as tmp:
        compose_path = Path(tmp) / "docker-compose.yml"
        compose_path.write_text(rendered)
        result = subprocess.run(  # nosec B603 B607 - fixed argv, no shell
            ["docker", "compose", "-f", str(compose_path), "config", "-q"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise HomeLabError(f"docker compose rejected the result: {result.stderr.strip()}")
    console.print("[dim]✓ docker compose config accepted the generated stack[/dim]")


def run(
    from_compose: str,
    service: Optional[str] = None,
    service_id: Optional[str] = None,
    category: str = "Imported",
    schemas_dir: Optional[str] = None,
    force: bool = False,
) -> None:
    """Import an upstream compose service and write it as a labctl schema."""
    target_dir = Path(schemas_dir) if schemas_dir else SCHEMAS_DIR
    if not target_dir.exists():
        raise HomeLabError(f"Schemas directory not found: {target_dir}")

    console.print(f"📥 Importing from [cyan]{from_compose}[/cyan]...")

    try:
        document = yaml.safe_load(_read_source(from_compose))
    except yaml.YAMLError as e:
        raise HomeLabError(f"Source is not valid YAML: {e}")

    if not isinstance(document, dict) or not document.get("services"):
        raise HomeLabError("Source has no top-level 'services:' mapping")

    blocks = document["services"]
    if service:
        if service not in blocks:
            raise HomeLabError(f"Service '{service}' not in source (found: {', '.join(blocks)})")
        chosen = service
    elif len(blocks) == 1:
        chosen = next(iter(blocks))
    else:
        raise HomeLabError(
            f"Source defines {len(blocks)} services — pick one with --service "
            f"(found: {', '.join(blocks)})"
        )

    new_id = service_id or re.sub(r"[^a-z0-9_]", "_", chosen.lower())
    if not re.match(r"^[a-z][a-z0-9_]*$", new_id):
        raise HomeLabError(f"Cannot derive a valid service id from '{chosen}' — pass --id")

    out_path = target_dir / f"{new_id}.yaml"
    if out_path.exists() and not force:
        raise HomeLabError(f"{out_path} already exists — pass --force to overwrite")

    schema_dict = _build_schema(new_id, blocks[chosen], category)

    # Fail before touching disk if the shape is wrong.
    ServiceSchema(**schema_dict)

    existing = out_path.read_text() if out_path.exists() else None
    out_path.write_text(
        f"# {schema_dict['name']} — imported by `labctl add` from {from_compose}\n"
        "# Review before enabling: maturity is alpha until it has actually been run.\n"
        + yaml.dump(schema_dict, sort_keys=False, default_flow_style=False)
    )

    try:
        _verify(new_id, target_dir)
    except Exception:
        # Never leave a schema behind that we could not prove works.
        if existing is None:
            out_path.unlink(missing_ok=True)
        else:
            out_path.write_text(existing)
        raise

    field_count = len(schema_dict["fields"])
    console.print(f"\n[green]✅ Added {schema_dict['name']} → {out_path}[/green]")
    console.print(f"[dim]✓ {field_count} configurable field(s), maturity: alpha[/dim]")
    console.print(
        f"\n[bold]Next:[/bold] enable it with [cyan]labctl init --service {new_id}[/cyan]"
    )
