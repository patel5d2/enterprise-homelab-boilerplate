"""
Tests for labctl init command (Phase 2 wizard).
"""

from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent


class TestInitCmd:
    """Unit tests for init_cmd.run()."""

    def test_run_skips_when_config_exists_non_interactive(self, tmp_path):
        """Non-interactive mode skips init when config already exists."""
        from labctl.cli.commands import init_cmd

        config_path = tmp_path / "config" / "config.yaml"
        config_path.parent.mkdir(parents=True)
        config_path.write_text("version: 2\nprofile: prod\nservices: {}\n")

        # Should return without raising
        init_cmd.run(
            config_file=str(config_path),
            non_interactive=True,
        )
        # Config file should remain unchanged
        assert config_path.exists()

    def test_merge_env_file_adds_new_vars(self, tmp_path):
        """_merge_env_file adds new vars without overwriting existing ones."""
        from labctl.cli.commands.init_cmd import _merge_env_file

        env_path = tmp_path / ".env"
        env_path.write_text("EXISTING_VAR=original_value\n")

        _merge_env_file(env_path, {"NEW_VAR": "new_value", "EXISTING_VAR": "should_not_overwrite"})

        content = env_path.read_text()
        assert "EXISTING_VAR=original_value" in content
        assert "NEW_VAR=new_value" in content
        assert "should_not_overwrite" not in content

    def test_merge_env_file_creates_file_if_missing(self, tmp_path):
        """_merge_env_file creates .env from scratch if it doesn't exist."""
        from labctl.cli.commands.init_cmd import _merge_env_file

        env_path = tmp_path / ".env"
        _merge_env_file(env_path, {"POSTGRES_PASSWORD": "secret123"})

        assert env_path.exists()
        assert "POSTGRES_PASSWORD=secret123" in env_path.read_text()

    def test_show_next_steps_does_not_raise(self):
        """_show_next_steps should not raise for any valid config shape."""
        from labctl.cli.commands.init_cmd import _show_next_steps

        config = {
            "version": 2,
            "profile": "prod",
            "core": {"domain": "homelab.local", "email": "admin@example.com"},
            "services": {
                "traefik": {"enabled": True},
                "postgresql": {"enabled": True},
                "redis": {"enabled": False},
            },
        }
        # Should not raise
        _show_next_steps(config)

    def test_create_directories(self, tmp_path):
        """_create_directories creates expected subdirectory structure."""
        from labctl.cli.commands.init_cmd import _create_directories

        _create_directories(tmp_path)

        for d in ["compose", "data", "logs", "backups", "ssl"]:
            assert (tmp_path / d).is_dir(), f"Expected {d} to be created"


class TestWizardOrchestrator:
    """Unit tests for the WizardOrchestrator class."""

    def _get_schemas(self):
        from labctl.core.services.schema import load_service_schemas

        schemas_dir = PROJECT_ROOT / "config" / "services-v2"
        return load_service_schemas(str(schemas_dir))

    def test_orchestrator_loads_schemas(self):
        from labctl.cli.wizard.orchestrator import WizardOrchestrator

        schemas = self._get_schemas()
        orch = WizardOrchestrator(schemas)
        assert len(orch.schemas) >= 16

    def test_non_interactive_wizard_returns_valid_config(self):
        """Non-interactive wizard returns a valid config dict with expected shape."""
        from labctl.cli.wizard.orchestrator import WizardOrchestrator

        schemas = self._get_schemas()
        orch = WizardOrchestrator(schemas)

        existing = {
            "profile": "prod",
            "core": {"domain": "test.local", "email": "test@example.com"},
            "services": {
                "traefik": {"enabled": True},
                "postgresql": {"enabled": True},
            },
        }

        result = orch.run_wizard(
            profile="prod",
            existing_config=existing,
            non_interactive=True,
        )

        assert result["version"] == 2
        assert result["profile"] == "prod"
        assert "core" in result
        assert "services" in result
        assert "traefik" in result["services"]

    def test_non_interactive_generates_secrets(self):
        """Non-interactive mode auto-generates secrets for password fields."""
        from labctl.cli.wizard.orchestrator import WizardOrchestrator

        schemas = self._get_schemas()
        orch = WizardOrchestrator(schemas)

        existing = {
            "profile": "prod",
            "core": {"domain": "test.local", "email": "test@example.com"},
            "services": {"postgresql": {"enabled": True}},
        }

        result = orch.run_wizard(
            profile="prod",
            existing_config=existing,
            non_interactive=True,
        )

        env_vars = result.get("env_vars", {})
        # At least one secret should have been generated
        assert any("PASSWORD" in k or "TOKEN" in k or "SECRET" in k for k in env_vars)

    def test_env_var_name_helper(self):
        from labctl.cli.wizard.orchestrator import _env_var_name

        assert _env_var_name("postgresql", "superuser_password") == "POSTGRESQL_SUPERUSER_PASSWORD"
        assert _env_var_name("redis", "password") == "REDIS_PASSWORD"

    def test_is_secret_field(self):
        from labctl.cli.wizard.orchestrator import _is_secret_field

        assert _is_secret_field("admin_password") is True
        assert _is_secret_field("cloudflare_api_token") is True
        assert _is_secret_field("database_port") is False
        assert _is_secret_field("retention_days") is False


