# Resso Ansible Dynamic Inventory

A dynamic inventory plugin for Ansible that pulls assets from a running Resso instance via its local HTTP API.

## Prerequisites

- **Python 3.10+** (uses `dict | list` type hints)
- **Ansible** installed on the control node
- **Resso** running with the local API enabled (Settings > API Server > Enable Local API)
- An **auth token** generated in Resso (required)

Optional:
- **PyYAML** — only needed if you use the YAML config file instead of environment variables.

## Quick start

```bash
# 1. Set required env vars
export RESSO_TOKEN="your-token-here"

# 2. List the inventory
ansible-inventory -i contrib/ansible/resso_inventory.py --list

# 3. Run a playbook against all servers
ansible-playbook -i contrib/ansible/resso_inventory.py playbook.yml
```

By default the plugin only includes assets whose template is **Server**.  To target a different template or all assets, see [Filtering](#filtering).

## Configuration

Options can be set via **environment variables** or a **YAML config file**.  Environment variables take precedence.

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `RESSO_HOST` | `localhost` | Hostname or IP of the Resso API server |
| `RESSO_PORT` | `544` | Port of the Resso API server |
| `RESSO_TOKEN` | *(required)* | Bearer token for authentication |
| `RESSO_CACHE_TTL` | `300` | Cache lifetime in seconds (`0` to disable) |
| `RESSO_CACHE_DIR` | `~/.cache/resso` | Directory for the cache file |
| `RESSO_FILTER_TEMPLATE` | `Server` | Template name to include (empty string = all templates) |
| `RESSO_FILTER_NAME` | `""` | Substring match on asset name |
| `RESSO_FILTER_TAGS` | `""` | Comma-separated tags; all must match |
| `RESSO_FILTER_QUERY` | `""` | Raw Resso query string (overrides the three filters above) |

### YAML config file

The plugin looks for a config file in this order (first match wins):

1. `./resso_inventory.yml` or `./resso_inventory.yaml`
2. `~/.resso/inventory.yml` or `~/.resso/inventory.yaml`

Requires PyYAML.  All keys from the table above are supported (without the `RESSO_` prefix):

```yaml
host: 192.168.1.50
port: 544
token: your-token-here
filter_template: Database
filter_tags: prod, aws
cache_ttl: 60
```

## Filtering

The plugin passes filter values directly to the Resso API as query parameters (`template`, `name`, `tags`).

| Scenario | What to set |
|---|---|
| Only Server assets (default) | Nothing — this is the default |
| Only Database assets | `RESSO_FILTER_TEMPLATE=Database` |
| All assets regardless of template | `RESSO_FILTER_TEMPLATE=""` |
| Assets named "web" | `RESSO_FILTER_NAME=web` |
| Assets tagged `prod` AND `aws` | `RESSO_FILTER_TAGS=prod,aws` |
| Advanced / combined filters | `RESSO_FILTER_QUERY="name contains 'web' AND tags contains 'prod'"` |

When `RESSO_FILTER_QUERY` is set it takes full precedence — the other three filter variables are ignored and the raw query is passed to the API's `query` parameter.

## Inventory structure

### Groups

| Group | Contents |
|---|---|
| `all` | Every matched asset |
| `template_<Name>` | Assets sharing a template (e.g. `template_server`) |
| `provider_<Provider>` | Assets from the same provider (e.g. `provider_aws`) |
| `tag_<TagName>` | Assets with a specific tag (e.g. `tag_production`) |
| `no_template` | Assets that have no template assigned |
| `no_provider` | Assets that have no provider assigned |

### Host variables

**Ansible connection variables** (populated from connection-type fields):

| Variable | Source |
|---|---|
| `ansible_host` | IP / hostname from the connection field |
| `ansible_user` | Username from the connection field |
| `ansible_port` | Port from the connection field |

`ansible_ssh_private_key_file` is **not** set automatically — Resso does not store private keys.

**Resso metadata** (`resso_*`):

| Variable | Type | Description |
|---|---|---|
| `resso_id` | string | Asset UUID |
| `resso_name` | string | Asset name |
| `resso_template` | string/null | Template name |
| `resso_provider` | string/null | Provider slug |
| `resso_created_at` | string | ISO-8601 creation timestamp |
| `resso_is_external` | bool | `true` if created via the API |
| `resso_tags` | list | All tag values across tag-type fields |

**Custom fields** are exposed as top-level host variables.  The field name is lowercased and spaces become underscores.  For example a field called "IP Address" becomes the host variable `ip_address`.

## Caching

Results are cached to `<cache_dir>/inventory.json`.  The cache is reused until its mtime exceeds `RESSO_CACHE_TTL` seconds.  Set `RESSO_CACHE_TTL=0` to disable caching entirely.

## Duplicate host names

If multiple assets share the same name the plugin appends a numeric suffix (`_1`, `_2`, ...) to keep Ansible host names unique.

## Examples

```bash
# List all Server assets
export RESSO_TOKEN="abc123"
ansible-inventory -i contrib/ansible/resso_inventory.py --list

# List only production-tagged servers
RESSO_FILTER_TAGS=prod ansible-inventory -i contrib/ansible/resso_inventory.py --list

# List all assets (no template filter)
RESSO_FILTER_TEMPLATE="" ansible-inventory -i contrib/ansible/resso_inventory.py --list

# Use a custom query
RESSO_FILTER_QUERY="name contains 'db' AND tags contains 'staging'" \
  ansible-inventory -i contrib/ansible/resso_inventory.py --list

# Get variables for a single host
ansible-inventory -i contrib/ansible/resso_inventory.py --host my_server
```
