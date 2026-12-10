"""Private local stage and Pro offer history, independent of checkout authorization."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

_MAX_PRO_HISTORY = 200


def _account_digest(account: str) -> str:
    return hashlib.sha256(account.strip().lower().encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as output:
            temporary = output.name
            json.dump(payload, output)
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def history_path(repo: Path, account: str) -> Path:
    return repo / "logs" / "stage-history" / (_account_digest(account) + ".json")


def read_history(repo: Path, account: str) -> list:
    try:
        data = json.loads(history_path(repo, account).read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def latest_history(repo: Path) -> list:
    try:
        paths = sorted((repo / "logs" / "stage-history").glob("*.json"),
                       key=lambda path: path.stat().st_mtime_ns, reverse=True)
        for path in paths:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data
    except (OSError, ValueError):
        pass
    return []


def record_history(repo: Path, account: str, step: int, status: str) -> None:
    entries = read_history(repo, account)[-99:]
    entries.append({"step": step, "status": status, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
    _atomic_write_json(history_path(repo, account), entries)


def pro_history_key(product: str, offer: str = "") -> str:
    clean_offer = str(offer or "").strip()
    return f"{product}:{clean_offer}" if clean_offer else product


def pro_history_path(repo: Path, account: str) -> Path:
    return repo / "logs" / "pro-history" / (_account_digest(account) + ".json")


def read_pro_history(repo: Path, account: str) -> dict[str, dict]:
    if not str(account or "").strip():
        return {}
    try:
        data = json.loads(pro_history_path(repo, account).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    clean: dict[str, dict] = {}
    for key, entry in data.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        product = entry.get("product")
        offer = entry.get("offer", "")
        at = entry.get("at", "")
        if not isinstance(product, str) or not product or not isinstance(offer, str):
            continue
        runs = entry.get("runs", 1)
        clean[key] = {
            "product": product,
            "offer": offer,
            "label": str(entry.get("label") or ""),
            "status": str(entry.get("status") or "checkout_opened"),
            "at": str(at or ""),
            "runs": runs if isinstance(runs, int) and runs > 0 else 1,
        }
    return clean


def tried_entry_for(history: dict[str, dict], product: str, offer: str = "") -> dict | None:
    if not history or not product:
        return None
    exact = history.get(pro_history_key(product, offer))
    if exact is not None:
        return exact
    if not offer:
        return history.get(product)
    return None


def record_pro_history(repo: Path, account: str, items: list[dict]) -> None:
    """Record locally that Android checkout opened for the reviewed offer(s)."""
    if not str(account or "").strip() or not items:
        return
    history = read_pro_history(repo, account)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for item in items:
        if not isinstance(item, dict):
            continue
        product = str(item.get("product") or "").strip()
        if not product:
            continue
        offer = str(item.get("offer") or "").strip()
        key = pro_history_key(product, offer)
        prev = history.get(key)
        history[key] = {
            "product": product,
            "offer": offer,
            "label": str(item.get("label") or ""),
            "status": "checkout_opened",
            "at": now,
            "runs": (prev.get("runs", 0) + 1) if isinstance(prev, dict) else 1,
        }
    if len(history) > _MAX_PRO_HISTORY:
        trimmed = sorted(history.items(), key=lambda kv: kv[1].get("at", ""))[-_MAX_PRO_HISTORY:]
        history = dict(trimmed)
    _atomic_write_json(pro_history_path(repo, account), history)


def clear_pro_history(repo: Path, account: str) -> None:
    if not str(account or "").strip():
        return
    try:
        pro_history_path(repo, account).unlink()
    except FileNotFoundError:
        pass


def dismissed_notices_path(repo: Path) -> Path:
    return repo / "logs" / "dismissed-notices.json"


def read_dismissed_notices(repo: Path) -> frozenset[str]:
    try:
        data = json.loads(dismissed_notices_path(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    if not isinstance(data, list):
        return frozenset()
    return frozenset(item for item in data if isinstance(item, str) and 1 <= len(item) <= 48)


def dismiss_notice_id(repo: Path, notice_id: str) -> None:
    if not isinstance(notice_id, str) or not 1 <= len(notice_id) <= 48:
        return
    try:
        raw = json.loads(dismissed_notices_path(repo).read_text(encoding="utf-8"))
        entries = [item for item in raw if isinstance(item, str) and 1 <= len(item) <= 48] if isinstance(raw, list) else []
    except (OSError, ValueError):
        entries = []
    if notice_id not in entries:
        entries.append(notice_id)
    if len(entries) > _MAX_PRO_HISTORY:
        entries = entries[-_MAX_PRO_HISTORY:]
    _atomic_write_json(dismissed_notices_path(repo), entries)


def remote_notices_cache_path(repo: Path) -> Path:
    return repo / "logs" / "remote-notices.json"


def read_remote_notices_cache(repo: Path) -> dict | None:
    try:
        data = json.loads(remote_notices_cache_path(repo).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_remote_notices_cache(repo: Path, payload: dict) -> None:
    if isinstance(payload, dict):
        _atomic_write_json(remote_notices_cache_path(repo), payload)
