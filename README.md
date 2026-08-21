# 🏠 Enterprise Home Lab CLI

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-required-blue.svg)](https://docs.docker.com/get-docker/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A comprehensive, enterprise-grade home lab infrastructure management system with **interactive service selection**, automated Docker Compose generation, and full lifecycle management.

## 🚀 Quick Start

```bash
git clone https://github.com/patel5d2/enterprise-homelab-boilerplate
cd enterprise-homelab-boilerplate
./bootstrap.sh
```

That's it. Bootstrap handles everything: prerequisites, Python venv, package install, `.env` generation, and a final health check. See the [Starter Guide](StarterGuide.md) for a step-by-step walkthrough with expected output.

## 🏗️ Architecture

```mermaid
graph TB
    User[👤 User] --> CLI[🎮 labctl CLI]
    CLI --> Init[labctl init\nSetup Wizard]
    CLI --> Build[labctl build\nCompose Generator]
    CLI --> Deploy[labctl deploy\nLifecycle Mgmt]
    CLI --> Doctor[labctl doctor\nHealth Checks]

    Init --> ConfigYAML[📄 config/config.yaml\nnon-secrets]
    Init --> DotEnv[🔐 .env\nsecrets]

    Build --> Schemas[config/services-v2/*.yaml\n17 service schemas]
    Build --> Compose[🐳 Docker Compose files]

    subgraph "Core Infrastructure"
        Traefik[🌐 Traefik + Let's Encrypt]
        PG[(🗄️ PostgreSQL)]
        Redis[(⚡ Redis)]
    end

    subgraph "Optional Services"
        Monitor[📊 Prometheus + Grafana]
        Vault[🔐 Vaultwarden]
        Cloud[☁️ Nextcloud]
        Git[🦊 GitLab CE]
        More[... 11 more]
    end

    Compose --> Traefik
    Compose --> PG
    Compose --> Redis
    Compose --> Monitor
    Compose --> Vault
```

<!-- labctl:services start -->
## 📦 Available Services (17)

| Category | Services |
|---|---|
| **Core Infrastructure** | [MongoDB](docs/services/mongodb.md), [PostgreSQL](docs/services/postgresql.md), [Redis](docs/services/redis.md), [Traefik](docs/services/traefik.md) |
| **Dashboards** | [Glance Dashboard](docs/services/glance.md) |
| **Dev & CI/CD** | [GitLab](docs/services/gitlab.md), [Jenkins](docs/services/jenkins.md), [n8n](docs/services/n8n.md) |
| **Monitoring** | [Grafana](docs/services/grafana.md), [Monitoring Stack](docs/services/monitoring.md), [Prometheus](docs/services/prometheus.md), [Uptime Kuma](docs/services/uptime_kuma.md) |
| **Networking & DNS** | [Nginx Proxy Manager](docs/services/nginx_proxy_manager.md), [Pi-hole](docs/services/pihole.md) |
| **Security & Secrets** | [Vaultwarden](docs/services/vaultwarden.md) |
| **Storage & Collaboration** | [BookStack](docs/services/bookstack.md), [Nextcloud](docs/services/nextcloud.md) |
<!-- labctl:services end -->

## 🎮 CLI Reference

```
labctl init                    — Interactive service setup wizard
labctl init -p minimal         — Enable a preset stack (minimal, monitoring, collab, dev)
labctl init -s postgresql      — Reconfigure one service only
labctl add --from-compose URL  — Import a new service from an upstream compose file
labctl doctor                  — Post-install health check
labctl build                   — Generate Docker Compose files (--fix resolves port/host clashes)
labctl deploy                  — Start services and wait until healthy
labctl status                  — Show running services
labctl validate                — Validate config.yaml
labctl lint-schemas            — Check service schemas for dead fields and bad dependencies
labctl docs                    — Regenerate docs/services/ from the schemas
labctl logs                    — Tail service logs
labctl stop                    — Stop all services
```

## 🎁 Preset Stacks

Skip the wizard — one command gives a working stack:

```bash
labctl init --preset minimal && labctl build && labctl deploy
```

| Preset | Services |
|---|---|
| `minimal` | Traefik + Uptime Kuma — the smallest useful lab |
| `monitoring` | Traefik, Prometheus, Grafana, Uptime Kuma |
| `collab` | Traefik, Nextcloud, Vaultwarden, BookStack |
| `dev` | Traefik, PostgreSQL, Redis, monitoring (staging certs) |

Drop a `config/presets/<name>.yaml` (`{profile, services: [ids], overrides: {}}`) to add
your own, or to override a built-in of the same name.

## 📚 Documentation

- **[Starter Guide](StarterGuide.md)** — Fresh machine walkthrough with expected output
- **[Architecture](docs/architecture.md)** — How the modules fit together
- **[Customizing](docs/customizing.md)** — Adding services, overriding defaults
- **[Service Docs](docs/services/)** — Per-service configuration reference

## 🌍 DNS with Terraform (optional)

`labctl build` also writes `terraform/dns.tf.json` — one Cloudflare `A` record per
hostname Traefik actually routes, read straight out of the generated compose file.
DNS therefore cannot drift from your router rules: enable a service, rebuild, apply.

```bash
export TF_VAR_cloudflare_api_token=...   # Zone:DNS:Edit
export TF_VAR_cloudflare_zone_id=...
export TF_VAR_homelab_ip=203.0.113.10
make tf-plan     # preview
make tf-apply    # publish
```

`dns.tf.json` is generated, never edited, and gitignored. Skip this section
entirely if you manage DNS by hand.

## 🔒 Security Notes

- Secrets are generated automatically and stored only in `.env` (never in `config.yaml`)
- `.env` is in `.gitignore` — never commit it
- Traefik uses Let's Encrypt automatically via Cloudflare DNS challenge
- All service passwords are cryptographically random (≥24 chars)

## 🤝 Contributing

1. Fork → branch → PR
2. `make lint` and `make test` must pass (`make hooks` runs lint on every commit)
3. New services: add a schema to `config/services-v2/` following [SCHEMA.md](config/services-v2/SCHEMA.md)
