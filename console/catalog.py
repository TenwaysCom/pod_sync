from __future__ import annotations

import copy
import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "config.local.json"

SITES = (
    {"code": "eu", "name": "EU"},
    {"code": "uk", "name": "UK"},
)

CONNECTORS = (
    {
        "id": "eu:cmc",
        "site_code": "eu",
        "code": "cmc",
        "name": "CMC",
        "method": "Microsoft Graph / OneDrive，增量下载到 storage/pod/CMC",
        "warehouse": "CMC",
        "reserved": False,
    },
    {
        "id": "eu:emtc",
        "site_code": "eu",
        "code": "emtc",
        "name": "EMTC",
        "method": "Google Drive API，增量下载到 storage/pod/EMTC",
        "warehouse": "EMTC",
        "reserved": False,
    },
    {
        "id": "eu:westerman",
        "site_code": "eu",
        "code": "westerman",
        "name": "Westerman",
        "method": "Indicium API。先从 Odoo 找候选，再按拉取池逐单下载",
        "warehouse": "Westerman",
        "reserved": False,
    },
    {
        "id": "eu:burger",
        "site_code": "eu",
        "code": "burger",
        "name": "Burger",
        "method": "收文件接口 POST /api/burger/pod，按出库单号落盘后推送",
        "warehouse": "Burger",
        "reserved": False,
    },
    {
        "id": "uk:uk_cmc",
        "site_code": "uk",
        "code": "uk_cmc",
        "name": "UK CMC",
        "method": "预留 OneDrive 接口，尚未接通",
        "warehouse": "UK-CMC",
        "reserved": True,
    },
)

WAREHOUSE_CONNECTOR = {
    item["warehouse"].upper(): item["id"] for item in CONNECTORS
}

_PLACEHOLDER_PREFIXES = ("PASTE_", "OPTIONAL_", "CHANGE_ME", "TODO", "REPLACE_ME")
_CONFIG_CACHE: dict = {"stamp": None, "data": None}


def _config_stamp():
    try:
        stat = CONFIG_PATH.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def load_config() -> dict:
    """Load config.local.json, cached until the file changes.

    Callers get a deep copy so mutating the returned dict can never leak back
    into the cache. Avoids re-reading and re-parsing the file on every row of
    every request (the Odoo URL / storage secret helpers each call this).
    """

    stamp = _config_stamp()
    if stamp is None:
        return {}
    cached = _CONFIG_CACHE["data"]
    if _CONFIG_CACHE["stamp"] == stamp and isinstance(cached, dict):
        return copy.deepcopy(cached)
    try:
        payload = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    _CONFIG_CACHE.update(stamp=stamp, data=payload)
    return copy.deepcopy(payload)


def save_config(payload: dict) -> None:
    CONFIG_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    try:
        CONFIG_PATH.chmod(0o600)
    except OSError:
        pass
    _CONFIG_CACHE.update(
        stamp=_config_stamp(),
        data=copy.deepcopy(payload) if isinstance(payload, dict) else None,
    )


def _configured(value) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    upper = text.upper()
    return not any(upper.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES)


