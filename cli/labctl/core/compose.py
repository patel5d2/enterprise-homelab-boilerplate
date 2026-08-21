"""
Schema-driven Docker Compose generator for Home Lab services
"""

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import jinja2
import yaml
from rich.console import Console

from .config import Config, LabConfig
from .services.schema import ServiceSchema, load_service_schemas
from .terraform import hostnames

console = Console()

# Where `labctl build` writes and `deploy`/`stop`/`logs` read. Project-relative
# on purpose: it is what `labctl init` creates, what .gitignore excludes, and
# what the Makefile's docker-* targets pass to `docker compose -f`. build and
# deploy used to derive it from the config file's parent (config/compose/),
# which meant `labctl stop` looked in a directory `labctl deploy` never used.
COMPOSE_DIR = Path("compose")

# Placeholder values for well-known .env variables. Anything not listed gets
# "your-<name>", which `labctl doctor` treats as unconfigured.
ENV_TEMPLATE_HINTS = {
    "TZ": "UTC",
    "TIMEZONE": "UTC",
    "DOMAIN": "homelab.example.com",
    "TRAEFIK_DASHBOARD_USERS": "admin:$$2y$$10$$replace-with-htpasswd-nb-output",
}


def compose_cmd(compose_file: Union[str, Path], *args: str) -> List[str]:
    """`docker compose` argv for a generated stack, wired to the project-root .env.

    Given `-f compose/docker-compose.yml`, compose looks for .env *beside the
    compose file*, so the root .env that `labctl init` writes was never read and
    every ${VAR} in the file silently became an empty string — a Traefik
    dashboard with no basic-auth users, a database with a blank password.

    The project directory is deliberately left alone: changing it would rename
    the compose project and orphan the volumes of anyone already deployed.
    """
    path = Path(compose_file)
    cmd = ["docker", "compose", "-f", str(path)]
    env_file = path.resolve().parent.parent / ".env"
    if env_file.exists():
        # A missing --env-file path is a hard error in compose, hence the check.
        cmd += ["--env-file", str(env_file)]
    return cmd + list(args)


def host_ports(service: Dict[str, Any]) -> List[str]:
    """The host-side bindings of one compose service: '8080/tcp', '127.0.0.1:5432/tcp'.

    Address and protocol are both kept in the key: 127.0.0.1:8080 does not clash
    with 0.0.0.0:8080, and one service publishing 53/tcp *and* 53/udp — which
    Pi-hole does — is not a clash with itself.
    """
    found: List[str] = []
    for entry in service.get("ports") or []:
        if isinstance(entry, dict):  # long syntax
            if entry.get("published"):
                found.append(f"{entry['published']}/{entry.get('protocol', 'tcp')}")
            continue
        text, _, protocol = str(entry).partition("/")
        parts = text.split(":")
        if len(parts) > 1:  # a lone '3000' is container-only: random host port
            found.append(f"{':'.join(parts[:-1])}/{protocol or 'tcp'}")
    return found


def find_conflicts(compose: Dict[str, Any]) -> Dict[str, Dict[str, List[str]]]:
    """Host ports and Traefik hostnames claimed by more than one service.

    Worth catching at build time: a port clash fails the whole `docker compose
    up` with a message that names neither service usefully, and two services
    sharing a Host() rule is worse — Traefik takes one and silently drops the
    other, so the stack looks healthy while a route is simply wrong.

    Returns ``{"ports": {binding: [service, …]}, "hosts": {host: [service, …]}}``
    containing only the entries with more than one claimant.
    """
    ports: Dict[str, List[str]] = {}
    hosts: Dict[str, List[str]] = {}

    for service_id, service in (compose.get("services") or {}).items():
        for binding in host_ports(service):
            ports.setdefault(binding, []).append(service_id)
        for host in hostnames({"services": {service_id: service}}):
            hosts.setdefault(host, []).append(service_id)

    # Names are deduplicated but the >1 test is on the raw count: one service
    # publishing the same binding twice is also a compose error, and reporting it
    # once by name is clearer than listing it twice.
    return {
        "ports": {k: sorted(set(v)) for k, v in ports.items() if len(v) > 1},
        "hosts": {k: sorted(set(v)) for k, v in hosts.items() if len(v) > 1},
    }


def port_number(binding: str) -> int:
    """The port out of a host binding: '127.0.0.1:5432/tcp' → 5432."""
    return int(str(binding).split("/")[0].rsplit(":", 1)[-1])


def next_free_port(taken: Any, start: int) -> int:
    """First port at or above ``start`` that nothing in ``taken`` claims."""
    claimed = {port_number(t) for t in taken}
    port = start
    while port in claimed:
        port += 1
    return port


