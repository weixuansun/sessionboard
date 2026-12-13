"""Hub mode: SSH host entries + ~/.ssh/config parsing.

Every user-supplied value that can reach an ssh argv element is validated
here (hosts.validate_entry); remote.py re-checks before spawning.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# alias / hostname / jump element: letters, digits, and _ . @ : % [ ] -
VALUE_RE = re.compile(r"^[A-Za-z0-9_.@:%\[\]-]+$")
USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
RESERVED_NAMES = {"local"}

# ssh config Host patterns we skip (wildcards / negations)
_PATTERN_CHARS = set("*?!")


def parse_ssh_config(path="~/.ssh/config", _depth=0):
    """Parse ssh config into concrete host suggestions.

    Returns a list of {alias, hostname, user, port, proxyjump}, one per
    concrete alias (Host patterns containing * ? ! are skipped).
    Handles multiple aliases per Host line, case-insensitive keys, both
    "Key Value" and "Key=Value" forms, comments (#), and simple relative
    Include directives (one directory level, depth-limited).
    """
    path = os.path.expanduser(path)
    entries = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return entries

    current = None            # list of aliases for the open Host block

    def flush():
        nonlocal current
        if not current:
            return
        hosts = [a for a in current["aliases"]
                 if not _PATTERN_CHARS.intersection(a)]
        for alias in hosts:
            entries.append({"alias": alias,
                            "hostname": current.get("hostname"),
                            "user": current.get("user"),
                            "port": current.get("port"),
                            "proxyjump": current.get("proxyjump")})
        current = None

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        kv = re.match(r"^([A-Za-z0-9]+)\s*=\s*(.*)$", line)
        if kv:                                  # Key=Value / Key = Value
            key, value = kv.group(1), kv.group(2)
        else:                                   # Key Value
            parts = line.split(None, 1)
            key = parts[0]
            value = parts[1] if len(parts) > 1 else ""
        key = key.strip().lower()
        value = value.strip()
        # strip inline comment (only when preceded by whitespace)
        for i, ch in enumerate(value):
            if ch == "#" and i > 0 and value[i - 1] in " \t":
                value = value[:i].rstrip()
                break
        if key == "include":
            if _depth < 2:
                for inc in value.split():
                    if not os.path.isabs(inc):
                        inc = os.path.join(os.path.dirname(path), inc)
                    import glob as _glob
                    for p in sorted(_glob.glob(inc)):
                        entries.extend(
                            parse_ssh_config(p, _depth=_depth + 1))
            continue
        if key == "host":
            flush()
            current = {"aliases": value.split()}
            continue
        if current is None:
            continue            # global options block: ignore
        if key == "hostname":
            current["hostname"] = value
        elif key == "user":
            current["user"] = value
        elif key == "port":
            try:
                current["port"] = int(value)
            except ValueError:
                pass
        elif key == "proxyjump":
            current["proxyjump"] = value
    flush()
    return entries


def _check_value(label, value, pattern, allow_comma=False):
    """Validate one ssh-bound value; returns an error string or None."""
    if value is None:
        return None
    value = str(value)
    if not value or value.startswith("-"):
        return f"{label} 不合法"
    if allow_comma:
        parts = value.split(",")
        if any(not p for p in parts):
            return f"{label} 不合法"
    else:
        parts = [value]
    for p in parts:
        if not pattern.match(p):
            return f"{label} 含有非法字符"
    return None


def validate_entry(data):
    """Validate/normalise a host entry dict.  Returns (entry, error)."""
    entry = {}
    name = str(data.get("name") or "").strip()
    if not NAME_RE.match(name):
        return None, "名称不合法：字母数字开头，可含 . _ -，最长 64"
    if name in RESERVED_NAMES:
        return None, f"名称 {name} 是保留字"
    entry["name"] = name

    alias = (data.get("alias") or "").strip() or None
    hostname = (data.get("hostname") or "").strip() or None
    user = (data.get("user") or "").strip() or None
    jump = (data.get("jump") or "").strip() or None
    port = data.get("port")

    err = _check_value("别名", alias, VALUE_RE) or \
        _check_value("主机名", hostname, VALUE_RE) or \
        _check_value("用户", user, USER_RE) or \
        _check_value("跳板机", jump, VALUE_RE, allow_comma=True)
    if err:
        return None, err
    if not alias and not hostname:
        return None, "需要 ssh 别名或主机名"
    if port in (None, ""):
        port = None
    else:
        try:
            port = int(port)
        except (TypeError, ValueError):
            return None, "端口必须是 1-65535 的数字"
        if not 1 <= port <= 65535:
            return None, "端口必须是 1-65535 的数字"
    entry.update({"alias": alias, "hostname": hostname, "user": user,
                  "port": port, "jump": jump,
                  "read_only": bool(data.get("read_only")),
                  "no_full_access": bool(data.get("no_full_access")),
                  "enabled": bool(data.get("enabled", True))})
    return entry, None


class HostStore:
    """JSON persistence for hub hosts (<state_dir>/hosts.json)."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._hosts = {}
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            hosts = data.get("hosts") if isinstance(data, dict) else data
            if isinstance(hosts, list):
                for h in hosts:
                    if isinstance(h, dict) and h.get("name"):
                        self._hosts[h["name"]] = h
        except FileNotFoundError:
            pass
        except (json.JSONDecodeError, OSError):
            self._hosts = {}

    def _save(self):
        d = os.path.dirname(self.path)
        try:
            if d:
                os.makedirs(d, mode=0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d or ".", prefix=".hosts-",
                                       suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"hosts": list(self._hosts.values())}, f,
                          ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def list(self):
        with self._lock:
            return [dict(h) for h in self._hosts.values()]

    def get(self, name):
        with self._lock:
            h = self._hosts.get(name)
            return dict(h) if h else None

    def add(self, entry):
        with self._lock:
            if entry["name"] in self._hosts:
                return f"名称 {entry['name']} 已存在"
            self._hosts[entry["name"]] = dict(entry)
            self._save()
            return None

    def remove(self, name):
        with self._lock:
            self._hosts.pop(name, None)
            self._save()

    def set_enabled(self, name, enabled):
        with self._lock:
            if name in self._hosts:
                self._hosts[name]["enabled"] = bool(enabled)
                self._save()