_FIELD_GROUPS = (
    {
        "id": "cmc",
        "name": "CMC OneDrive",
        "hint": "CMC 从 OneDrive 拉取文件用。已保存的值不会回显，输入新值才会替换。",
        "path": ("cmc_onedrive",),
        "fields": (
            ("refresh_token", "Refresh Token", True),
            ("access_token", "Access Token", True),
            ("client_id", "Client ID", False),
            ("client_secret", "Client Secret", True),
        ),
        "ready": "any",
        "ready_keys": ("refresh_token", "access_token"),
    },
    {
        "id": "emtc",
        "name": "EMTC Google Drive",
        "hint": "EMTC 从 Google Drive 拉取文件用。已保存的值不会回显，输入新值才会替换。",
        "path": ("emtc_gdrive",),
        "fields": (
            ("refresh_token", "Refresh Token", True),
            ("access_token", "Access Token", True),
            ("client_id", "Client ID", False),
            ("client_secret", "Client Secret", True),
        ),
        "ready": "any",
        "ready_keys": ("refresh_token", "access_token"),
    },
    {
        "id": "westerman",
        "name": "Westerman API",
        "hint": "Westerman Indicium 接口密钥。已保存的值不会回显，输入新值才会替换。",
        "path": ("westerman_api",),
        "fields": (("api_key", "API Key", True),),
        "ready": "all",
        "ready_keys": ("api_key",),
    },
    {
        "id": "burger",
        "name": "Burger 接口令牌",
        "hint": "Odoo 调用 POST /api/burger/pod 时使用的令牌。已保存的值不会回显，输入新值才会替换。",
        "path": ("burger_ingest",),
        "fields": (("api_token", "接口令牌", True),),
        "ready": "all",
        "ready_keys": ("api_token",),
    },
    {
        "id": "uk_odoo",
        "name": "UK Odoo",
        "hint": "UK 站点的 Odoo 地址和密钥。密钥不会回显，留空表示保持原值。",
        "path": ("sites", "uk", "odoo"),
        "fields": (
            ("url", "网址", False),
            ("db", "数据库", False),
            ("api_key", "API Key", True),
        ),
        "ready": "all",
        "ready_keys": ("api_key", "db"),
    },
    {
        "id": "uk_cmc",
        "name": "UK CMC OneDrive",
        "hint": "UK CMC 仍是预留接口。enabled 打开之后，这里才会按 Refresh Token 显示已配置。",
        "path": ("uk_cmc_onedrive",),
        "fields": (
            ("refresh_token", "Refresh Token", True),
            ("client_id", "Client ID", False),
            ("client_secret", "Client Secret", True),
        ),
        "ready": "enabled_token",
        "ready_keys": ("refresh_token",),
    },
)

_ODOO_GROUPS = (
    {
        "id": "odoo_query",
        "name": "EU Odoo 查询",
        "hint": "查询走 QueryDeluxe。测试和正式各自保存 App Key、App Secret。已保存的值不会回显，留空表示保持原值。",
        "fields": (
            ("app_key", "App Key", True),
            ("app_secret", "App Secret", True),
        ),
    },
    {
        "id": "odoo_write",
        "name": "EU Odoo 回写",
        "hint": "回写走 /api/pod/trackings。测试和正式各自保存 API Token。已保存的值不会回显，留空表示保持原值。",
        "fields": (("api_token", "API Token", True),),
    },
)


def _dig(cfg: dict, path: tuple[str, ...]) -> dict:
    node: object = cfg
    for key in path:
        if not isinstance(node, dict):
            return {}
        node = node.get(key) or {}
    return node if isinstance(node, dict) else {}


def _ensure(cfg: dict, path: tuple[str, ...]) -> dict:
    node = cfg
    for key in path:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    return node


def _field_view(section: dict, key: str, label: str, secret: bool) -> dict:
    return {
        "key": key,
        "label": label,
        "secret": secret,
        "configured": _configured(section.get(key)),
        "value": "" if secret else str(section.get(key) or ""),
    }


def _group_ready(spec: dict, section: dict) -> bool:
    keys = spec["ready_keys"]
    if spec["ready"] == "any":
        return any(_configured(section.get(key)) for key in keys)
    if spec["ready"] == "enabled_token":
        return section.get("enabled") is True and any(_configured(section.get(key)) for key in keys)
    return all(_configured(section.get(key)) for key in keys)


def _odoo_environments(cfg: dict) -> dict:
    raw = (cfg.get("odoo") or {}).get("environments")
    if not isinstance(raw, dict):
        return {}
    return {key: value for key, value in raw.items() if isinstance(value, dict)}


def _environment_rows(cfg: dict, fields: tuple) -> list[dict]:
    environments = _odoo_environments(cfg)
    rows = []
    for name, fallback in (("test", "测试"), ("production", "正式")):
        env = environments.get(name) or {}
        rows.append(
            {
                "id": name,
                "label": str(env.get("label") or fallback),
                "base_url": str(env.get("base_url") or "").rstrip("/"),
                "fields": [_field_view(env, key, label, secret) for key, label, secret in fields],
            }
        )
    return rows


def _environment_ready(row: dict) -> bool:
    return all(field["configured"] for field in row["fields"])


def secret_status(config: dict | None = None) -> list[dict]:
    """Show whether a secret exists. Never return the secret itself."""

    cfg = config if config is not None else load_config()
    rows = []
    for spec in _FIELD_GROUPS:
        section = _dig(cfg, spec["path"])
        rows.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "hint": spec["hint"],
                "configured": _group_ready(spec, section),
                "fields": [_field_view(section, key, label, secret) for key, label, secret in spec["fields"]],
                "environments": [],
            }
        )
    active = str((cfg.get("odoo") or {}).get("active") or "test")
    for spec in _ODOO_GROUPS:
        environments = _environment_rows(cfg, spec["fields"])
        current = next((item for item in environments if item["id"] == active), environments[0])
        rows.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "hint": spec["hint"],
                "configured": _environment_ready(current),
                "fields": [],
                "environments": environments,
            }
        )
    order = ("cmc", "emtc", "westerman", "burger", "odoo_query", "odoo_write", "uk_odoo", "uk_cmc")
    rows.sort(key=lambda item: order.index(item["id"]))
    return rows