class ComposeGenerator:
    """Schema-driven Docker Compose generator"""

    def __init__(
        self,
        config: Union[Config, LabConfig, dict],
        schemas: Optional[Dict[str, ServiceSchema]] = None,
    ):
        self.config = config
        self.schemas = schemas or {}
        self.services = {}
        self.networks = {"traefik": {"external": True, "name": "traefik"}}
        self.volumes = {}
        self.env_vars = {}

        # Load schemas if not provided
        if not self.schemas and hasattr(config, "services"):
            try:
                schemas_path = Path("config/services-v2")
                if schemas_path.exists():
                    self.schemas = load_service_schemas(str(schemas_path))
            except Exception as e:
                console.print(f"[yellow]Warning: Could not load service schemas: {e}[/yellow]")

    def _get_enabled_services(self) -> Dict[str, Any]:
        """Get enabled services from config in a consistent format"""
        if isinstance(self.config, LabConfig):
            return self.config.get_enabled_services()
        elif isinstance(self.config, dict) and "services" in self.config:
            # New dict format
            return {k: v for k, v in self.config["services"].items() if v.get("enabled", False)}
        elif hasattr(self.config, "proxy") and hasattr(self.config, "databases"):
            # Legacy Config object format
            enabled = {}
            if self.config.proxy.traefik:
                enabled["traefik"] = {"enabled": True}
            if self.config.databases.postgresql:
                enabled["postgresql"] = {"enabled": True}
            if self.config.databases.redis:
                enabled["redis"] = {"enabled": True}
            if self.config.monitoring.enabled:
                enabled["monitoring"] = {"enabled": True}
            # Add other legacy mappings as needed
            return enabled
        else:
            return {}

    def _generate_service_from_schema(
        self, service_id: str, service_config: Any, schema: ServiceSchema
    ) -> Optional[Dict[str, Any]]:
        """Generate Docker Compose service definition from schema"""
        if not schema.compose:
            console.print(
                f"[yellow]Warning: No compose configuration in schema for {service_id}[/yellow]"
            )
            return None

        try:
            return self._build_service_from_schema(service_id, service_config, schema)
        except Exception as e:
            console.print(f"[red]Error generating service {service_id}: {e}[/red]")
            console.print(f"[yellow]Falling back to legacy generation for {service_id}[/yellow]")
            return self._generate_service_legacy(service_id, service_config)

    def _build_service_from_schema(
        self, service_id: str, service_config: Any, schema: ServiceSchema
    ) -> Dict[str, Any]:
        """Build service configuration from schema (with error handling)"""
        if not schema.compose.image:
            raise ValueError(f"Service {service_id} schema missing required 'image' field")

        # Honor the schema's own container_name/restart/networks instead of hardcoding.
        # container_name matters for cross-service DNS: nextcloud reaches the database
        # at host `postgres` only because postgresql's schema names its container that.
        compose_service = {
            "image": schema.compose.image,
            "container_name": schema.compose.container_name or service_id,
            "restart": schema.compose.restart or "unless-stopped",
            "networks": schema.compose.networks or ["traefik"],
            **self._default_hardening(schema),
        }

        try:
            # Add environment variables
            if schema.compose.environment:
                environment = self._build_environment_from_schema(
                    service_id, service_config, schema
                )
                if environment:
                    compose_service["environment"] = environment
        except Exception as e:
            console.print(
                f"[yellow]Warning: Failed to build environment for {service_id}: {e}[/yellow]"
            )

        try:
            # Add ports
            if schema.compose.ports:
                ports = self._build_ports_from_schema(service_id, service_config, schema)
                if ports:
                    compose_service["ports"] = ports
        except Exception as e:
            console.print(f"[yellow]Warning: Failed to build ports for {service_id}: {e}[/yellow]")

        try:
            # Add volumes
            if schema.compose.volumes:
                volumes = self._build_volumes_from_schema(service_id, service_config, schema)
                if volumes:
                    compose_service["volumes"] = volumes
                    self._register_volumes(service_id, volumes)
        except Exception as e:
            console.print(
                f"[yellow]Warning: Failed to build volumes for {service_id}: {e}[/yellow]"
            )

        try:
            # Add labels (especially Traefik)
            if schema.compose.labels:
                labels = self._build_labels_from_schema(service_id, service_config, schema)
                if labels:
                    compose_service["labels"] = labels
        except Exception as e:
            console.print(f"[yellow]Warning: Failed to build labels for {service_id}: {e}[/yellow]")

        try:
            # Add dependencies
            if schema.compose.depends_on:
                depends_on = self._build_depends_on_from_schema(schema)
                if depends_on:
                    compose_service["depends_on"] = depends_on
        except Exception as e:
            console.print(
                f"[yellow]Warning: Failed to build dependencies for {service_id}: {e}[/yellow]"
            )

        try:
            # Add health check
            healthcheck_enabled = True
            if isinstance(service_config, dict):
                healthcheck_enabled = service_config.get("healthcheck_enabled", True)
            else:
                healthcheck_enabled = getattr(service_config, "healthcheck_enabled", True)

            if schema.compose.healthcheck and healthcheck_enabled:
                healthcheck = self._build_healthcheck_from_schema(
                    service_id, service_config, schema
                )
                if healthcheck:
                    compose_service["healthcheck"] = healthcheck
        except Exception as e:
            console.print(
                f"[yellow]Warning: Failed to build healthcheck for {service_id}: {e}[/yellow]"
            )

        # Add any additional compose properties
        try:
            if hasattr(schema.compose, "command") and schema.compose.command:
                command = schema.compose.command
                if isinstance(command, str):
                    compose_service["command"] = self._substitute_template(
                        command, service_id, service_config
                    )
                elif isinstance(command, list):
                    compose_service["command"] = [
                        self._substitute_template(cmd, service_id, service_config)
                        for cmd in command
                    ]

            if hasattr(schema.compose, "entrypoint") and schema.compose.entrypoint:
                entrypoint = schema.compose.entrypoint
                if isinstance(entrypoint, str):
                    compose_service["entrypoint"] = self._substitute_template(
                        entrypoint, service_id, service_config
                    )
                elif isinstance(entrypoint, list):
                    compose_service["entrypoint"] = [
                        self._substitute_template(ep, service_id, service_config)
                        for ep in entrypoint
                    ]

            if hasattr(schema.compose, "cap_add") and schema.compose.cap_add:
                compose_service["cap_add"] = schema.compose.cap_add

            if hasattr(schema.compose, "privileged") and schema.compose.privileged:
                compose_service["privileged"] = schema.compose.privileged

            if hasattr(schema.compose, "dns") and schema.compose.dns:
                compose_service["dns"] = schema.compose.dns

            if hasattr(schema.compose, "devices") and schema.compose.devices:
                compose_service["devices"] = schema.compose.devices
        except Exception as e:
            console.print(
                f"[yellow]Warning: Failed to add additional properties "
                f"for {service_id}: {e}[/yellow]"
            )

        return compose_service

    def _default_hardening(self, schema: Optional[ServiceSchema] = None) -> Dict[str, Any]:
        """Security and operational defaults applied to every generated service.

        - no-new-privileges blocks privilege escalation via setuid binaries
          (skipped for privileged services, where it has no effect anyway)
        - log rotation prevents unbounded json-file logs from filling the disk
        """
        hardening: Dict[str, Any] = {
            "logging": {
                "driver": "json-file",
                "options": {"max-size": "10m", "max-file": "3"},
            }
        }

        is_privileged = bool(
            schema and schema.compose and getattr(schema.compose, "privileged", False)
        )
        if not is_privileged:
            hardening["security_opt"] = ["no-new-privileges:true"]

        return hardening

    def _generate_service_legacy(
        self, service_id: str, service_config: Any
    ) -> Optional[Dict[str, Any]]:
        """Fallback generation for services without schemas"""
        console.print(f"[yellow]Warning: Using legacy generation for {service_id}[/yellow]")

        # Basic service structure
        compose_service = {
            "container_name": service_id,
            "restart": "unless-stopped",
            "networks": ["traefik"],
            **self._default_hardening(),
        }

        # Try to determine image from service ID
        image_mappings = {
            "traefik": "traefik:v3.1",
            "postgresql": "postgres:16",
            "redis": "redis:7-alpine",
            "monitoring": "prom/prometheus:latest",
            "grafana": "grafana/grafana:latest",
            "vaultwarden": "vaultwarden/server:latest",
            "nextcloud": "nextcloud:27",
            "pihole": "pihole/pihole:latest",
        }

        compose_service["image"] = image_mappings.get(service_id, f"{service_id}:latest")

        return compose_service

    def _env_list(self, service_id: str, service_config: Any, env_sources: List[Any]) -> List[str]:
        """Build environment variable strings from a list of ComposeEnvSource items."""
        environment = []
        for env_source in env_sources:
            env_key = env_source.key
            env_value = None

            # value_map must be checked before from_field: it *requires* from_field,
            # so the from_field branch would otherwise shadow it and emit the raw
            # field value (e.g. ACME_CASERVER=production instead of the ACME URL).
            if env_source.value_map and env_source.from_field:
                field_value = self._field_value(service_id, service_config, env_source.from_field)
                if field_value is not None and str(field_value) in env_source.value_map:
                    env_value = env_source.value_map[str(field_value)]

            elif env_source.from_field:
                # Get value from service configuration
                if hasattr(service_config, env_source.from_field):
                    env_value = getattr(service_config, env_source.from_field)
                elif isinstance(service_config, dict):
                    env_value = service_config.get(env_source.from_field)

                    # If not in service config, try global env_vars
                    if env_value is None:
                        if (
                            hasattr(self.config, "env_vars")
                            and env_source.from_field.upper() in self.config.env_vars
                        ):
                            env_value = f"${{{env_source.from_field.upper()}}}"
                        elif isinstance(self.config, dict) and "env_vars" in self.config:
                            if env_source.from_field.upper() in self.config["env_vars"]:
                                env_value = f"${{{env_source.from_field.upper()}}}"

            elif env_source.from_service:
                # Get value from another service (e.g., postgresql.host)
                service_name, field = env_source.from_service.split(".", 1)
                env_value = f"${service_name.upper()}_{field.upper()}"

            elif env_source.value:
                # Literal value — still substituted, so ${global:domain} and friends
                # resolve here rather than reaching the compose file verbatim.
                env_value = self._substitute_template(
                    str(env_source.value), service_id, service_config
                )

            elif env_source.template:
                # Use template with variable substitution
                env_value = self._substitute_template(
                    env_source.template, service_id, service_config
                )

            # Config may omit optional fields; fall back to the schema's declared default
            # so no ${field} placeholder or empty value reaches the compose file.
            if env_value is None and env_source.from_field:
                env_value = self._schema_defaults(service_id).get(env_source.from_field)

            # Apply condition if present
            if env_source.condition and not self._evaluate_condition(
                env_source.condition, service_config, service_id=service_id
            ):
                continue

            if env_value is not None:
                environment.append(f"{env_key}={env_value}")

        return environment

    def _build_environment_from_schema(
        self, service_id: str, service_config: Any, schema: ServiceSchema
    ) -> List[str]:
        """Build environment variables from schema and config"""
        environment = self._env_list(service_id, service_config, schema.compose.environment or [])

        # Add custom environment variables
        custom_env = self._get_custom_environment(service_id)
        for key, value in custom_env.items():
            environment.append(f"{key}={value}")

        return environment

    def _build_ports_from_schema(
        self, service_id: str, service_config: Any, schema: ServiceSchema
    ) -> List[str]:
        """Build port mappings from schema"""
        return [
            self._substitute_template(port_spec, service_id, service_config)
            for port_spec in schema.compose.ports
        ]

    def _build_volumes_from_schema(
        self, service_id: str, service_config: Any, schema: ServiceSchema
    ) -> List[str]:
        """Build volume mappings from schema"""
        volumes = []

        for volume_spec in schema.compose.volumes:
            # Handle named volumes (service_name_data:/path)
            if "${SERVICE_DATA_DIR}" in volume_spec:
                volume_spec = volume_spec.replace("${SERVICE_DATA_DIR}", f"{service_id}_data")

            volumes.append(volume_spec)

        return volumes

    def _build_labels_from_schema(
        self, service_id: str, service_config: Any, schema: ServiceSchema
    ) -> List[str]:
        """Build Traefik labels from schema"""
        labels = []

        for label_spec in schema.compose.labels:
            # Handle template substitution using the centralized method
            label = self._substitute_template(label_spec, service_id, service_config)

            # Handle legacy manual substitutions (if any remain not covered by _substitute_template)
            if hasattr(service_config, "domain") and service_config.domain:
                if "${SERVICE_DOMAIN}" in label:
                    label = label.replace("${SERVICE_DOMAIN}", service_config.domain)

            labels.append(label)

        return labels

    def _build_depends_on_from_schema(self, schema: ServiceSchema) -> Dict[str, Dict[str, str]]:
        """Build depends_on configuration with health checks"""
        depends_on = {}

        for dep_service in schema.compose.depends_on:
            depends_on[dep_service] = {"condition": "service_healthy"}

        return depends_on

    def _build_healthcheck_from_schema(
        self, service_id: str, service_config: Any, schema: ServiceSchema
    ) -> Dict[str, Any]:
        """Build healthcheck configuration"""
        if not schema.compose.healthcheck:
            return {}

        test = schema.compose.healthcheck.test
        if isinstance(test, list):
            # Substitute, then drop args that rendered empty (conditional flags)
            test = [self._substitute_template(str(t), service_id, service_config) for t in test]
            test = [t for t in test if t.strip()]
        elif isinstance(test, str):
            test = self._substitute_template(test, service_id, service_config)

        healthcheck = {
            "test": test,
            "interval": schema.compose.healthcheck.interval or "30s",
            "timeout": schema.compose.healthcheck.timeout or "5s",
            "retries": schema.compose.healthcheck.retries or 3,
            "start_period": schema.compose.healthcheck.start_period or "10s",
        }

        return healthcheck

    def _schema_defaults(self, service_id: str) -> Dict[str, Any]:
        """Declared defaults for a service's schema fields.

        The user's config only stores fields they were asked about, so anything
        left at its default is absent from ``service_config``. Templates and
        ``from_field`` lookups need these or they render ``${field}`` literally.
        """
        schema = self.schemas.get(service_id)
        if not schema:
            return {}
        return {f.key: f.default for f in schema.fields if f.default is not None}

    def _field_value(self, service_id: str, service_config: Any, field: str) -> Any:
        """Resolve a field from the service config, falling back to schema default then core."""
        value = self._config_values(service_config).get(field)
        if value is not None:
            return value
        defaults = self._schema_defaults(service_id)
        return defaults[field] if field in defaults else self._core_values().get(field)

    def _core_values(self) -> Dict[str, Any]:
        """Global settings a schema field may reference by its bare name.

        Several schemas declare ``domain``/``email`` as required fields, but the
        wizard stores them once under ``core:`` instead of repeating them per
        service. Without this fallback they render as a literal ``${domain}``,
        which turns a Traefik router rule into ``Host(`traefik.${domain}`)``.
        """
        return {"domain": self._get_domain(), "email": self._get_email()}

    def _config_values(self, service_config: Any) -> Dict[str, Any]:
        """Service config as a plain dict, including pydantic extra fields.

        ``BaseServiceConfig`` sets ``extra="allow"`` because that is where every
        schema-declared field lands. pydantic v2 keeps extras in
        ``__pydantic_extra__`` rather than ``__dict__``, so reading ``__dict__``
        silently dropped every answer the wizard collected and left each service
        running on its schema default.
        """
        if isinstance(service_config, dict):
            return dict(service_config)
        if hasattr(service_config, "model_dump"):
            return service_config.model_dump()
        return dict(getattr(service_config, "__dict__", {}))

    def _substitute_template(self, template: str, service_id: str, service_config: Any) -> str:
        """Substitute template variables with actual values"""
        # Create Jinja2 environment with custom delimiters (ChristianLempa style).
        # Autoescape is irrelevant here (YAML, not HTML); undefined variables
        # render as empty strings to keep backward compatibility.
        jinja_env = jinja2.Environment(  # nosec B701
            variable_start_string="<<",
            variable_end_string=">>",
            block_start_string="<%",
            block_end_string="%>",
            comment_start_string="<#",
            comment_end_string="#>",
        )

        if hasattr(self.config, "env_vars"):
            env_vars = self.config.env_vars
        elif isinstance(self.config, dict):
            env_vars = self.config.get("env_vars", {})
        else:
            env_vars = {}

        # Prepare context for Jinja2
        context = {
            "service": service_id,
            "SERVICE_ID": service_id,
            "DOMAIN": self._get_domain(),
            "env": env_vars,
        }

        # Lowest to highest precedence: core globals, schema defaults, user config.
        context.update(self._core_values())
        context.update(self._schema_defaults(service_id))
        context.update(
            {k: v for k, v in self._config_values(service_config).items() if v is not None}
        )

        try:
            jinja_template = jinja_env.from_string(template)
            result = jinja_template.render(**context)
        except jinja2.TemplateError as e:
            console.print(
                f"[yellow]Warning: Template rendering failed for {service_id}: {e}[/yellow]"
            )
            result = template

        # ${from_field:x} is just a verbose spelling of ${x} — normalise it here so
        # there is exactly one substitution path for schema fields.
        result = re.sub(r"\$\{from_field:(\w+)\}", r"${\1}", result)

        # Replace ${field} from the same sources, highest precedence first —
        # str.replace consumes the placeholder, so whoever runs first wins.
        for source in (
            self._config_values(service_config),
            self._schema_defaults(service_id),
            self._core_values(),
        ):
            for key, value in source.items():
                if value is not None:
                    result = result.replace(f"${{{key}}}", str(value))

        # Replace common template variables
        result = result.replace("${service}", service_id)
        result = result.replace("${SERVICE_ID}", service_id)
        result = result.replace("${DOMAIN}", self._get_domain())
        result = result.replace("${global:domain}", self._get_domain())
        result = result.replace("${global:email}", self._get_email())

        # Handle environment variable references
        env_pattern = r"\$\{ENV:([^}]+)\}"
        env_matches = re.findall(env_pattern, result)
        for env_var in env_matches:
            if hasattr(self.config, "env_vars") and env_var in self.config.env_vars:
                result = result.replace(f"${{ENV:{env_var}}}", str(self.config.env_vars[env_var]))
            elif (
                isinstance(self.config, dict)
                and "env_vars" in self.config
                and env_var in self.config["env_vars"]
            ):
                result = result.replace(
                    f"${{ENV:{env_var}}}", str(self.config["env_vars"][env_var])
                )

        # Handle generate:htpasswd
        if "${generate:htpasswd" in result:
            # Pattern: ${generate:htpasswd:user_field:pass_field}
            pattern = r"\$\{generate:htpasswd:(\w+):(\w+)\}"
            matches = re.findall(pattern, result)
            for user_field, pass_field in matches:
                # Try to find values in config
                user_val = "admin"
                if isinstance(service_config, dict):
                    user_val = service_config.get(user_field, "admin")
                elif hasattr(service_config, user_field):
                    user_val = getattr(service_config, user_field)
                elif user_field == "dashboard_user" and hasattr(
                    service_config, "dashboard_username"
                ):
                    user_val = getattr(service_config, "dashboard_username")

                # For password/hash, check if we have a pre-calculated hash
                hash_val = None
                if (
                    hasattr(service_config, "dashboard_auth_hash")
                    and service_config.dashboard_auth_hash
                ):
                    hash_val = service_config.dashboard_auth_hash

                # If no hash, use a placeholder or environment variable
                if not hash_val:
                    replacement = "${TRAEFIK_DASHBOARD_USERS}"
                else:
                    replacement = f"{user_val}:{hash_val}"

                target_str = f"${{generate:htpasswd:{user_field}:{pass_field}}}"
                result = result.replace(target_str, replacement)

        # Anything still unresolved is a schema field with no default (typically a
        # secret). Emit a compose variable reference so the value comes from .env at
        # deploy time instead of being inlined here or leaking as a literal ${field}.
        schema = self.schemas.get(service_id)
        if schema and "${" in result:
            for field in schema.fields:
                placeholder = f"${{{field.key}}}"
                if placeholder in result:
                    result = result.replace(
                        placeholder, f"${{{service_id.upper()}_{field.key.upper()}}}"
                    )

        return result

    def _evaluate_condition(
        self, condition: str, service_config: Any, service_id: Optional[str] = None
    ) -> bool:
        """Evaluate conditions for environment variables, sidecars, and visibility.

        Supports:
          - '||' / ' or ' (disjunction)
          - '&&' / ' and ' (conjunction)
          - 'field == "val"' / 'field == val' / 'field == true' / 'field == false'
          - 'field != "val"' / 'field != val' / 'field != ""'
          - 'has_field'
          - '!field'
          - 'field' (truthiness)
        """
        if not condition:
            return True

        condition = condition.strip()

        # Handle OR
        if "||" in condition:
            return any(
                self._evaluate_condition(part.strip(), service_config, service_id)
                for part in condition.split("||")
            )
        if " or " in condition:
            return any(
                self._evaluate_condition(part.strip(), service_config, service_id)
                for part in condition.split(" or ")
            )

        # Handle AND
        if "&&" in condition:
            return all(
                self._evaluate_condition(part.strip(), service_config, service_id)
                for part in condition.split("&&")
            )
        if " and " in condition:
            return all(
                self._evaluate_condition(part.strip(), service_config, service_id)
                for part in condition.split(" and ")
            )

        # Helper to get field value
        def get_val(f_name: str) -> Any:
            f_name = f_name.strip()
            if service_id:
                val = self._field_value(service_id, service_config, f_name)
                if val is not None:
                    return val
            if isinstance(service_config, dict):
                return service_config.get(f_name)
            elif hasattr(service_config, f_name):
                return getattr(service_config, f_name)
            return None

        def clean_operand(op: str) -> str:
            op = op.strip()
            if (op.startswith('"') and op.endswith('"')) or (
                op.startswith("'") and op.endswith("'")
            ):
                return op[1:-1]
            return op

        # != comparison
        if "!=" in condition:
            field, expected = condition.split("!=", 1)
            actual = get_val(field)
            expected_clean = clean_operand(expected)
            if expected_clean.lower() in ("true", "false"):
                exp_bool = expected_clean.lower() == "true"
                act_bool = bool(actual) if actual is not None else False
                return act_bool != exp_bool
            if actual is None:
                actual_str = ""
            else:
                actual_str = str(actual)
            return actual_str != expected_clean

        # == comparison
        if "==" in condition:
            field, expected = condition.split("==", 1)
            actual = get_val(field)
            expected_clean = clean_operand(expected)
            if expected_clean.lower() in ("true", "false"):
                exp_bool = expected_clean.lower() == "true"
                act_bool = bool(actual) if actual is not None else False
                return act_bool == exp_bool
            if actual is None:
                actual_str = ""
            else:
                actual_str = str(actual)
            return actual_str == expected_clean

        # Single = comparison
        if "=" in condition:
            field, expected = condition.split("=", 1)
            actual = get_val(field)
            expected_clean = clean_operand(expected)
            if expected_clean.lower() in ("true", "false"):
                exp_bool = expected_clean.lower() == "true"
                act_bool = bool(actual) if actual is not None else False
                return act_bool == exp_bool
            if actual is None:
                actual_str = ""
            else:
                actual_str = str(actual)
            return actual_str == expected_clean

        # has_ check
        if condition.startswith("has_"):
            field_name = condition[4:].strip()
            val = get_val(field_name)
            return val is not None and val != ""

        # Negation !
        if condition.startswith("!"):
            field_name = condition[1:].strip()
            val = get_val(field_name)
            return not bool(val)

        # Default: truthiness
        val = get_val(condition)
        return bool(val)

    def _build_additional_services(
        self, service_id: str, service_config: Any, schema: ServiceSchema
    ) -> Dict[str, Any]:
        """Build additional services declared under schema.compose.additional_services"""
        additional = {}
        if not schema.compose or not schema.compose.additional_services:
            return additional

        for sidecar_id, sidecar in schema.compose.additional_services.items():
            if sidecar.enabled_when and not self._evaluate_condition(
                sidecar.enabled_when, service_config, service_id=service_id
            ):
                continue

            sidecar_dict: Dict[str, Any] = {
                "image": sidecar.image,
                "container_name": sidecar.container_name or sidecar_id,
                "restart": sidecar.restart or "unless-stopped",
                "networks": sidecar.networks or ["traefik"],
                **self._default_hardening(schema),
            }

            if sidecar.environment:
                sidecar_dict["environment"] = self._env_list(
                    service_id, service_config, sidecar.environment
                )

            if sidecar.ports:
                sidecar_dict["ports"] = [
                    self._substitute_template(p, service_id, service_config) for p in sidecar.ports
                ]

            if sidecar.volumes:
                vols = [
                    self._substitute_template(v, service_id, service_config)
                    for v in sidecar.volumes
                ]
                sidecar_dict["volumes"] = vols
                self._register_volumes(sidecar_id, vols)

            if sidecar.labels:
                sidecar_dict["labels"] = [
                    self._substitute_template(lbl, service_id, service_config)
                    for lbl in sidecar.labels
                ]

            if sidecar.depends_on:
                sidecar_dict["depends_on"] = {
                    dep: {"condition": dep_cfg.condition}
                    for dep, dep_cfg in sidecar.depends_on.items()
                }

            if sidecar.command:
                if isinstance(sidecar.command, str):
                    sidecar_dict["command"] = self._substitute_template(
                        sidecar.command, service_id, service_config
                    )
                elif isinstance(sidecar.command, list):
                    sidecar_dict["command"] = [
                        self._substitute_template(c, service_id, service_config)
                        for c in sidecar.command
                    ]

            if sidecar.entrypoint:
                if isinstance(sidecar.entrypoint, str):
                    sidecar_dict["entrypoint"] = self._substitute_template(
                        sidecar.entrypoint, service_id, service_config
                    )
                elif isinstance(sidecar.entrypoint, list):
                    sidecar_dict["entrypoint"] = [
                        self._substitute_template(ep, service_id, service_config)
                        for ep in sidecar.entrypoint
                    ]

            if sidecar.cap_add:
                sidecar_dict["cap_add"] = sidecar.cap_add

            if sidecar.privileged:
                sidecar_dict["privileged"] = sidecar.privileged

            if sidecar.devices:
                sidecar_dict["devices"] = sidecar.devices

            additional[sidecar_id] = sidecar_dict

        return additional

    def _get_custom_environment(self, service_id: str) -> Dict[str, str]:
        """Get custom environment variables for a service"""
        if isinstance(self.config, LabConfig):
            return self.config.custom_env.get(service_id, {})
        elif isinstance(self.config, dict) and "custom_env" in self.config:
            return self.config["custom_env"].get(service_id, {})
        else:
            return {}

    def _get_domain(self) -> str:
        """Get the primary domain from config"""
        if isinstance(self.config, LabConfig):
            return self.config.core.domain
        elif isinstance(self.config, dict) and "core" in self.config:
            return self.config["core"].get("domain", "homelab.local")
        elif hasattr(self.config, "core"):
            return self.config.core.domain
        else:
            return "homelab.local"

    def _get_email(self) -> str:
        """Get the admin email from config"""
        if isinstance(self.config, LabConfig):
            return self.config.core.email
        elif isinstance(self.config, dict) and "core" in self.config:
            return self.config["core"].get("email", "admin@example.com")
        elif hasattr(self.config, "core"):
            return self.config.core.email
        else:
            return "admin@example.com"

    def _register_volumes(self, service_id: str, volumes: List[str]) -> None:
        """Register named volumes for the compose file"""
        for volume_spec in volumes:
            if ":" in volume_spec:
                volume_name = volume_spec.split(":")[0]
                if not volume_name.startswith("./") and not volume_name.startswith("/"):
                    # This is a named volume
                    self.volumes[volume_name] = None

    def generate_compose(self) -> Dict[str, Any]:
        """Generate complete docker-compose configuration"""
        self.services = {}
        self.volumes = {}
        # Get enabled services
        enabled_services = self._get_enabled_services()

        # Generate services using schemas or legacy fallback
        for service_id, service_config in enabled_services.items():
            if service_id in self.schemas:
                # Use schema-based generation
                schema = self.schemas[service_id]
                compose_service = self._generate_service_from_schema(
                    service_id, service_config, schema
                )
                if compose_service:
                    self.services[service_id] = compose_service

                # Also generate additional sidecar services if declared
                sidecars = self._build_additional_services(service_id, service_config, schema)
                for sidecar_id, sidecar_service in sidecars.items():
                    self.services[sidecar_id] = sidecar_service
            else:
                # Use legacy generation
                compose_service = self._generate_service_legacy(service_id, service_config)
                if compose_service:
                    self.services[service_id] = compose_service

        # Note: the top-level "version" key is obsolete in the Compose
        # Specification and triggers a warning in Docker Compose v2+.
        return {
            "services": self.services,
            "networks": self.networks,
            "volumes": self.volumes,
        }

    def save_compose_file(self, file_path: Path) -> None:
        """Save Docker Compose configuration to file"""
        compose_config = self.generate_compose()

        # Validate compose configuration before saving
        validation_errors = self._validate_compose_config(compose_config)
        if validation_errors:
            console.print("[yellow]⚠️  Compose validation warnings:[/yellow]")
            for error in validation_errors:
                console.print(f"  • {error}")

        # Ensure directory exists
        file_path.parent.mkdir(parents=True, exist_ok=True)

        with open(file_path, "w") as f:
            # Write header comment
            f.write("# Docker Compose configuration for Home Lab\n")
            f.write("# Generated by labctl - do not edit manually\n\n")
            yaml.dump(compose_config, f, default_flow_style=False, indent=2, sort_keys=False)

    def save_env_template(self, file_path: Path) -> None:
        """Write a .env template covering every variable the compose file references.

        Derived from the generated compose rather than hand-maintained: a service
        referencing ``${GRAFANA_ADMIN_PASSWORD}`` with no matching .env entry
        silently starts with an empty password, and that drift is invisible.
        """
        compose_config = self.generate_compose()
        referenced = sorted(set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)\}", yaml.dump(compose_config))))

        lines = [
            "# Home Lab Environment Variables Template",
            "# Generated by labctl from the compose file — every variable below is",
            "# referenced by at least one service. Copy to .env and fill in the values.",
            "# DO NOT COMMIT .env TO VERSION CONTROL",
            "",
        ]
        for name in referenced:
            lines.append(f"{name}={ENV_TEMPLATE_HINTS.get(name, f'your-{name.lower()}')}")

        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("\n".join(lines) + "\n")

    def generate_env_vars(self) -> Dict[str, str]:
        """Generate environment variables for .env file"""
        env_vars = {}

        # Add basic environment variables
        env_vars["TZ"] = "UTC"

        # Add service-specific environment variables from config
        if isinstance(self.config, dict) and "env_vars" in self.config:
            env_vars.update(self.config["env_vars"])
        elif hasattr(self.config, "env_vars"):
            env_vars.update(self.config.env_vars)

        return env_vars

    def _validate_compose_config(self, compose_config: Dict[str, Any]) -> List[str]:
        """Validate generated compose configuration and return warnings"""
        warnings = []

        services = compose_config.get("services", {})

        # Check for missing essential fields
        for service_id, service in services.items():
            if not service.get("image"):
                warnings.append(f"Service '{service_id}' missing image specification")

            if not service.get("container_name"):
                warnings.append(f"Service '{service_id}' missing container name")

            # Check for deprecated fields
            if "links" in service:
                warnings.append(
                    f"Service '{service_id}' uses deprecated 'links'. Use 'depends_on' instead"
                )

            # Check port conflicts
            ports = service.get("ports", [])
            for port in ports:
                if isinstance(port, str) and ":" in port:
                    host_port = port.split(":")[0]
                    if host_port.isdigit() and int(host_port) < 1024:
                        warnings.append(f"Service '{service_id}' uses privileged port {host_port}")

        # Check for missing networks
        networks = compose_config.get("networks", {})
        if "traefik" not in networks:
            warnings.append("Missing 'traefik' network definition")

        # Check for orphaned volumes
        volumes = compose_config.get("volumes", {})
        used_volumes = set()
        for service in services.values():
            for vol in service.get("volumes", []):
                if isinstance(vol, str) and ":" in vol:
                    vol_name = vol.split(":")[0]
                    if not vol_name.startswith("./") and not vol_name.startswith("/"):
                        used_volumes.add(vol_name)

        for volume_name in volumes:
            if volume_name not in used_volumes:
                warnings.append(f"Volume '{volume_name}' defined but not used")

        return warnings
