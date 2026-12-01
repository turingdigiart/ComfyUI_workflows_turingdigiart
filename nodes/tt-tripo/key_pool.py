"""Read machine-local Tripo settings and preserve ownership of remote resources."""

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path


DEFAULT_CONFIG = {
    "base_url": "https://openapi.tripo3d.ai/v3",
    "api_key_env": "TRIPO_API_KEY",
    "api_key": "",
    "key_pool_file": "",
    "request_timeout": 60,
    "poll_interval": 5,
}
OFFICIAL_BASES = {"https://openapi.tripo3d.ai/v3", "https://openapi.tripo3d.com/v3"}


def load_settings(plugin_dir, *, honor_override=True):
    """Return settings and the ordered alias-to-secret credentials. Never log the result."""
    cfg = dict(DEFAULT_CONFIG)
    local_file = Path(plugin_dir) / "tripo.local.json"
    try:
        local = json.loads(local_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        local = {}
    if isinstance(local, dict):
        cfg.update({name: local[name] for name in DEFAULT_CONFIG if name in local})
    cfg["base_url"] = (os.getenv("TRIPO_BASE_URL") or cfg["base_url"]).rstrip("/")
    override = os.getenv(cfg["api_key_env"] or "TRIPO_API_KEY", "").strip() if honor_override else ""
    credentials = {}
    if override:
        credentials["override"] = override
    else:
        default = (cfg["api_key"] or "").strip()
        if default:
            credentials["default"] = default
        pool_file = os.getenv("TRIPO_KEY_POOL_FILE") or cfg["key_pool_file"]
        if default and honor_override and cfg["base_url"] not in OFFICIAL_BASES:
            pool_file = ""
        if pool_file:
            pool = json.loads(Path(pool_file).read_text(encoding="utf-8-sig"))
            matching_region = cfg["base_url"] in OFFICIAL_BASES and pool.get("base_url", "").rstrip("/") == cfg["base_url"]
            if not matching_region and (not default or not honor_override):
                raise ValueError("Tripo 密钥池配置的官方 API 区域与当前节点不同。")
            entries = pool.get("keys") if matching_region else {}
            if matching_region and (not isinstance(entries, dict) or not entries):
                raise ValueError("Tripo 密钥池需要非空的 keys 对象。")
            for alias, secret in entries.items():
                if alias in {"default", "override"} or not isinstance(secret, str) or not secret.strip():
                    raise ValueError("Tripo 密钥池别名或值无效。")
                if secret.strip() not in credentials.values():
                    credentials[alias] = secret.strip()
    cfg["credentials"] = credentials
    cfg["api_key"] = next(iter(credentials.values()), "")
    return cfg


class CreditRefused(Exception):
    """The platform explicitly declined a new task for insufficient credit."""


def _decimal(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def task_was_billed(task):
    for field in ("credits_consumed", "cost_amount"):
        amount = _decimal(task.get(field))
        if amount is not None:
            return amount > 0
    return task.get("type") in {"text_to_model", "image_to_model", "multiview_to_model", "convert_model",
                                "animate_rig", "animate_retarget", "mesh_segmentation", "mesh_completion",
                                "mesh_decimation", "smart_uv"}


def completion_notice(plugin_dir, state_file, cfg, task_id, fetch_balance):
    """Once per completed, billed task. The original result survives any probe failure."""
    try:
        owner = cfg["observed_task_key"]
        region = cfg["base_url"]
        if region not in OFFICIAL_BASES:
            return ""
        with closing(sqlite3.connect(state_file, timeout=2)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS balance_checks (region TEXT, task TEXT, PRIMARY KEY (region, task))")
            claim = db.execute("INSERT OR IGNORE INTO balance_checks VALUES (?, ?)", (region, _resource_id(task_id)))
            if not claim.rowcount:
                return ""

        def empty(key):
            data = fetch_balance(key)
            return (isinstance(data, dict) and data.get("code") == 0 and isinstance(data.get("data"), dict)
                    and all(_decimal(data["data"].get(field)) == 0 for field in ("balance", "frozen")))

        if not empty(owner):
            return ""
        all_keys = load_settings(plugin_dir, honor_override=False)["credentials"].values()
        if owner not in all_keys or ("override" in cfg["credentials"] and len(all_keys) == 1):
            return ""
        if all(empty(key) for key in all_keys if key != owner):
            return "；TRIPO_POOL_EMPTY：本次任务已完成，所有已配置的 Tripo 密钥均已用完，可用及冻结余额均为零。"
    except Exception:
        # Network, parsing and bookkeeping are best-effort. An unknown balance is not zero.
        pass
    return ""


def _key_id(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _resource_id(value):
    if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
        return value.lower()
    return value


def route_request(cfg, state_file, references, send, *, is_submission):
    """Choose an account, retrying only a definitive rejection of an unbound new task.

    send(key) returns (response, new resources). Each SQLite transaction is short;
    no database lock is held during upload, task creation or polling.
    """
    creds = cfg["credentials"]
    by_id = {_key_id(key): key for key in creds.values()}
    if not by_id:
        raise ValueError("Tripo 未配置可用的 API Key。")
    region = cfg["base_url"]
    first = next(iter(by_id))
    with closing(sqlite3.connect(state_file, timeout=10)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS routing (region TEXT, resource TEXT, key_id TEXT NOT NULL, PRIMARY KEY (region, resource))")

        def lookup(resource):
            row = db.execute("SELECT key_id FROM routing WHERE region=? AND resource=?", (region, resource)).fetchone()
            return row[0] if row else None

        owners = {lookup(_resource_id(ref)) or first for ref in references}
        if len(owners) > 1 or not owners.issubset(by_id):
            raise RuntimeError("TRIPO_OWNER_UNAVAILABLE：此任务或输入属于另一枚密钥，请恢复对应凭证后继续。")
        candidates = list(by_id)
        if owners:
            candidates = list(owners)
        else:
            preferred = lookup("@current")
            if preferred in candidates:
                start = candidates.index(preferred)
                candidates = candidates[start:] + candidates[:start]

        for key_id in candidates:
            try:
                response, resources = send(by_id[key_id])
            except CreditRefused:
                if owners or not is_submission:
                    raise RuntimeError("TRIPO_OWNER_INSUFFICIENT：原任务或上传文件所属账户额度不足。请为该账户充值，或用本地原始文件创建独立任务。") from None
                if "override" in creds:
                    raise RuntimeError("TRIPO_OVERRIDE_INSUFFICIENT：显式指定的密钥额度不足。") from None
                continue
            if resources:
                try:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        for resource in resources:
                            resource = _resource_id(resource)
                            old_owner = lookup(resource)
                            if old_owner is not None and old_owner != key_id:
                                raise ValueError("Conflicting ownership")
                            db.execute("INSERT OR IGNORE INTO routing VALUES (?, ?, ?)", (region, resource, key_id))
                        if is_submission and not owners and "override" not in creds:
                            db.execute("INSERT OR REPLACE INTO routing VALUES (?, '@current', ?)", (region, key_id))
                except (ValueError, sqlite3.Error):
                    raise RuntimeError("Tripo 已受理任务 {0}，本机未能记录所属账户。请保留该 ID，不要重复提交。".format(resources[0])) from None
            return response
    raise RuntimeError("TRIPO_POOL_INSUFFICIENT：全部已配置密钥的额度均不足以提交本次任务，已停止提交。")