def _clean_text(value: object, limit: int = 4000) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        raise ValueError("凭据内容过长")
    return text


def _apply_fields(section: dict, fields: dict, allowed: tuple) -> None:
    secret_keys = {key for key, _label, secret in allowed if secret}
    known = {key for key, _label, _secret in allowed}
    for key, raw in fields.items():
        if key not in known:
            raise ValueError("不能修改这项凭据")
        text = _clean_text(raw)
        if key in secret_keys and not text:
            continue
        if key not in secret_keys and not text and key in {"url", "db"}:
            section[key] = ""
            continue
        if text:
            section[key] = text


def update_secret(secret_id: str, payload: dict) -> list[dict]:
    """Replace only the fields the operator typed. Blank secrets stay as they are."""

    cfg = load_config()
    if not cfg:
        raise ValueError("config.local.json 不存在")
    group = next((item for item in _FIELD_GROUPS if item["id"] == secret_id), None)
    odoo_group = next((item for item in _ODOO_GROUPS if item["id"] == secret_id), None)
    if group is None and odoo_group is None:
        raise ValueError("没有这项凭据")
    if group is not None:
        _apply_fields(_ensure(cfg, group["path"]), payload.get("fields") or {}, group["fields"])
    else:
        odoo = _ensure(cfg, ("odoo",))
        environments = odoo.get("environments")
        if not isinstance(environments, dict):
            environments = {}
            odoo["environments"] = environments
        incoming = payload.get("environments") or {}
        if not isinstance(incoming, dict):
            raise ValueError("环境凭据格式不正确")
        for name in ("test", "production"):
            raw = incoming.get(name) or {}
            if not isinstance(raw, dict):
                raise ValueError("环境凭据格式不正确")
            env = environments.get(name)
            if not isinstance(env, dict):
                env = {"label": "测试" if name == "test" else "正式"}
                environments[name] = env
            base_url = _clean_text(raw.get("base_url"), limit=300).rstrip("/")
            if base_url:
                if not base_url.startswith(("http://", "https://")):
                    raise ValueError("Odoo 网址需要以 http:// 或 https:// 开头")
                env["base_url"] = base_url
            allowed = {key: raw.get(key, "") for key, _label, _secret in odoo_group["fields"]}
            _apply_fields(env, allowed, odoo_group["fields"])
    save_config(cfg)
    return secret_status(cfg)


def apply_runtime_settings(batch_size: int, retry_interval_hours: int) -> bool:
    """Write the adjustable engine knobs. Leave credentials untouched."""

    cfg = load_config()
    if not cfg:
        return False
    odoo_push = dict(cfg.get("odoo_push") or {})
    odoo_push["batch_limit"] = batch_size
    odoo_push["not_found_retry_hours"] = retry_interval_hours
    cfg["odoo_push"] = odoo_push
    westerman = dict(cfg.get("westerman_api") or {})
    westerman["pool_batch_limit"] = batch_size
    westerman["no_pod_retry_hours"] = retry_interval_hours
    westerman["failed_requeue_hours"] = retry_interval_hours
    cfg["westerman_api"] = westerman
    save_config(cfg)
    return True


def set_active_target(name: str) -> dict:
    """Switch the active Odoo environment in config.local.json."""

    from odoo.platform import TARGETS, public_targets

    target = str(name or "").strip()
    if target not in TARGETS:
        raise ValueError("Odoo 环境只能是 test 或 production")
    cfg = load_config()
    odoo = dict(cfg.get("odoo") or {})
    environments = {
        key: value
        for key, value in (odoo.get("environments") or {}).items()
        if isinstance(value, dict)
    }
    if target not in environments or not str(
        (environments.get(target) or {}).get("base_url") or ""
    ).strip():
        raise ValueError("这个 Odoo 环境还没有配置网址")
    odoo["active"] = target
    cfg["odoo"] = odoo
    save_config(cfg)
    return public_targets(cfg)