class TestPresets:
    """Preset stacks — `labctl init --preset <name>` (Phase 4)."""

    def _project(self, tmp_path):
        """A scratch project root with the real schemas, so presets resolve for real."""
        import shutil

        shutil.copytree(
            PROJECT_ROOT / "config" / "services-v2", tmp_path / "config" / "services-v2"
        )
        return tmp_path / "config" / "config.yaml"

    def test_every_shipped_preset_resolves(self):
        """A preset naming a service that does not exist would ship a broken stack."""
        from labctl.core.presets import BUILTIN_PRESETS, load_preset, preset_seed
        from labctl.core.services import DependencyGraph
        from labctl.core.services.schema import load_service_schemas

        schemas = load_service_schemas(str(PROJECT_ROOT / "config" / "services-v2"))

        for name in BUILTIN_PRESETS:
            seed = preset_seed(load_preset(name, presets_dir=tmp_missing()), schemas)
            resolved = DependencyGraph(schemas).resolve_dependencies(list(seed))
            assert set(seed) <= set(resolved), f"preset {name} lost services in resolution"

    def test_unknown_preset_lists_the_known_ones(self):
        import pytest
        from labctl.core.exceptions import HomeLabError
        from labctl.core.presets import load_preset

        with pytest.raises(HomeLabError, match="minimal"):
            load_preset("nope", presets_dir=tmp_missing())

    def test_user_file_overrides_builtin(self, tmp_path):
        import yaml
        from labctl.core.presets import load_preset

        (tmp_path / "minimal.yaml").write_text(
            yaml.safe_dump({"profile": "dev", "services": ["redis"]})
        )
        stack = load_preset("minimal", presets_dir=tmp_path)
        assert stack["services"] == ["redis"]
        assert stack["profile"] == "dev"

    def test_init_preset_builds_exactly_that_stack(self, tmp_path):
        """End to end: preset → config.yaml → compose with the resolved services."""
        import yaml
        from labctl.cli.commands import init_cmd
        from labctl.core.compose import ComposeGenerator
        from labctl.core.presets import load_preset
        from labctl.core.services.schema import load_service_schemas

        config_path = self._project(tmp_path)
        init_cmd.run(config_file=str(config_path), non_interactive=True, preset="minimal")

        config = yaml.safe_load(config_path.read_text())
        enabled = {s for s, c in config["services"].items() if c.get("enabled")}
        assert enabled == set(load_preset("minimal", presets_dir=tmp_path)["services"])

        schemas = load_service_schemas(str(tmp_path / "config" / "services-v2"), reload=True)
        config.setdefault("env_vars", {})
        compose = ComposeGenerator(config, schemas=schemas).generate_compose()
        assert enabled <= set(compose["services"])

    def test_preset_overrides_reach_the_config(self, tmp_path):
        """An override in the preset must survive the non-interactive wizard."""
        import yaml
        from labctl.cli.commands import init_cmd

        config_path = self._project(tmp_path)
        presets_dir = tmp_path / "config" / "presets"
        presets_dir.mkdir(parents=True)
        (presets_dir / "tiny.yaml").write_text(
            yaml.safe_dump(
                {
                    "profile": "prod",
                    "services": ["uptime_kuma"],
                    "overrides": {"uptime_kuma": {"subdomain": "watch"}},
                }
            )
        )

        init_cmd.run(config_file=str(config_path), non_interactive=True, preset="tiny")

        config = yaml.safe_load(config_path.read_text())
        assert config["services"]["uptime_kuma"]["subdomain"] == "watch"

    def test_preset_switches_off_services_outside_it(self, tmp_path):
        import yaml
        from labctl.cli.commands import init_cmd

        config_path = self._project(tmp_path)
        config_path.write_text(
            yaml.safe_dump(
                {
                    "version": 2,
                    "profile": "prod",
                    "core": {"domain": "test.local", "email": "a@b.test"},
                    "services": {"gitlab": {"enabled": True}},
                }
            )
        )

        init_cmd.run(config_file=str(config_path), non_interactive=True, preset="minimal")

        config = yaml.safe_load(config_path.read_text())
        assert not config["services"].get("gitlab", {}).get("enabled")
        assert config["services"]["traefik"]["enabled"] is True


def tmp_missing():
    """A presets dir that does not exist — forces the built-in path."""
    return Path("does-not-exist-presets")


class TestDerivedGlobalEnv:
    """Globals the compose file references but no schema field owns."""

    def test_fills_domain_and_timezone_from_core(self):
        from labctl.cli.commands.init_cmd import _derive_global_env

        env: dict = {}
        _derive_global_env({"core": {"domain": "lab.example.com"}, "services": {}}, env)

        assert env["DOMAIN"] == "lab.example.com"
        assert env["TIMEZONE"] == "UTC"
        assert env["TZ"] == "UTC"

    def test_htpasswd_dollars_are_doubled(self, monkeypatch):
        """Compose expands $ inside .env values, truncating a raw bcrypt hash."""
        from labctl.cli.commands import init_cmd

        monkeypatch.setattr(
            init_cmd, "generate_htpasswd_hash", lambda u, p: f"{u}:$2y$10$hash-for-{p}"
        )
        env = {"TRAEFIK_DASHBOARD_PASSWORD": "s3cret"}
        _derive = init_cmd._derive_global_env
        _derive(
            {
                "core": {"domain": "lab.test"},
                "services": {
                    "traefik": {
                        "enabled": True,
                        "dashboard_user": "ops",
                        "dashboard_password": "${TRAEFIK_DASHBOARD_PASSWORD}",
                    }
                },
            },
            env,
        )

        assert env["TRAEFIK_DASHBOARD_USERS"] == "ops:$$2y$$10$$hash-for-s3cret"

    def test_no_dashboard_users_when_traefik_disabled(self):
        from labctl.cli.commands.init_cmd import _derive_global_env

        env = {"TRAEFIK_DASHBOARD_PASSWORD": "s3cret"}
        _derive_global_env(
            {"core": {}, "services": {"traefik": {"enabled": False, "dashboard_user": "ops"}}}, env
        )
        assert "TRAEFIK_DASHBOARD_USERS" not in env
