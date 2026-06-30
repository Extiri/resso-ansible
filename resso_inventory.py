#!/usr/bin/env python3
"""
Resso Dynamic Inventory Plugin for Ansible.

Queries the Resso API to produce a dynamic inventory of assets.

Configuration (in order of precedence):
  1. Environment vars: RESSO_HOST, RESSO_PORT, RESSO_TOKEN
  2. YAML file at ~/.resso/inventory.yml or ./resso_inventory.yml

Usage:
  ansible-inventory -i contrib/ansible/resso_inventory.py --list
  ansible-playbook -i contrib/ansible/resso_inventory.py playbook.yml

Filtering:
  The plugin filters assets via dedicated API query parameters.
  By default only assets with template "Server" are included.  Override with:

    RESSO_FILTER_TEMPLATE  – restrict to a specific template (e.g. "Database")
    RESSO_FILTER_NAME      – restrict to assets whose name contains this string
    RESSO_FILTER_TAGS      – comma-separated list; all listed tags must match
    RESSO_FILTER_QUERY     – raw Resso query string (takes precedence over the
                             three filters above; see API docs for syntax)

  To include all assets regardless of template, set RESSO_FILTER_TEMPLATE=""

Groups:
  - all                          : every asset
  - template_<Name>              : assets sharing a template
  - provider_<Provider>          : assets from the same provider
  - tag_<TagName>                : assets with a matching tag value
  - no_template                  : assets without a template
  - no_provider                  : assets without a provider

Host variables (ansible_*):
  - ansible_host, ansible_user, ansible_port
    populated from the first connection-typed field value ("user@host:port")
  - ansible_ssh_private_key_file
    NOT auto-populated (Resso does not store keys)

Meta variables (resso_*):
  - resso_id            : UUID
  - resso_template      : template name (or null)
  - resso_provider      : provider slug (or null)
  - resso_created_at    : ISO‑8601 timestamp
  - resso_is_external   : created via API?
  - resso_tags          : list of all tag values across tag‑type fields

Custom fields are exposed as top‑level host variables using the field name
as the key.  Field names are lowercased and spaces become underscores.

When multiple assets share the same name a numeric suffix is appended to
the Ansible host name.

Cache:
  Results can be cached to ~/.cache/resso/inventory.json with TTL controlled
  by the RESSO_CACHE_TTL environment variable (seconds, default 300).
  Set RESSO_CACHE_TTL=0 to disable caching.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


def _load_config() -> dict:
    """Merge env vars and optional YAML config (only if PyYAML is available)."""
    config: dict = {
        "host": _env("RESSO_HOST", "localhost"),
        "port": int(_env("RESSO_PORT", "544")),
        "token": _env("RESSO_TOKEN", ""),
        "cache_ttl": int(_env("RESSO_CACHE_TTL", "300")),
        "cache_dir": _env("RESSO_CACHE_DIR", str(Path.home() / ".cache" / "resso")),
        "verify_ssl": True,
        "filter_name": _env("RESSO_FILTER_NAME", ""),
        "filter_tags": _env("RESSO_FILTER_TAGS", ""),
        "filter_template": _env("RESSO_FILTER_TEMPLATE", ""),
        "filter_query": _env("RESSO_FILTER_QUERY", ""),
    }

    candidates = [
        Path.cwd() / "resso_inventory.yml",
        Path.cwd() / "resso_inventory.yaml",
        Path.home() / ".resso" / "inventory.yml",
        Path.home() / ".resso" / "inventory.yaml",
    ]

    try:
        import yaml
    except ImportError:
        yaml = None  # type: ignore[assignment]

    for path in candidates:
        if path.exists():
            if yaml is None:
                print(
                    f"warning: config file {path} found but PyYAML is not installed; "
                    "skipping file-based configuration",
                    file=sys.stderr,
                )
                continue
            with open(path) as fh:
                overrides = yaml.safe_load(fh) or {}
            for k in (
                "host", "port", "token", "cache_ttl", "cache_dir", "verify_ssl",
                "filter_name", "filter_tags", "filter_template", "filter_query",
            ):
                if k in overrides:
                    config[k] = overrides[k]
            config["cache_ttl"] = int(config["cache_ttl"])
            break

    return config


def _build_assets_url(config: dict) -> str:
    """Build the ``/assets`` request path with query parameters.

    Uses the dedicated ``template``, ``name`` and ``tags`` parameters
    introduced in the Resso API.  Falls back to the ``query`` language
    only when ``RESSO_FILTER_QUERY`` is explicitly set.

    Defaults to ``template=Server`` when no filter is specified.
    """
    explicit_query = config["filter_query"].strip()
    if explicit_query:
        encoded = urllib.parse.quote(explicit_query, safe="")
        return f"/assets?query={encoded}"

    params: list[tuple[str, str]] = []

    tpl = config["filter_template"].strip()
    if tpl:
        params.append(("template", tpl))
    elif not config["filter_name"] and not config["filter_tags"]:
        params.append(("template", "Server"))

    name = config["filter_name"].strip()
    if name:
        params.append(("name", name))

    tags_raw = config["filter_tags"].strip()
    if tags_raw:
        clean = ",".join(t.strip() for t in tags_raw.split(",") if t.strip())
        if clean:
            params.append(("tags", clean))

    if not params:
        return "/assets"

    qs = "&".join(f"{k}={urllib.parse.quote(v, safe='')}" for k, v in params)
    return f"/assets?{qs}"


def _api_get(config: dict, path: str) -> list | dict:
    """Make a GET request to the Resso API and return the parsed JSON."""
    url = f"http://{config['host']}:{config['port']}{path}"
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {config['token']}")
    req.add_header("Accept", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        print(
            f"error: Resso API returned {exc.code} for GET {path}: {detail}",
            file=sys.stderr,
        )
        sys.exit(1)
    except urllib.error.URLError as exc:
        print(
            f"error: cannot reach Resso API at {url}: {exc.reason}",
            file=sys.stderr,
        )
        sys.exit(1)


def _inflight_path(config: dict) -> Path:
    return Path(config["cache_dir"]) / "inventory.json"


def _read_cache(config: dict) -> dict | None:
    ttl = config["cache_ttl"]
    if ttl <= 0:
        return None
    path = _inflight_path(config)
    if not path.exists():
        return None
    stale = time.time() - path.stat().st_mtime > ttl
    if stale:
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def _write_cache(config: dict, data: dict) -> None:
    ttl = config["cache_ttl"]
    if ttl <= 0:
        return
    path = _inflight_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str))


def _sanitise_name(name: str) -> str:
    """Lowercase, replace runs of non‑alnum with underscore."""
    out = re.sub(r"[^a-zA-Z0-9]+", "_", name).strip("_").lower()
    return out if out else "unnamed"


def _uniq_hosts(assets: list[dict]) -> dict[str, str]:
    """Return {asset_id: safe_host_name} with dedup suffixes."""
    assigned: set[str] = set()
    result: dict[str, str] = {}
    for a in assets:
        raw = a.get("name", "unnamed")
        base = _sanitise_name(raw)
        host = base
        suffix = 1
        while host in assigned:
            host = f"{base}_{suffix}"
            suffix += 1
        assigned.add(host)
        result[a["id"]] = host
    return result


def _parse_connection(raw: str) -> dict:
    """Parse 'user@host:port' into ansible connection vars."""
    vars_: dict = {}
    user_host, _, port_part = raw.partition(":")
    if "@" in user_host:
        user, _, host = user_host.partition("@")
        if user:
            vars_["ansible_user"] = user
        if host:
            vars_["ansible_host"] = host
    elif user_host:
        vars_["ansible_host"] = user_host
    if port_part:
        try:
            vars_["ansible_port"] = int(port_part)
        except ValueError:
            pass
    return vars_


# ---------------------------------------------------------------------------
# main inventory builder
# ---------------------------------------------------------------------------

def build_inventory(config: dict) -> dict:
    # -- check cache -----------------------------------------------------------
    cached = _read_cache(config)
    if cached is not None:
        return cached

    # -- fetch -----------------------------------------------------------------
    path = _build_assets_url(config)
    raw_assets: list[dict] = _api_get(config, path)  # type: ignore[assignment]

    # Resolve detail for every asset (GET /assets/:id) so we get field values.
    assets: list[dict] = []
    for basic in raw_assets:
        aid = basic.get("id", "")
        if not aid:
            continue
        detail = _api_get(config, f"/assets/{aid}")
        if isinstance(detail, dict):
            assets.append(detail)

    # -- build groups & hostvars ------------------------------------------------
    groups: dict = {}
    hostvars: dict = {}
    tag_groups: dict[str, list[str]] = defaultdict(list)
    template_groups: dict[str, list[str]] = defaultdict(list)
    provider_groups: dict[str, list[str]] = defaultdict(list)
    no_template_hosts: list[str] = []
    no_provider_hosts: list[str] = []

    name_map = _uniq_hosts(assets)

    for asset in assets:
        host = name_map[asset["id"]]
        template_name = asset.get("templateName") or None
        provider = asset.get("provider") or None

        # host vars
        hv: dict = {
            "resso_id": asset["id"],
            "resso_name": asset.get("name", "unnamed"),
            "resso_template": template_name,
            "resso_provider": provider,
            "resso_created_at": asset.get("createdAt", ""),
            "resso_is_external": asset.get("isExternal", False),
            "resso_tags": [],
        }

        # -- field values -------------------------------------------------------
        fields: dict = asset.get("fields") or {}
        for field_name, fv in fields.items():
            key = _sanitise_name(field_name)
            ftype = fv.get("type", "")
            value = None

            if ftype == "tags" and isinstance(fv.get("tagList"), list):
                value = fv["tagList"]
                hv["resso_tags"].extend(value)
            elif ftype == "boolean":
                value = fv.get("boolValue")
            elif ftype in ("currency",):
                value = fv.get("doubleValue")
            elif ftype in ("date", "expirationDate"):
                value = fv.get("dateValue")
            elif ftype in ("singleLineText", "textMenu", "url", "longText"):
                value = fv.get("stringValue")
            elif ftype == "connection":
                value = fv.get("stringValue")
                if value:
                    hv.update(_parse_connection(value))
            elif ftype == "reference":
                # Not meaningful as a scalar var – skip.
                continue
            else:
                # file / encryptedFile – skip.
                continue

            if value is not None:
                hv[key] = value

        hostvars[host] = hv

        # -- tag groups ---------------------------------------------------------
        for tag in hv.get("resso_tags", []):
            safe_tag = _sanitise_name(str(tag))
            if safe_tag:
                tag_groups[f"tag_{safe_tag}"].append(host)

        # -- template groups ----------------------------------------------------
        if template_name:
            safe_tpl = _sanitise_name(template_name)
            template_groups[f"template_{safe_tpl}"].append(host)
        else:
            no_template_hosts.append(host)

        # -- provider groups ----------------------------------------------------
        if provider:
            safe_prv = _sanitise_name(provider)
            provider_groups[f"provider_{safe_prv}"].append(host)
        else:
            no_provider_hosts.append(host)

    # -- assemble inventory JSON -----------------------------------------------
    all_hosts = list(name_map.values())

    groups["all"] = {"hosts": all_hosts}
    if no_template_hosts:
        groups["no_template"] = {"hosts": no_template_hosts}
    if no_provider_hosts:
        groups["no_provider"] = {"hosts": no_provider_hosts}

    for group_name, members in template_groups.items():
        groups[group_name] = {"hosts": members}
    for group_name, members in provider_groups.items():
        groups[group_name] = {"hosts": members}
    for group_name, members in tag_groups.items():
        groups[group_name] = {"hosts": members}

    inventory: dict = {
        "_meta": {"hostvars": hostvars},
        **groups,
    }

    _write_cache(config, inventory)
    return inventory


def main() -> None:
    args = set(sys.argv[1:])
    config = _load_config()

    if not config["token"]:
        print(
            "error: RESSO_TOKEN is not set.  Set the environment variable or "
            "place it in ~/.resso/inventory.yml",
            file=sys.stderr,
        )
        sys.exit(1)

    if "--host" in args:
        idx = sys.argv.index("--host")
        if idx + 1 < len(sys.argv):
            host_name = sys.argv[idx + 1]
        else:
            print("error: --host requires a hostname argument", file=sys.stderr)
            sys.exit(1)
        inventory = build_inventory(config)
        hv = inventory.get("_meta", {}).get("hostvars", {}).get(host_name, {})
        print(json.dumps(hv, indent=2, default=str))
        return

    inventory = build_inventory(config)
    print(json.dumps(inventory, indent=2, default=str))


if __name__ == "__main__":
    main()
