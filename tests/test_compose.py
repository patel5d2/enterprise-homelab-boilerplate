"""Tests for the Docker Compose generator, including security hardening defaults."""

from pathlib import Path

import yaml
from labctl.core.compose import ComposeGenerator, find_conflicts
from labctl.core.services import load_service_schemas

SERVICES_V2_DIR = Path(__file__).parent.parent / "config" / "services-v2"


def make_config(services):
    return {
        "core": {"domain": "homelab.test", "email": "admin@homelab.test", "timezone": "UTC"},
        "services": services,
        "env_vars": {},
    }


class TestComposeGeneration:
    def test_generates_enabled_services_only(self):
        schemas = load_service_schemas(SERVICES_V2_DIR)
        config = make_config(
            {
                "redis": {"enabled": True},
                "postgresql": {"enabled": False},
            }
        )
        compose = ComposeGenerator(config, schemas).generate_compose()
        assert "redis" in compose["services"]
        assert "postgresql" not in compose["services"]

    def test_no_obsolete_version_key(self):
        schemas = load_service_schemas(SERVICES_V2_DIR)
        config = make_config({"redis": {"enabled": True}})
        compose = ComposeGenerator(config, schemas).generate_compose()
        assert "version" not in compose

    def test_services_have_no_new_privileges(self):
        schemas = load_service_schemas(SERVICES_V2_DIR)
        config = make_config({"redis": {"enabled": True}, "grafana": {"enabled": True}})
        compose = ComposeGenerator(config, schemas).generate_compose()
        for service_id, service in compose["services"].items():
            assert "no-new-privileges:true" in service.get(
                "security_opt", []
            ), f"Service {service_id} missing no-new-privileges hardening"

    def test_services_have_log_rotation(self):
        schemas = load_service_schemas(SERVICES_V2_DIR)
        config = make_config({"redis": {"enabled": True}})
        compose = ComposeGenerator(config, schemas).generate_compose()
        logging = compose["services"]["redis"]["logging"]
        assert logging["driver"] == "json-file"
        assert logging["options"]["max-size"]

    def test_compose_file_is_valid_yaml(self, tmp_path):
        schemas = load_service_schemas(SERVICES_V2_DIR)
        config = make_config({"redis": {"enabled": True}})
        out = tmp_path / "docker-compose.yml"
        ComposeGenerator(config, schemas).save_compose_file(out)
        parsed = yaml.safe_load(out.read_text())
        assert "services" in parsed
        assert "redis" in parsed["services"]

    def test_restart_policy(self):
        schemas = load_service_schemas(SERVICES_V2_DIR)
        config = make_config({"redis": {"enabled": True}})
        compose = ComposeGenerator(config, schemas).generate_compose()
        assert compose["services"]["redis"]["restart"] == "unless-stopped"


class TestComposeCmd:
    """`docker compose` argv construction."""

    def test_env_file_points_at_project_root(self, tmp_path):
        """compose looks for .env beside the -f file; the root one must win."""
        from labctl.core.compose import compose_cmd

        (tmp_path / "compose").mkdir()
        compose_file = tmp_path / "compose" / "docker-compose.yml"
        compose_file.write_text("services: {}\n")
        (tmp_path / ".env").write_text("DOMAIN=lab.test\n")

        cmd = compose_cmd(compose_file, "up", "-d")

        assert cmd[:2] == ["docker", "compose"]
        assert "--env-file" in cmd
        assert cmd[cmd.index("--env-file") + 1] == str(tmp_path / ".env")
        assert cmd[-2:] == ["up", "-d"]

    def test_no_env_file_flag_when_absent(self, tmp_path):
        """A missing --env-file path is a hard error in compose."""
        from labctl.core.compose import compose_cmd

        (tmp_path / "compose").mkdir()
        compose_file = tmp_path / "compose" / "docker-compose.yml"
        compose_file.write_text("services: {}\n")

        assert "--env-file" not in compose_cmd(compose_file, "down")


class TestConflicts:
    """Port and hostname clashes must fail the build, not the deploy."""

    def test_host_ports_parses_every_shape(self):
        from labctl.core.compose import host_ports

        service = {
            "ports": [
                "8080:80",
                "127.0.0.1:5432:5432",
                "53:53/udp",
                "3000",
                {"published": 9090, "target": 9090},
            ]
        }
        assert host_ports(service) == ["8080/tcp", "127.0.0.1:5432/tcp", "53/udp", "9090/tcp"]

    def test_finds_port_and_hostname_clashes(self):
        from labctl.core.compose import find_conflicts

        compose = {
            "services": {
                "a": {
                    "ports": ["8080:80"],
                    "labels": ["traefik.http.routers.a.rule=Host(`x.lab`)"],
                },
                "b": {
                    "ports": ["8080:81"],
                    "labels": ["traefik.http.routers.b.rule=Host(`x.lab`)"],
                },
                "c": {"ports": ["127.0.0.1:8080:80"]},
            }
        }
        conflicts = find_conflicts(compose)

        assert conflicts["ports"] == {"8080/tcp": ["a", "b"]}, "a loopback binding is not a clash"
        assert conflicts["hosts"] == {"x.lab": ["a", "b"]}

    def test_no_conflict_on_a_clean_stack(self):
        from labctl.core.compose import find_conflicts

        compose = {"services": {"a": {"ports": ["8080:80"]}, "b": {"ports": ["8081:80"]}}}
        assert not any(find_conflicts(compose).values())

    def test_next_free_port_skips_claimed(self):
        from labctl.core.compose import next_free_port

        assert next_free_port({"8080/tcp", "127.0.0.1:8081/tcp"}, 8080) == 8082

    def test_build_fails_then_fix_reassigns(self, tmp_path, monkeypatch):
        """End to end: build refuses a clashing stack, --fix patches config.yaml."""
        import shutil

        import pytest
        import yaml
        from labctl.cli.commands import build_cmd
        from labctl.core.exceptions import HomeLabError

        shutil.copytree(SERVICES_V2_DIR, tmp_path / "config" / "services-v2")
        config_path = tmp_path / "config" / "config.yaml"
        config_path.write_text(
            yaml.safe_dump(
                {
                    "version": 2,
                    "profile": "prod",
                    "core": {"domain": "lab.test", "email": "a@lab.test", "timezone": "UTC"},
                    "services": {
                        "traefik": {"enabled": True, "dashboard_port": 8080},
                        # Same port and same subdomain as traefik: both kinds of clash at once.
                        "vaultwarden": {"enabled": True, "http_port": 8080, "subdomain": "traefik"},
                    },
                    "env_vars": {},
                }
            )
        )
        monkeypatch.chdir(tmp_path)
        out = str(tmp_path / "compose")

        with pytest.raises(HomeLabError, match="claimed by traefik and vaultwarden"):
            build_cmd.run(config_file=str(config_path), output_dir=out)

        build_cmd.run(config_file=str(config_path), output_dir=out, fix=True)

        patched = yaml.safe_load(config_path.read_text())["services"]["vaultwarden"]
        assert patched["http_port"] != 8080
        assert patched["subdomain"] != "traefik"
        compose = yaml.safe_load((tmp_path / "compose" / "docker-compose.yml").read_text())
        assert not any(find_conflicts(compose).values())
