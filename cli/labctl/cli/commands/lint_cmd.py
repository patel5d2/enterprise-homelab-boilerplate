"""
Lint command - validates service schemas for correctness, dead fields, and safe ports
"""

from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.table import Table

from ...core.exceptions import HomeLabError
from ...core.services.schema import load_service_schemas, validate_service_schema

console = Console()


def run(
    schemas_dir: Optional[str] = None,
    strict: bool = True,
) -> None:
    """Run lint checks across all service schemas in schemas_dir."""
    target_dir = Path(schemas_dir) if schemas_dir else Path("config/services-v2")
    if not target_dir.exists():
        raise HomeLabError(f"Schemas directory not found: {target_dir}")

    console.print(f"🔍 Linting service schemas in [cyan]{target_dir}[/cyan]...\n")

    try:
        schemas = load_service_schemas(target_dir, reload=True)
    except Exception as e:
        raise HomeLabError(f"Failed to load service schemas: {e}")

    if not schemas:
        console.print("[yellow]No service schemas found to lint.[/yellow]")
        return

    all_service_ids = set(schemas.keys())
    total_errors = 0
    total_schemas = len(schemas)

    table = Table(title="Service Schema Lint Results", show_header=True, header_style="bold blue")
    table.add_column("Service ID", style="cyan", width=20)
    table.add_column("Status", width=10)
    table.add_column("Details", style="dim")

    for service_id, schema in sorted(schemas.items()):
        errors = validate_service_schema(schema, all_service_ids=all_service_ids)
        if errors:
            total_errors += len(errors)
            error_details = "\n".join(f"• {e}" for e in errors)
            table.add_row(service_id, "[red]FAIL[/red]", error_details)
        else:
            table.add_row(service_id, "[green]PASS[/green]", "All fields wired & valid")

    console.print(table)

    if total_errors > 0:
        msg = f"Lint failed: found {total_errors} issue(s) across {total_schemas} schemas."
        console.print(f"\n[red]✗ {msg}[/red]")
        raise HomeLabError(msg)
    else:
        console.print(
            f"\n[green]✓ All {total_schemas} service schemas passed lint checks cleanly![/green]"
        )
