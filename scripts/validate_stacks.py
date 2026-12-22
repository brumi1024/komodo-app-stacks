#!/usr/bin/env python3
"""Validate Komodo stack metadata and Docker Compose inputs."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TAILSCALE_IP = re.compile(r"\b100\.(?:\d{1,3}\.){2}\d{1,3}\b")
ALLOWED_TAILSCALE_CIDR = "100.64.0.0/10"
DOCKER_SOCKET_BIND = "/var/run/docker.sock:/var/run/docker.sock"
DOCKER_SOCKET_PROXY = ROOT / "services/proxy/docker-compose.yaml"
VOLUMES_KEY = re.compile(r"^(\s*)volumes:\s*$")
LIST_ITEM = re.compile(r"^(\s*)-\s+(.*)$")
INTERPOLATION = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)([^}]*)\}")
BUILD_KEY = re.compile(r"^\s+build:", re.MULTILINE)
IMAGE_KEY = re.compile(r"^    image:", re.MULTILINE)
HEALTHCHECK_KEY = re.compile(r"^    healthcheck:", re.MULTILINE)


def resolve_path(path: str, run_directory: Path) -> Path:
    root_path = ROOT / path
    if root_path.exists():
        return root_path
    return run_directory / path


def environment_values(environment: str) -> dict[str, str]:
    return {
        key.strip(): value.strip()
        for key, _, value in (
            line.partition("=")
            for line in environment.splitlines()
            if "=" in line and not line.lstrip().startswith("#")
        )
    }


def volume_entries(text: str) -> list[str]:
    """Yield the short-syntax volume strings a Compose file declares."""
    entries: list[str] = []
    volumes_indent: int | None = None

    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue

        if match := VOLUMES_KEY.match(line):
            volumes_indent = len(match.group(1))
            continue

        if volumes_indent is None:
            continue

        item = LIST_ITEM.match(line)
        if item and len(item.group(1)) > volumes_indent:
            entry = item.group(2).split(" #", 1)[0].strip()
            entries.append(entry.strip("\"'"))
            continue

        if len(line) - len(line.lstrip()) <= volumes_indent:
            volumes_indent = None

    return entries


def validate_volumes(compose_file: Path, declared: set[str]) -> list[str]:
    """Reject interpolation that short-syntax volume parsing cannot survive.

    Compose splits a short-syntax volume on ":" before it interpolates, so a
    `${VAR:-default}` contributes phantom segments. Depending on the Compose
    version that either fails outright or silently mis-parses into
    source:target:mode, so the variable has to be declared instead.
    """
    errors: list[str] = []

    for entry in volume_entries(compose_file.read_text()):
        for name, modifier in INTERPOLATION.findall(entry):
            if ":" in modifier:
                errors.append(
                    f"{compose_file.relative_to(ROOT)}: volume {entry} uses a "
                    f"${{{name}{modifier}}} default; declare {name} in the "
                    "stack environment instead"
                )
            elif name not in declared:
                errors.append(
                    f"{compose_file.relative_to(ROOT)}: volume {entry} reads "
                    f"undeclared {name}"
                )

    return errors


def validate_config_mounts(
    compose_file: Path, run_directory: Path, environment: dict[str, str]
) -> list[str]:
    """Reject bind mounts of a single repository file.

    A `git pull` replaces a file rather than editing it, so a single-file bind
    keeps the old inode and no restart picks up the change. Mount the
    containing directory instead.
    """
    errors: list[str] = []

    for entry in volume_entries(compose_file.read_text()):
        source = entry.split(":", 1)[0]
        if not source.startswith("./"):
            continue
        resolved = INTERPOLATION.sub(
            lambda match: environment.get(match.group(1), match.group(0)), source
        )
        if "${" in resolved or "[[" in resolved:
            continue
        if (run_directory / resolved).is_file():
            errors.append(
                f"{compose_file.relative_to(ROOT)}: volume {entry} binds a single "
                "file, which keeps its old inode after a git pull; mount its "
                "directory instead"
            )

    return errors


def validate_stack_file(stack_file: Path) -> list[str]:
    errors: list[str] = []
    try:
        document = tomllib.loads(stack_file.read_text())
    except (OSError, tomllib.TOMLDecodeError) as error:
        return [f"{stack_file.relative_to(ROOT)}: {error}"]

    stacks = document.get("stack", [])
    if not stacks:
        return [f"{stack_file.relative_to(ROOT)}: no [[stack]] entry"]

    for stack in stacks:
        config = stack.get("config", {})
        run_directory = ROOT / config.get("run_directory", ".")
        compose_files = [
            resolve_path(path, run_directory)
            for path in config.get("file_paths", [])
        ]

        if not compose_files:
            errors.append(f"{stack_file.relative_to(ROOT)}: no Compose file_paths")
            continue

        missing = [path for path in compose_files if not path.is_file()]
        for path in missing:
            errors.append(
                f"{stack_file.relative_to(ROOT)}: missing {path.relative_to(ROOT)}"
            )

        for config_file in config.get("config_files", []):
            path = resolve_path(config_file["path"], run_directory)
            if not path.is_file():
                errors.append(
                    f"{stack_file.relative_to(ROOT)}: missing {path.relative_to(ROOT)}"
                )
            if config_file.get("requires", "None").lower() == "restart":
                errors.append(
                    f"{stack_file.relative_to(ROOT)}: config file "
                    f"{config_file['path']} requires Restart, which Komodo "
                    "skips when the same push changes a Compose file; use "
                    'requires = "Redeploy"'
                )

        if any(
            BUILD_KEY.search(path.read_text()) for path in compose_files if path.is_file()
        ):
            dockerfile_redeploys = [
                config_file
                for config_file in config.get("config_files", [])
                if Path(config_file["path"]).name == "Dockerfile"
                and config_file.get("requires", "None").lower() == "redeploy"
            ]
            if not config.get("run_build") or not dockerfile_redeploys:
                errors.append(
                    f"{stack_file.relative_to(ROOT)}: a stack that builds its "
                    "image needs run_build = true and its Dockerfile as a "
                    'config file with requires = "Redeploy", or Komodo never '
                    "rebuilds it"
                )

        env_file_path = config.get("env_file_path")
        if env_file_path and any(
            "KOMODO_ENV_FILE" in path.read_text()
            for path in compose_files
            if path.is_file()
        ):
            expected_assignment = f"KOMODO_ENV_FILE={env_file_path}"
            environment = config.get("environment", "").splitlines()
            if expected_assignment not in environment:
                errors.append(
                    f"{stack_file.relative_to(ROOT)}: Compose expects "
                    f"{expected_assignment}"
                )

        environment = environment_values(config.get("environment", ""))
        for compose_file in compose_files:
            if compose_file.is_file():
                errors.extend(validate_volumes(compose_file, set(environment)))
                errors.extend(
                    validate_config_mounts(compose_file, run_directory, environment)
                )

        if missing or shutil.which("docker") is None:
            continue

        command = ["docker", "compose"]
        for compose_file in compose_files:
            command.extend(["-f", str(compose_file)])
        command.extend(["config", "--no-interpolate", "--format", "json"])
        result = subprocess.run(
            command,
            cwd=run_directory,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()
            errors.append(
                f"{stack_file.relative_to(ROOT)}: Compose validation failed: {detail}"
            )
            continue

        try:
            rendered = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            errors.append(
                f"{stack_file.relative_to(ROOT)}: invalid Compose JSON: {error}"
            )
            continue

        for service_name, service in rendered.get("services", {}).items():
            if service.get("restart") not in {"always", "unless-stopped"}:
                errors.append(
                    f"{stack_file.relative_to(ROOT)}: {service_name} has no restart policy"
                )

    return errors


def validate_repository_policy() -> list[str]:
    errors: list[str] = []
    env_file_owners: dict[Path, Path] = {}

    for stack_file in sorted((ROOT / "services").rglob("stack.toml")):
        document = tomllib.loads(stack_file.read_text())
        for stack in document.get("stack", []):
            config = stack.get("config", {})
            env_file_path = config.get("env_file_path")
            if not env_file_path:
                errors.append(
                    f"{stack_file.relative_to(ROOT)}: explicit env_file_path required"
                )
                continue

            relative_env_path = Path(env_file_path)
            if relative_env_path.is_absolute() or ".." in relative_env_path.parts:
                errors.append(
                    f"{stack_file.relative_to(ROOT)}: env_file_path must stay "
                    "inside run_directory"
                )
                continue

            run_directory = ROOT / config.get("run_directory", ".")
            rendered_env_path = (run_directory / relative_env_path).resolve()
            if owner := env_file_owners.get(rendered_env_path):
                errors.append(
                    f"{stack_file.relative_to(ROOT)}: env_file_path is shared with "
                    f"{owner.relative_to(ROOT)}"
                )
            else:
                env_file_owners[rendered_env_path] = stack_file

    for path in sorted((ROOT / "services").rglob("*")):
        if not path.is_file() or path.suffix not in {".yaml", ".yml", ".toml"}:
            continue
        text = path.read_text()
        if DOCKER_SOCKET_BIND in text and path != DOCKER_SOCKET_PROXY:
            errors.append(
                f"{path.relative_to(ROOT)}: direct Docker socket mounts are "
                "reserved for the constrained socket proxy"
            )
        if "SOCKY_PROXY_BIND_IP" in text:
            errors.append(f"{path.relative_to(ROOT)}: obsolete Tailnet bind variable")
        scrubbed = text.replace(ALLOWED_TAILSCALE_CIDR, "")
        if TAILSCALE_IP.search(scrubbed):
            errors.append(f"{path.relative_to(ROOT)}: hard-coded Tailscale host IP")

    for caddyfile in sorted((ROOT / "services").rglob("Caddyfile")):
        dynamic_dns_apps = re.findall(
            r"(?m)^\s*dynamic_dns\s*\{",
            caddyfile.read_text(),
        )
        if len(dynamic_dns_apps) > 1:
            errors.append(
                f"{caddyfile.relative_to(ROOT)}: multiple dynamic_dns options "
                "adapt to one Caddy app; combine them into one effective policy"
            )

    return errors


def validate_undo_stacks() -> list[str]:
    """An undo starts from a failed deploy, so an unhealthy container has to fail it."""
    errors: list[str] = []
    for name in tomllib.loads((ROOT / "undo-stacks.toml").read_text())["stacks"]:
        stack_file = ROOT / "services" / name / "stack.toml"
        entries = tomllib.loads(stack_file.read_text())["stack"] if stack_file.is_file() else []
        config = next((entry["config"] for entry in entries if entry["name"] == name), None)
        if config is None:
            errors.append(f"undo-stacks.toml: services/{name}/stack.toml defines no stack {name}")
            continue

        files = config.get("file_paths", [])
        if "--wait" not in " ".join(config.get("extra_args", [])).split() or len(files) != 1:
            errors.append(f"undo-stacks.toml: {name} needs --wait in extra_args and exactly one Compose file")
            continue

        compose_file = resolve_path(files[0], ROOT / config.get("run_directory", "."))
        text = compose_file.read_text()
        if len(IMAGE_KEY.findall(text)) != len(HEALTHCHECK_KEY.findall(text)):
            errors.append(f"undo-stacks.toml: every service of {name} needs an image and a health check")

    return errors


def main() -> int:
    errors: list[str] = []
    stack_files = sorted((ROOT / "services").rglob("stack.toml"))
    for stack_file in stack_files:
        errors.extend(validate_stack_file(stack_file))
    errors.extend(validate_repository_policy())
    errors.extend(validate_undo_stacks())

    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1

    compose_note = "with Compose rendering" if shutil.which("docker") else "without Docker"
    print(f"Validated {len(stack_files)} stack definitions {compose_note}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
