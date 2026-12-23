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
- A tailnet-only service gets no Caddy route, because every home Caddy site is reachable through the VPS.
  It publishes a port listed in `homelab_tailnet_only_ports` in the `homelab-infra` inventory, which closes it to everything but the tailnet, so that rule has to be live before the stack deploys.
  Containers on the same host are refused on that port too: they join a shared external network with the service and call it by container name and container port.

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
Pushing to `main` triggers the Komodo sync, then deploys every stack whose Compose file or `config_files` changed, whatever its `auto_update` value.
`auto_update = true` additionally lets the nightly update redeploy a stack when its image tag was pushed again without a commit here.
The login, edge and alerting stacks (Pocket ID, TinyAuth, the Caddy edges, CrowdSec, ntfy, Uptime Kuma) keep it off, so they change only through a merge.
Don't `docker compose up` manually on target hosts.

- Every stack must set a unique `env_file_path` relative to its `run_directory`.
- If a Compose service uses `env_file`, reference `${KOMODO_ENV_FILE:-.env}` and set `KOMODO_ENV_FILE` to the same path inside that stack's `environment` block.
- `extra_args = ["--wait", "--wait-timeout 180"]` fails a deploy whose services do not all become healthy, or running where they have no health check; the stacks in `undo-stacks.toml` use it.
  After a failure the new container stays in place, Komodo keeps the last successful deploy on record, and the next push to `main` retries.

### Undoing a failed Renovate patch

`undo-stacks.toml` lists the stacks whose failed Renovate patch update is undone automatically: a script in `homelab-infra` (`docs/renovate-undo.md`) merges a pull request that restores the previous version and runs a full deploy.
Only low-risk stacks without a database server belong there, and Renovate may only ever automerge images of stacks on that list.
Their patch updates merge without review once they are seven days old and every check is green; turn that off in `renovate.json` while the undo script is not running.
The validator requires `--wait`, one Compose file and a health check for each of them.

### Config file changes redeploy the stack

Mark every `config_files` entry that the service reads only at start with `requires = "Redeploy"`.
On a push, the `Deploy if changed` procedure runs the resource sync and then `DeployStackIfChanged`, which sees the changed file and runs `docker compose up -d --force-recreate`.
The forced recreate is what loads the new file, because Compose does not see bind-mounted content as a change.

Do not use `requires = "Restart"`.
When the same push also changes the Compose file, Komodo takes the full deploy path and skips the restart, so a container that the edit leaves unchanged keeps running its old configuration.

Mount the config *directory* rather than an individual file.
A `git pull` replaces files instead of editing them, so a single-file bind mount keeps resolving to the old, now-unlinked inode until the container is recreated.
Do not add a more-specific single-file mount in an instance override, because Compose keeps it alongside the base directory mount.
Where the service expects files beside ones it owns, mount a subdirectory, as CrowdSec's `parsers/s02-enrich/homelab` does next to the hub's symlinks.

`scripts/validate_stacks.py` rejects a single-file bind of a repository file and any `Restart` config file.

### Stacks that build their image

Komodo never rebuilds a Compose `build:` image by itself: `compose up` reuses the existing image, and `DeployStackIfChanged` only compares the compose and config files, so a Dockerfile change or a version held in a Komodo variable never reached the Caddy edges, which ran a stale build for months.
A stack with a `build:` service therefore sets `run_build = true`, which builds before the running container is touched, and lists its Dockerfile in `config_files` with `requires = "Redeploy"`, so a change to it triggers a full deploy with a forced recreate.
Pin every build input in the Dockerfile itself, such as the Caddy version as an `ARG` default, never in a Komodo variable, since a variable change triggers no deploy.
The validator enforces both settings for any stack whose Compose files contain `build:`.
Docker hosts without buildx build with the legacy builder, so keep Dockerfiles free of BuildKit-only syntax.
To apply a config change by hand, run the `komodo-app-stacks` sync first, then Deploy the stack with a forced recreate.
