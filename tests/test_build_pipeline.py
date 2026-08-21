"""End-to-end guards on generated artifacts: compose, .env template, Terraform DNS.

These assert on the *output* of a build across every shipped service schema, which
is where the failures that actually break a deployment show up — an unsubstituted
${field} in a router rule, an ACME CA server set to "production" instead of a URL,
a compose variable no .env template declares.
"""

import json
import re
from pathlib import Path

import yaml
from labctl.core.compose import ComposeGenerator
from labctl.core.config import LabConfig
from labctl.core.services import load_service_schemas
from labctl.core.terraform import dns_tf_json, hostnames, save_dns_tf

SERVICES_V2_DIR = Path(__file__).parent.parent / "config" / "services-v2"
DOMAIN = "homelab.test"

# ${lowercase} is a schema field the generator failed to resolve; ${UPPERCASE} is a
# deliberate docker-compose variable resolved from .env at deploy time.
UNRESOLVED_FIELD = re.compile(r"\$\{[a-z][a-z0-9_]*\}")
COMPOSE_VAR = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")


def build_all():
    """Generate compose for every shipped service schema at once."""
    schemas = load_service_schemas(SERVICES_V2_DIR)
    config = {
        "core": {"domain": DOMAIN, "email": "admin@homelab.test", "timezone": "UTC"},
        "services": {service_id: {"enabled": True} for service_id in schemas},
        "env_vars": {},
    }
    generator = ComposeGenerator(config, schemas)
    return generator, generator.generate_compose()


class TestNoPlaceholderLeaks:
    def test_no_unresolved_schema_fields(self):
        """A ${field} reaching the compose file is a broken container, not a warning."""
        _, compose = build_all()
        leaked = UNRESOLVED_FIELD.findall(yaml.dump(compose))
        assert not leaked, f"unsubstituted schema fields in compose: {sorted(set(leaked))}"

    def test_value_map_resolves_to_mapped_value(self):
        """value_map used to be shadowed by from_field, emitting the raw field value."""
        schemas = load_service_schemas(SERVICES_V2_DIR)
        config = {
            "core": {"domain": DOMAIN, "email": "a@b.test", "timezone": "UTC"},
            "services": {"traefik": {"enabled": True, "acme_environment": "staging"}},
            "env_vars": {},
        }
        compose = ComposeGenerator(config, schemas).generate_compose()
        env = compose["services"]["traefik"]["environment"]
        ca_server = next(e for e in env if "ACME_CASERVER" in e).split("=", 1)[1]
        assert ca_server.startswith("https://"), ca_server
        assert "staging" in ca_server

    def test_schema_defaults_fill_unset_fields(self):
        """Config omits fields left at their default; templates still need them."""
        schemas = load_service_schemas(SERVICES_V2_DIR)
        config = {
            "core": {"domain": DOMAIN, "email": "a@b.test", "timezone": "UTC"},
            "services": {"vaultwarden": {"enabled": True}},
            "env_vars": {},
        }
        compose = ComposeGenerator(config, schemas).generate_compose()
        labels = " ".join(compose["services"]["vaultwarden"]["labels"])
        assert f".{DOMAIN}`)" in labels
        assert "${subdomain}" not in labels


