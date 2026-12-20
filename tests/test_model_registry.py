import numpy as np
import psycopg
import pytest

from src.ml.registry import (
    ModelRegistry,
    build_parser,
    dump_joblib,
    load_joblib,
    pack_dir,
    should_promote,
    to_jsonable,
    unpack_dir,
)


def test_promote_when_no_active_and_beats_baselines():
    assert should_promote({"f1": 0.7}, None, [{"f1": 0.5}], "f1")


def test_promote_beats_active_and_baselines():
    assert should_promote({"f1": 0.8}, {"f1": 0.7}, [{"f1": 0.5}, {"f1": 0.6}], "f1")


def test_no_promote_loses_to_baseline():
    assert not should_promote({"f1": 0.8}, {"f1": 0.7}, [{"f1": 0.5}, {"f1": 0.9}], "f1")


def test_no_promote_loses_to_active():
    assert not should_promote({"f1": 0.6}, {"f1": 0.7}, [], "f1")


def test_ties_do_not_promote():
    assert not should_promote({"f1": 0.7}, {"f1": 0.7}, [], "f1")
    assert not should_promote({"f1": 0.7}, None, [{"f1": 0.7}], "f1")


def test_lower_is_better():
    assert should_promote({"loss": 0.2}, {"loss": 0.3}, [{"loss": 0.4}], "loss", False)
    assert not should_promote({"loss": 0.5}, {"loss": 0.3}, [], "loss", False)


def test_missing_key_does_not_promote():
    assert not should_promote({"acc": 1.0}, None, [], "f1")


def test_numpy_coercion():
    out = to_jsonable(
        {"a": np.float32(0.5), "b": np.int64(3), "c": [np.float64(1.5)], "d": np.array([1, 2])}
    )
    assert out == {"a": 0.5, "b": 3, "c": [1.5], "d": [1, 2]}
    assert isinstance(out["a"], float) and isinstance(out["b"], int)


def test_joblib_roundtrip():
    obj = {"x": [1, 2, 3], "y": np.arange(3)}
    back = load_joblib(dump_joblib(obj))
    assert back["x"] == [1, 2, 3] and list(back["y"]) == [0, 1, 2]


def test_pack_unpack_roundtrip(tmp_path):
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("hello")
    (src / "sub" / "b.txt").write_text("world")
    out = unpack_dir(pack_dir(src), tmp_path / "out")
    assert (out / "a.txt").read_text() == "hello"
    assert (out / "sub" / "b.txt").read_text() == "world"


def test_cli_parser():
    p = build_parser()
    assert p.parse_args(["list", "m"]).name == "m"
    ns = p.parse_args(["promote", "m", "3"])
    assert (ns.command, ns.name, ns.version) == ("promote", "m", 3)
    with pytest.raises(SystemExit):
        p.parse_args(["promote", "m", "x"])


@pytest.fixture
def reg(db_url):
    return ModelRegistry(db_url)


def test_save_auto_versions_per_name(reg):
    assert reg.save("a", b"1", "json", {"f1": np.float32(0.5)}) == 1
    assert reg.save("a", b"2", "json", {"f1": 0.6}, params={"k": 1}, notes="n") == 2
    assert reg.save("b", b"3", "json", {}) == 1
    assert reg.get_active("a") is None
    m = reg.get("a", 2)
    assert m is not None and m.artifact == b"2" and m.params == {"k": 1} and m.notes == "n"
    assert reg.get("a", 1).metrics == {"f1": 0.5}


def test_promote_exclusive_and_get_active(reg):
    for i in range(3):
        reg.save("a", bytes([i]), "joblib", {})
    reg.save("b", b"x", "joblib", {})
    reg.promote("a", 1)
    reg.promote("b", 1)
    reg.promote("a", 3)
    active = reg.get_active("a")
    assert active is not None and active.version == 3 and active.artifact == b"\x02"
    assert [v.version for v in reg.list_versions("a") if v.is_active] == [3]
    assert reg.get_active("b").version == 1


def test_promote_unknown_raises(reg):
    with pytest.raises(ValueError):
        reg.promote("nope", 1)


def test_db_rejects_two_active(reg, db_url):
    reg.save("a", b"1", "json", {})
    reg.save("a", b"2", "json", {})
    with psycopg.connect(db_url) as conn, pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("UPDATE model_registry SET is_active = TRUE WHERE name = 'a'")


def test_list_versions_excludes_bytes(reg):
    reg.save("a", b"1", "json", {"f1": 1.0})
    infos = reg.list_versions("a")
    assert len(infos) == 1 and not hasattr(infos[0], "artifact")


def test_load_active_cached(reg):
    reg.save("a", b"1", "json", {})
    reg.promote("a", 1)
    first = reg.load_active("a")
    assert reg.load_active("a") is first
    reg.save("a", b"2", "json", {})
    reg.promote("a", 2)
    assert reg.load_active("a").version == 2
    assert reg.load_active("zzz") is None
