"""
Tests for service schema linter (Phase 1).
"""

from labctl.core.services.schema import (
    ComposeSection,
    FieldSchema,
    FieldType,
    Maturity,
    ServiceSchema,
    validate_service_schema,
)


def _make_sample_schema(fields, compose_kwargs, service_id="test_svc"):
    default_fields = [
        FieldSchema(
            key="enabled",
            label="Enable",
            type=FieldType.BOOLEAN,
            description="Enable service",
            default=True,
            required=True,
        )
    ] + fields

    compose = ComposeSection(
        image=compose_kwargs.get("image", "alpine:latest"),
        container_name=compose_kwargs.get("container_name", service_id),
        restart=compose_kwargs.get("restart", "unless-stopped"),
        ports=compose_kwargs.get("ports"),
        volumes=compose_kwargs.get("volumes"),
        networks=compose_kwargs.get("networks", ["traefik"]),
        environment=compose_kwargs.get("environment"),
        labels=compose_kwargs.get("labels"),
        command=compose_kwargs.get("command"),
        depends_on=compose_kwargs.get("depends_on"),
        additional_services=compose_kwargs.get("additional_services"),
    )

    return ServiceSchema(
        id=service_id,
        name="Test Service",
        category="Testing",
        description="A test service",
        maturity=Maturity.STABLE,
        dependencies=[],
        fields=default_fields,
        compose=compose,
    )


class TestSchemaLinter:
    def test_valid_schema_passes_lint(self):
        """A schema where all fields are wired passes validation."""
        schema = _make_sample_schema(
            fields=[
                FieldSchema(
                    key="http_port",
                    label="HTTP Port",
                    type=FieldType.INTEGER,
                    description="Internal port",
                    default=8080,
                )
            ],
            compose_kwargs={
                "ports": ["${http_port}:80"],
                "labels": ["traefik.enable=true"],
            },
        )
        errors = validate_service_schema(schema)
        assert errors == [], f"Expected 0 errors, got: {errors}"

    def test_dead_field_fails_lint(self):
        """A field declared but never referenced in compose must fail."""
        schema = _make_sample_schema(
            fields=[
                FieldSchema(
                    key="unused_secret",
                    label="Unused Secret",
                    type=FieldType.PASSWORD,
                    description="Never wired",
                    default="secret",
                )
            ],
            compose_kwargs={
                "ports": ["8080:80"],
            },
        )
        errors = validate_service_schema(schema)
        assert any("unused_secret" in err for err in errors), errors
        assert any("dead field" in err.lower() for err in errors), errors

    def test_invalid_depends_on_target_fails_lint(self):
        """A depends_on key naming an unknown service fails."""
        schema = _make_sample_schema(
            fields=[],
            compose_kwargs={
                "depends_on": {"non_existent_db": {"condition": "service_healthy"}},
            },
        )
        errors = validate_service_schema(schema, all_service_ids={"test_svc", "postgresql"})
        assert any("non_existent_db" in err for err in errors), errors

    def test_invalid_port_format_fails_lint(self):
        """A port spec with invalid characters fails."""
        schema = _make_sample_schema(
            fields=[],
            compose_kwargs={
                "ports": ["invalid port format!!!"],
            },
        )
        errors = validate_service_schema(schema)
        assert any("port" in err.lower() for err in errors), errors

    def test_indirect_references_are_not_dead(self):
        """Fields used inside Jinja subscripts, <% %> blocks, or ${generate:...} are live.

        These three forms were each reported as dead fields (redis, vaultwarden,
        traefik respectively) because only the first token of a template was read.
        """
        fields = [
            FieldSchema(
                key=key,
                label=key,
                type=FieldType.STRING,
                description=key,
                default="x",
            )
            for key in ("save_freq", "enable_2fa", "dash_user", "dash_pass")
        ]
        schema = _make_sample_schema(
            fields=fields,
            compose_kwargs={
                "command": '<< {"a": "1"}[save_freq] >>',
                "environment": [
                    {
                        "key": "DISABLE_2FA",
                        "template": "<% if enable_2fa %>false<% else %>true<% endif %>",
                    }
                ],
                "labels": [
                    "traefik.http.middlewares.a.basicauth.users="
                    "${generate:htpasswd:dash_user:dash_pass}"
                ],
            },
        )
        errors = validate_service_schema(schema)
        assert errors == [], f"Expected 0 errors, got: {errors}"
