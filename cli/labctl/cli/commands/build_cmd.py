"""
Build command - generates Docker Compose configurations
"""

import time
from pathlib import Path
from typing import List, Optional

import yaml
from rich.console import Console
from rich.progress import Progress

from ...core.compose import (
    COMPOSE_DIR,
    ComposeGenerator,
    find_conflicts,
    host_ports,
    next_free_port,
    port_number,
)
from ...core.config import Config, LabConfig
from ...core.exceptions import HomeLabError
from ...core.terraform import save_dns_tf

console = Console()


def run(
    config_file: str,
    services: Optional[List[str]] = None,
    output_dir: Optional[str] = None,
    force: bool = False,
    fix: bool = False,
) -> None:
    """Build Docker Compose files from configuration"""

    console.print("🔨 Building Docker Compose configurations...")

    config_path = Path(config_file)
    if not config_path.exists():
        raise HomeLabError(f"Configuration file not found: {config_file}")

    # Load configuration (detect version and use appropriate loader)
    with open(config_path, "r") as f:
        config_data = yaml.safe_load(f)

    config_version = config_data.get("version", 1)

    if config_version == 2:
        config = LabConfig.load_from_file(config_path)
        console.print(f"[dim]✓ Loaded v{config_version} configuration[/dim]")
    else:
        config = Config.load_from_file(config_path)
        console.print(f"[dim]✓ Loaded v{config_version} (legacy) configuration[/dim]")

    # Set output directory
    if output_dir:
        output_path = Path(output_dir)
    else:
        output_path = COMPOSE_DIR

    output_path.mkdir(parents=True, exist_ok=True)

    # Initialize generator
    generator = ComposeGenerator(config)

    def reload_generator() -> ComposeGenerator:
        loader = LabConfig if config_version == 2 else Config
        return ComposeGenerator(loader.load_from_file(config_path))

    # Two services on one host port make `docker compose up` fail as a whole;
    # two on one hostname make Traefik silently drop a route. Catch both here.
    generator = _resolve_conflicts(generator, config_path, reload_generator, fix)

    try:
        with Progress() as progress:
            task = progress.add_task("Generating compose files...", total=100)

            # Generate Docker Compose configuration
            progress.update(task, description="Generating Docker Compose configuration...")
            compose_file = output_path / "docker-compose.yml"
            env_file = output_path / ".env.template"

            # Check if files exist and handle gracefully
            if compose_file.exists() and not force:
                backup = compose_file.with_name(
                    f"{compose_file.stem}.bak.{int(time.time())}{compose_file.suffix}"
                )
                compose_file.rename(backup)
                console.print(
                    f"[yellow]✓ Existing Compose file backed up to {backup.name}[/yellow]"
                )

            # Generate and save compose file
            generator.save_compose_file(compose_file)
            progress.update(task, advance=80)

            # Generate and save environment template
            generator.save_env_template(env_file)
            progress.update(task, advance=20)

        console.print("\n[green]✅ Docker Compose configuration built successfully![/green]")
        console.print(f"[dim]✓ Created {compose_file.name}[/dim]")
        console.print(f"[dim]✓ Created {env_file.name}[/dim]")
        _write_terraform_dns(compose_file)
        _show_next_steps(config, output_path)

    except Exception as e:
        raise HomeLabError(f"Build failed: {str(e)}")


def _conflict_message(conflicts: dict) -> str:
    def who(claimants):
        # A single name means one service claimed the same binding twice.
        return " and ".join(claimants) if len(claimants) > 1 else f"{claimants[0]} twice"

    lines = [
        f"  • host port {binding} is claimed by {who(claimants)}"
        for binding, claimants in sorted(conflicts["ports"].items())
    ] + [
        f"  • hostname {host} is claimed by {who(claimants)}"
        for host, claimants in sorted(conflicts["hosts"].items())
    ]
    return "Conflicting services:\n" + "\n".join(lines)


def _replace_value(service_cfg: dict, old, new) -> Optional[str]:
    """Set every field of one service whose value is ``old`` to ``new``.

    Matching by value rather than by field name: the field that produced a port
    or subdomain is named differently in every schema (web_port, http_port,
    dashboard_subdomain …), and its value is the one thing that is the same.
    """
    for key, value in service_cfg.items():
        if str(value) == str(old):
            service_cfg[key] = new
            return key
    return None


