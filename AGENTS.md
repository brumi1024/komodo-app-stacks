# AGENTS.md

Start with `README.md` for the high-level picture.
This file captures the non-obvious rules that aren't spelled out there.

## Related repositories

- `brumi1024/homelab-infra`: Ansible bootstrap of the hosts, Komodo Core and Periphery.
  Host and inventory questions go there; live estate state lives in the private `agentic-notes` checkout on operator machines.
- `brumi1024/komodo-resource-syncs`: the sync that pulls this repo into Komodo.
  Add or rename a sync there, not here.
- `brumi1024/deploy-komodo-op`: the komodo-op stack that turns 1Password items into the `[[OP__KOMODO__*]]` variables used here.

## Reusable procedures

- Use `$komodo-stack-lifecycle` for adding, removing, or auditing a stack across the four Komodo repositories.
- Use `$renovate-pr-triage` for read-only risk classification of Renovate pull requests before merge.

## Secrets

- All secret values come from 1Password via `komodo-op`.
  Reference them as `[[OP__KOMODO__<STACK>__<NAME>]]` inside the `environment` block of `stack.toml`.
- **Never** commit a secret value, even temporarily.
  If a secret isn't in 1Password yet, tell the user - don't invent a placeholder.
- Non-secret shared vars use short names: `[[TZ]]`, `[[CONFIG_DIR]]`, `[[DOMAIN]]`, etc.

## Ports

- Host port mappings are centralised in `common-vars.toml` as `PORT_*` variables.
  Add a new entry there before using it in a compose file; don't hardcode host ports.
- Check for collisions before picking a default (e.g. grep `common-vars.toml`).

## Adding a new stack

1. Create `services/<name>/docker-compose.yaml` and `services/<name>/stack.toml`.
2. Use the `paperless` or `tautulli` stack as a template.
3. Every service block should set `container_name` and `restart`.
   Container logging policy is configured once on each Docker daemon rather than repeated in stack files.
4. Persistent data goes under `${CONFIG_DIR}/<stack>/...`.
   Datasets bind-mounted from the home Docker host's ZFS pool live under `${BLACKBOX_DIR}/<dataset>` (see `immich`, `paperless`, `servarr`).
5. User-facing services get `homepage.*` labels; internal-only sidecars do not.

## Multi-instance stacks

Services with multiple deployments (AutoKuma, Caddy, Nebula Sync, proxy, and Zigbee2MQTT) follow the base + override pattern:

- `services/<name>/docker-compose.yaml` - shared base
- `services/<name>/<instance>/docker-compose.yaml` - instance override when one is needed
- `services/<name>/<instance>/stack.toml` - Komodo resource referencing the base and override in `file_paths` order

## Deployment

This repo is GitOps.
Pushing to `main` triggers Komodo sync and auto-deploys stacks with `auto_update = true`.
Don't `docker compose up` manually on target hosts.

- Every stack must set a unique `env_file_path` relative to its `run_directory`.
- If a Compose service uses `env_file`, reference `${KOMODO_ENV_FILE:-.env}` and set `KOMODO_ENV_FILE` to the same path inside that stack's `environment` block.

### Deploys that wait for the health check

`extra_args = ["--wait", "--wait-timeout 180"]` makes a deploy succeed only once every service with a health check is healthy.
A container that turns unhealthy, exits or misses the timeout fails the deploy, Komodo keeps the stack's last successful deploy on record, and the next push to `main` retries it.
The new container stays in place after a failure; nothing rolls back by itself.
Only `tautulli` uses this.

### Config-file-only changes restart the stack

Komodo's Deploy runs `docker compose up -d`, which does nothing when the Compose file itself is unchanged.
Up to Komodo 2.3, a `config_files` entry marked `requires = "Redeploy"` therefore left the old process running with its old configuration, while Komodo recorded the stack as deployed at the new commit; 2.4 force-recreates the container instead, but a full deploy is still more than a config change needs.

Mark every `config_files` entry that the service reads only at start with `requires = "Restart"`.
On a push, the `Deploy if changed` procedure runs the resource sync and then `DeployStackIfChanged`, which sees the changed file, pulls the linked repository on the host, and restarts the stack.
A commit that also changes the Compose file takes the deploy path instead, and Compose recreates the container only if that service's definition changed.

Mount the config *directory* rather than an individual file.
A `git pull` replaces files instead of editing them, so a single-file bind mount keeps resolving to the old, now-unlinked inode and a restart would not pick up the change.
Do not add a more-specific single-file mount in an instance override, because Compose keeps it alongside the base directory mount.
Where the service expects files beside ones it owns, mount a subdirectory, as CrowdSec's `parsers/s02-enrich/homelab` does next to the hub's symlinks.

`scripts/validate_stacks.py` rejects a single-file bind of a repository file, and a `Redeploy` config file other than the Dockerfile of a stack that builds.

### Stacks that build their image

Komodo never rebuilds a Compose `build:` image by itself: `compose up` reuses the existing image, and `DeployStackIfChanged` only compares the compose and config files, so a Dockerfile change or a version held in a Komodo variable never reached the Caddy edges, which ran a stale build for months.
A stack with a `build:` service therefore sets `run_build = true`, which builds before the running container is touched, and lists its Dockerfile in `config_files` with `requires = "Redeploy"`, so a change to it triggers a full deploy with a forced recreate.
Pin every build input in the Dockerfile itself, such as the Caddy version as an `ARG` default, never in a Komodo variable, since a variable change triggers no deploy.
The validator enforces both settings for any stack whose Compose files contain `build:`.
Docker hosts without buildx build with the legacy builder, so keep Dockerfiles free of BuildKit-only syntax.
To apply a config change by hand, run the `komodo-app-stacks` sync first, since neither Deploy nor Restart on its own is guaranteed to pull, then Restart the stack.
