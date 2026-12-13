import os

from sessionboard.hosts import HostStore, parse_ssh_config, validate_entry


def write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


CONFIG = """\
# global options
Host *
    ServerAliveInterval 30

Host gpu1 gpu1.local           # two aliases, one entry
    HostName=192.168.1.10
    User = box
    Port=2222
    ProxyJump bastion

# a comment line
Host web
  HostName web.example.com

Host *.internal
    HostName ignored

Host !bastion *
    HostName ignored2

Host old
    HostName old.example.com  # inline comment
    User admin
"""


def test_parse_ssh_config(tmp_path):
    path = write(tmp_path, "config", CONFIG)
    entries = parse_ssh_config(path)
    by_alias = {e["alias"]: e for e in entries}
    assert set(by_alias) == {"gpu1", "gpu1.local", "web", "old"}
    g = by_alias["gpu1"]
    assert g["hostname"] == "192.168.1.10"
    assert g["user"] == "box"
    assert g["port"] == 2222
    assert g["proxyjump"] == "bastion"
    assert by_alias["web"]["user"] is None
    assert by_alias["old"]["user"] == "admin"     # inline comment stripped


def test_parse_include(tmp_path):
    inc = write(tmp_path, "extra.conf", "Host inc1\n  HostName 10.0.0.1\n")
    main = write(tmp_path, "config",
                 "Include extra.conf\nHost base\n  HostName 10.0.0.2\n")
    aliases = {e["alias"] for e in parse_ssh_config(main)}
    assert {"inc1", "base"} <= aliases


def test_parse_missing_file(tmp_path):
    assert parse_ssh_config(str(tmp_path / "nope")) == []


# ---------------------------------------------------------- validate_entry

def test_validate_ok_minimal():
    entry, err = validate_entry({"name": "gpu1", "alias": "gpu1"})
    assert err is None
    assert entry["alias"] == "gpu1"
    assert entry["port"] is None
    assert entry["enabled"] is True
    assert entry["read_only"] is False


def test_validate_ok_full():
    entry, err = validate_entry({
        "name": "gpu-2", "hostname": "10.0.0.5", "user": "box",
        "port": "2222", "jump": "box@bastion:22,10.0.0.1",
        "read_only": True, "no_full_access": True})
    assert err is None
    assert entry["port"] == 2222
    assert entry["jump"] == "box@bastion:22,10.0.0.1"


def test_validate_bad_names():
    for name in ("", "local", "-evil", "a b", "a;b", "x" * 65):
        entry, err = validate_entry({"name": name, "alias": "h"})
        assert entry is None and err, name


def test_validate_injection_attempts():
    bad = [
        {"name": "h1", "alias": "-oProxyCommand=x"},
        {"name": "h1", "alias": "a;rm -rf /"},
        {"name": "h1", "hostname": "$(id)"},
        {"name": "h1", "hostname": "`id`"},
        {"name": "h1", "user": "root -oX"},
        {"name": "h1", "hostname": "h", "jump": "a; b"},
        {"name": "h1", "hostname": "h", "jump": "$(id)"},
    ]
    for data in bad:
        entry, err = validate_entry(data)
        assert entry is None and err, data


def test_validate_needs_alias_or_hostname_and_port_range():
    entry, err = validate_entry({"name": "h1"})
    assert entry is None and "别名或主机名" in err
    for port in (0, 65536, "abc"):
        entry, err = validate_entry({"name": "h1", "hostname": "h",
                                     "port": port})
        assert entry is None and "端口" in err


# ------------------------------------------------------------- HostStore

def test_host_store_persistence(tmp_path):
    path = str(tmp_path / "sub" / "hosts.json")
    store = HostStore(path)
    entry, _ = validate_entry({"name": "gpu1", "alias": "gpu1"})
    assert store.add(entry) is None
    assert store.add(entry) is not None          # duplicate
    store2 = HostStore(path)
    assert store2.get("gpu1")["alias"] == "gpu1"
    store2.set_enabled("gpu1", False)
    assert HostStore(path).get("gpu1")["enabled"] is False
    store2.remove("gpu1")
    assert HostStore(path).get("gpu1") is None


def test_host_store_corrupt_file(tmp_path):
    p = tmp_path / "hosts.json"
    p.write_text("{broken", encoding="utf-8")
    store = HostStore(str(p))
    assert store.list() == []
