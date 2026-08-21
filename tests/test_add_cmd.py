"""
Tests for `labctl add --from-compose` (Phase 3).

The docker-dependent acceptance gate lives in add_cmd itself and is skipped when
docker is absent; these tests cover the always-available part: an upstream
snippet becomes a schema that loads, lints, and generates.
"""

from pathlib import Path

import pytest
import yaml
from labctl.cli.commands import add_cmd
from labctl.core.exceptions import HomeLabError
from labctl.core.services.schema import load_service_schemas, validate_service_schema

FIXTURE = Path(__file__).parent / "fixtures" / "upstream-jellyfin.yml"


def _schemas_dir(tmp_path):
    """Schema output dir, kept separate from source files so the loader ignores them."""
    target = tmp_path / "schemas"
    target.mkdir(exist_ok=True)
    return target


def _source(tmp_path, name, text):
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    path = src / name
    path.write_text(text)
    return path


def _import(tmp_path, source, **kwargs):
    target = _schemas_dir(tmp_path)
    add_cmd.run(from_compose=str(source), schemas_dir=str(target), **kwargs)
    return load_service_schemas(target, reload=True)


class TestAddFromCompose:
    def test_imports_fixture_into_valid_schema(self, tmp_path):
        schemas = _import(tmp_path, FIXTURE)

        assert "jellyfin" in schemas
        schema = schemas["jellyfin"]
        assert schema.maturity.value == "alpha"
        assert schema.compose.image == "jellyfin/jellyfin:10.9.11"
        # An imported schema must satisfy the same linter as a hand-written one.
        assert validate_service_schema(schema, all_service_ids=set(schemas)) == []

    def test_secret_env_becomes_generated_password(self, tmp_path):
        schemas = _import(tmp_path, FIXTURE)
        fields = {f.key: f for f in schemas["jellyfin"].fields}

        assert fields["api_key"].type.value == "password"
        assert fields["api_key"].generate is True
        # Non-secret settings keep the upstream value as their default.
        assert fields["tz"].default == "Etc/UTC"

    def test_env_name_case_is_preserved(self, tmp_path):
        """Env names are case-sensitive — uppercasing them changes the setting."""
        schemas = _import(tmp_path, FIXTURE)
        keys = {e.key for e in schemas["jellyfin"].compose.environment}
        assert "JELLYFIN_PublishedServerUrl" in keys

    def test_web_port_gets_traefik_route(self, tmp_path):
        schemas = _import(tmp_path, FIXTURE)
        labels = " ".join(schemas["jellyfin"].compose.labels)
        assert "traefik.enable=true" in labels
        assert "loadbalancer.server.port=8096" in labels

    def test_sexagesimal_port_survives_round_trip(self, tmp_path):
        """Unquoted `53:53` is a base-60 int in YAML; it must come back as a string."""
        source = _source(
            tmp_path,
            "dns.yml",
            "services:\n"
            "  resolver:\n"
            "    image: pihole/pihole:latest\n"
            "    ports:\n"
            "      - 53:53\n"
            "      - 8080:80\n",
        )
        schemas = _import(tmp_path, source)
        assert schemas["resolver"].compose.ports == ["53:53", "8080:80"]

    def test_multi_service_source_requires_choice(self, tmp_path):
        source = _source(
            tmp_path,
            "two.yml",
            "services:\n  a:\n    image: alpine:latest\n  b:\n    image: alpine:latest\n",
        )
        with pytest.raises(HomeLabError, match="--service"):
            _import(tmp_path, source)

    def test_existing_schema_not_clobbered_without_force(self, tmp_path):
        _import(tmp_path, FIXTURE)
        with pytest.raises(HomeLabError, match="--force"):
            _import(tmp_path, FIXTURE)

    def test_failed_verification_leaves_no_file(self, tmp_path):
        """A source with no image must be rejected before anything is written."""
        source = _source(tmp_path, "bad.yml", "services:\n  broken:\n    build: .\n")
        with pytest.raises(HomeLabError, match="image"):
            _import(tmp_path, source)
        assert not (_schemas_dir(tmp_path) / "broken.yaml").exists()

    def test_generated_schema_builds_a_compose_service(self, tmp_path):
        """The imported schema must actually drive the generator."""
        from labctl.core.compose import ComposeGenerator

        schemas = _import(tmp_path, FIXTURE)
        config = {
            "core": {"domain": "homelab.test", "email": "a@b.test"},
            "services": {"jellyfin": {"enabled": True}},
            "env_vars": {},
            "custom_env": {},
        }
        compose = ComposeGenerator(config, schemas=schemas).generate_compose()

        service = compose["services"]["jellyfin"]
        assert service["image"] == "jellyfin/jellyfin:10.9.11"
        rendered = yaml.dump(compose)
        assert "homelab.test" in rendered
        assert "${subdomain}" not in rendered
