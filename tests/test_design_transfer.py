import hashlib
import json
import zlib

import pytest
from ci.transfer import unpack, install_cache, verify_cache
from app.visual_state import COLUMNS


def bundle(name="notifications/" + "a"*64 + ".json"):
    tables = {k: [] for k in COLUMNS}
    tables["progress"] = [["oc_target", 1234]]
    files = {key: "e30=" for key in ("rules.json", "rotation.json", name)}
    data = dict(version=1, tables=tables, files=files, config={}, settings="")
    raw = zlib.compress(json.dumps(data).encode())
    return raw, hashlib.sha256(raw).hexdigest()


def test_handoff_integrity_and_chat():
    raw, expected = bundle()
    assert unpack(raw, expected, "oc_target")["tables"]["progress"][0][1] == 1234
    with pytest.raises(ValueError):
        unpack(raw+b"x", expected, "oc_target")
    with pytest.raises(ValueError):
        unpack(raw, expected, "oc_elsewhere")


@pytest.mark.parametrize("bad", ["../.env", "visual_sync.sqlite3", "/etc/hosts", "notifications/../oops"])
def test_handoff_path_guard(bad):
    with pytest.raises(ValueError):
        unpack(*bundle(bad), "oc_target")


def test_immutable_cache_replay(tmp_path):
    data = unpack(*bundle(), "oc_target")
    install_cache(tmp_path, data)
    verify_cache(tmp_path, data)
    install_cache(tmp_path, data)
    p = tmp_path / "rotation.json"
    assert p.read_bytes() == b"{}" and p.stat().st_mode & 0o077 == 0
    p.write_bytes(b"newer")
    with pytest.raises(ValueError):
        install_cache(tmp_path, data)
    assert p.read_bytes() == b"newer"


def test_handoff_refuses_foreign_file(tmp_path):
    (tmp_path/"other.json").touch()
    with pytest.raises(ValueError):
        install_cache(tmp_path, unpack(*bundle(), "oc_target"))
    assert len(list(tmp_path.iterdir())) == 1