class TestLabConfigPath:
    """The real CLI builds from a LabConfig, not a raw dict.

    BaseServiceConfig sets extra="allow", and pydantic v2 puts those extras in
    __pydantic_extra__ rather than __dict__ — so this path, not the dict path,
    is where dropped config values and unresolved ${domain} actually showed up.
    """

    @staticmethod
    def _build(services):
        schemas = load_service_schemas(SERVICES_V2_DIR)
        config = LabConfig(
            version=2,
            profile="prod",
            core={"domain": DOMAIN, "email": "a@b.test", "timezone": "UTC"},
            services=services,
        )
        return ComposeGenerator(config, schemas).generate_compose()

    def test_config_value_overrides_schema_default(self):
        """Wizard answers were silently discarded, leaving every service on its default."""
        compose = self._build({"redis": {"enabled": True, "max_memory": "3gb"}})
        command = yaml.dump(compose["services"]["redis"]["command"])
        assert "3gb" in command, command

    def test_core_domain_fills_service_domain_field(self):
        """traefik declares a required `domain` field the wizard stores under core:."""
        compose = self._build({"traefik": {"enabled": True}})
        labels = " ".join(compose["services"]["traefik"]["labels"])
        assert f"Host(`traefik.{DOMAIN}`)" in labels, labels
        # The .env fallback must not swallow a value core: already knows.
        assert "TRAEFIK_DOMAIN" not in labels

    def test_core_email_reaches_acme_config(self):
        compose = self._build({"traefik": {"enabled": True}})
        rendered = yaml.dump(compose["services"]["traefik"])
        assert "a@b.test" in rendered
        assert "${email}" not in rendered

    def test_sidecar_backup_service_generated(self):
        """postgresql with enable_backups: true emits postgres_backup sidecar."""
        compose = self._build({"postgresql": {"enabled": True, "enable_backups": True}})
        assert "postgresql" in compose["services"]
        assert "postgres_backup" in compose["services"]
        backup_svc = compose["services"]["postgres_backup"]
        assert backup_svc["container_name"] == "postgres-backup"
        assert "postgres_backups" in compose["volumes"]

    def test_depends_on_references_valid_compose_services(self):
        """nextcloud + postgresql + redis depends_on keys must all be in compose services."""
        compose = self._build(
            {
                "nextcloud": {"enabled": True},
                "postgresql": {"enabled": True},
                "redis": {"enabled": True},
            }
        )
        all_service_keys = set(compose["services"].keys())
        for service_name in ("nextcloud", "vaultwarden"):
            if service_name in compose["services"]:
                deps = compose["services"][service_name].get("depends_on", {})
                for dep in deps:
                    assert (
                        dep in all_service_keys
                    ), f"{service_name} depends on missing service key {dep}"

    def test_pihole_dns_preserved(self):
        """pihole custom dns list is emitted in compose output."""
        compose = self._build({"pihole": {"enabled": True}})
        assert "dns" in compose["services"]["pihole"]
        assert "127.0.0.1" in compose["services"]["pihole"]["dns"]


class TestEnvTemplate:
    def test_declares_every_compose_variable(self, tmp_path):
        """Missing entries start services with empty passwords, silently."""
        generator, compose = build_all()
        env_file = tmp_path / ".env.template"
        generator.save_env_template(env_file)

        declared = {
            line.split("=", 1)[0]
            for line in env_file.read_text().splitlines()
            if line and not line.startswith("#")
        }
        referenced = set(COMPOSE_VAR.findall(yaml.dump(compose)))
        assert referenced - declared == set(), f"undeclared in .env.template: {referenced-declared}"


class TestTerraformDns:
    def test_records_match_traefik_router_rules(self):
        _, compose = build_all()
        hosts = hostnames(compose)
        assert hosts, "no Traefik-routed hostnames found"
        assert all(h.endswith(DOMAIN) for h in hosts), hosts

        records = dns_tf_json(compose)["resource"]["cloudflare_dns_record"]
        assert len(records) == len(hosts)
        for record in records.values():
            # Required by the cloudflare provider v5 schema; ttl 1 means "automatic".
            assert record["type"] == "A"
            assert record["ttl"] == 1
            assert record["zone_id"] == "${var.cloudflare_zone_id}"
            assert record["content"] == "${var.homelab_ip}"

    def test_skips_unresolved_hostnames(self):
        """A leaked placeholder must never become a literal DNS record."""
        compose = {
            "services": {
                "broken": {"labels": ["traefik.http.routers.x.rule=Host(`${sub}.example.com`)"]},
                "ok": {"labels": ["traefik.http.routers.y.rule=Host(`ok.example.com`)"]},
            }
        }
        assert hostnames(compose) == ["ok.example.com"]

    def test_resource_names_are_valid_identifiers(self, tmp_path):
        _, compose = build_all()
        out = tmp_path / "dns.tf.json"
        count = save_dns_tf(compose, out)

        records = json.loads(out.read_text())["resource"]["cloudflare_dns_record"]
        assert count == len(records)
        for name in records:
            assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name), name