def _patch_config(config_path: Path, compose: dict, conflicts: dict) -> bool:
    """Reassign the losing claimant of each conflict, in config.yaml.

    The patch has to land in the config, not the generated compose: compose is
    rebuilt from the config every time, so an edit there is reverted by the very
    next `labctl build`.
    """
    data = yaml.safe_load(config_path.read_text()) or {}
    services = data.get("services") or {}
    changed = False

    taken_ports = {
        binding for svc in (compose.get("services") or {}).values() for binding in host_ports(svc)
    }
    for binding, claimants in sorted(conflicts["ports"].items()):
        port = port_number(binding)
        for service_id in claimants[1:]:
            new_port = next_free_port(taken_ports, port + 1)
            field = _replace_value(services.get(service_id) or {}, port, new_port)
            if field:
                taken_ports.add(str(new_port))
                changed = True
                console.print(f"[yellow]  ↳ {service_id}.{field}: {port} → {new_port}[/yellow]")

    taken_hosts = {h.split(".", 1)[0] for h in conflicts["hosts"]}
    for host, claimants in sorted(conflicts["hosts"].items()):
        label = host.split(".", 1)[0]
        for service_id in claimants[1:]:
            candidate = service_id.replace("_", "-")
            suffix = 2
            while candidate in taken_hosts:
                candidate = f"{service_id.replace('_', '-')}-{suffix}"
                suffix += 1
            field = _replace_value(services.get(service_id) or {}, label, candidate)
            if field:
                taken_hosts.add(candidate)
                changed = True
                console.print(f"[yellow]  ↳ {service_id}.{field}: {label} → {candidate}[/yellow]")

    if changed:
        config_path.write_text(yaml.safe_dump(data, sort_keys=False))
    return changed


def _resolve_conflicts(generator, config_path: Path, reload, fix: bool):
    """Fail the build on a port/hostname conflict, or reassign it with --fix."""
    for _ in range(5):
        compose = generator.generate_compose()
        conflicts = find_conflicts(compose)
        if not any(conflicts.values()):
            return generator

        message = _conflict_message(conflicts)
        if not fix:
            raise HomeLabError(
                f"{message}\nRe-run with [cyan]labctl build --fix[/cyan] to reassign"
            )

        console.print("[yellow]⚠  Resolving conflicts:[/yellow]")
        if not _patch_config(config_path, compose, conflicts):
            raise HomeLabError(f"{message}\n--fix found no field to change — edit {config_path}")
        generator = reload()

    raise HomeLabError("Conflicts still present after 5 --fix passes")


def _write_terraform_dns(compose_file: Path) -> None:
    """Regenerate terraform/dns.tf.json from the compose file just written.

    Skipped when there is no terraform/ directory — the DNS records are only
    useful alongside the provider config that lives there.
    """
    terraform_dir = Path("terraform")
    if not (terraform_dir / "main.tf").exists():
        return

    with open(compose_file, "r") as f:
        compose = yaml.safe_load(f)

    count = save_dns_tf(compose, terraform_dir / "dns.tf.json")
    console.print(f"[dim]✓ Created terraform/dns.tf.json ({count} DNS records)[/dim]")


def _show_next_steps(config, output_path: Path) -> None:
    """Show next steps after build"""

    console.print("\n[bold]🎯 Next Steps:[/bold]")
    console.print(f"  1. Review generated files in [cyan]{output_path}[/cyan]")
    console.print("  2. Update environment variables in [cyan].env.template[/cyan]")
    console.print("  3. Deploy with: [cyan]labctl deploy[/cyan]")
    console.print("  4. Check status: [cyan]labctl status[/cyan]")

    # Show service URLs that will be available
    console.print("\n[bold]🌐 Services (after deployment):[/bold]")

    # Handle both v1 and v2 configs
    try:
        if hasattr(config, "get_service_urls"):
            urls = config.get_service_urls()
            for service, url in urls.items():
                console.print(f"  • {service.title()}: {url}")
        else:
            # Fallback for configs without get_service_urls method
            domain = getattr(config.core, "domain", "homelab.local")
            if isinstance(config, LabConfig):
                enabled_services = config.get_enabled_services()
                for service_id in enabled_services.keys():
                    console.print(f"  • {service_id.title()}: https://{service_id}.{domain}")
    except Exception:
        console.print("  [dim]Service URLs will be available after deployment[/dim]")

    console.print(
        f"\n[dim]💡 Deploy all services: "
        f"docker compose --env-file .env -f {output_path}/docker-compose.yml up -d[/dim]"
    )
