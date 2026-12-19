"""Deployment settings, in the shape of Frappe's site configuration.

Frappe keeps a bench-wide ``sites/common_site_config.json`` and each site's own
``sites/<site>/site_config.json``; ``frappe.get_site_config`` merges them with
the site overriding the common file, and a few environment variables override
both. BizHub does the same until it moves onto Frappe: the site is the runtime
profile (``BIZHUB_RUNTIME_PROFILE_ID``, else the one installed site), its
values live in
``backend/profiles/<profile>.site_config.json`` (an enterprise's private
layer), shared ones in ``backend/profiles/common_site_config.json``, and
``backend.config.Settings`` reads both under its environment variables. Keys
are ``Settings`` field names.

Where a deployment lives and how it is reached (``deploy_root``,
``frontend_root``, ``live_ssh_host``, public origins) is set only here, never
in code. Stdlib only, so Mac-side scripts without the backend environment and
shell entrypoints (``python3 -m backend.kernel.runtime.site_config get <key>``) read the same
values.

Deployment files (systemd units, tmpfiles, Litestream and nginx templates) name
these values as ``${key}`` and are rendered from the site configuration when
installed (``python3 -m backend.kernel.runtime.site_config render <template>``),
as ``bench setup nginx``/``bench setup systemd`` render Frappe's from its config.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

PROFILE_ENV = "BIZHUB_RUNTIME_PROFILE_ID"
PROFILES_DIR = Path(__file__).resolve().parents[2] / "profiles"
COMMON_SITE_CONFIG = "common_site_config.json"
PLACEHOLDER = re.compile(r"\$\{([a-z][a-z0-9_]*)\}")


def _read(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a JSON object")
    return {key: value for key, value in data.items() if not key.startswith("_")}


def default_site() -> str:
    """The one installed site, as Frappe's ``default_site``/``currentsite.txt``.

    A deployment installs exactly one enterprise's site file (its private
    layer), so a process that names no profile still reads that site. With
    none or several installed there is no default and the profile must be set.
    """

    sites = sorted(PROFILES_DIR.glob("*.site_config.json"))
    return sites[0].name.removesuffix(".site_config.json") if len(sites) == 1 else ""


def get_site_config(profile_id: str | None = None) -> dict[str, Any]:
    """Common values overridden by the site's own (``frappe.get_site_config``)."""

    profile = (profile_id if profile_id is not None else os.environ.get(PROFILE_ENV, "")).strip() or default_site()
    config = _read(PROFILES_DIR / COMMON_SITE_CONFIG)
    if profile:
        config.update(_read(PROFILES_DIR / f"{profile}.site_config.json"))
    return config


def get(key: str, default: Any = "", *, profile_id: str | None = None) -> Any:
    value = get_site_config(profile_id).get(key)
    return default if value in (None, "") else value


def is_production_ledger_site(site: str) -> bool:
    """Treat an unavailable or invalid production site setting as production."""
    try:
        production_site = get("bos_erpnext_site")
    except (OSError, ValueError):
        return True
    if not isinstance(production_site, str) or not production_site.strip():
        return True
    return site.strip() == production_site.strip()


def deploy_path(*parts: str, root: str = "deploy_root") -> Path:
    """A path under the deployment root (``deploy_root``, or ``frontend_root``).

    Outside a deployment the root is unset and the path is relative, the same
    rule ``Settings.deploy_path`` applies to backend code.
    """

    return Path(str(get(root) or "."), *parts)


def live_env_shell_prefix(env_file: str | Path | None = None) -> str:
    """Shell prefix that loads the deployment's runtime environment before a remote command.

    The live services read ``live.env`` through their systemd ``EnvironmentFile``;
    a command a Mac script runs over ssh must load the same file, or it runs
    without the ERPNext connection and other settings the services have. The
    file is sourced, never printed; a missing file stops the command.
    """

    path = str(env_file or deploy_path("live.env"))
    quoted = shlex.quote(path)
    return (
        f"test -f {quoted} || {{ echo {shlex.quote(f'missing live env: {path}')} >&2; exit 2; }}; "
        f"set -a && . {quoted} && set +a"
    )


def render(text: str, *, profile_id: str | None = None) -> str:
    """Fill every ``${key}`` from the site configuration; a missing value fails."""

    config = get_site_config(profile_id)
    missing = sorted({key for key in PLACEHOLDER.findall(text) if config.get(key) in (None, "")})
    if missing:
        raise KeyError(f"site config has no value for {', '.join(missing)}")
    return PLACEHOLDER.sub(lambda match: str(config[match.group(1)]), text)


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "render":
        try:
            sys.stdout.write(render(Path(argv[1]).read_text(encoding="utf-8")))
        except (KeyError, OSError) as exc:
            print(f"cannot render {argv[1]}: {exc}", file=sys.stderr)
            return 1
        return 0
    if len(argv) != 2 or argv[0] != "get":
        print("usage: python3 -m backend.kernel.runtime.site_config get <key> | render <template>", file=sys.stderr)
        return 64
    value = get(argv[1], None)
    if value is None:
        print(f"site config has no {argv[1]} for profile {os.environ.get(PROFILE_ENV, '')!r}", file=sys.stderr)
        return 1
    print(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
