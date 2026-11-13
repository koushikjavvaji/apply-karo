import json
import os
import stat

import pytest
from conftest import insert_job

from applykaro import config, db


@pytest.mark.parametrize("value,expected", [
    (None, []), ("", []), ("[]", []), ('["Java", "Go"]', ["Java", "Go"]), ("not json", []),
    ("null", []),           # a stored JSON null must not leak None to ', '.join(...)
    (["already", "list"], ["already", "list"]),
])
def test_pj(value, expected):
    assert db.pj(value) == expected


def test_pj_custom_default():
    assert db.pj("garbage", default={}) == {}
    assert db.pj('{"a": 1}', default={}) == {"a": 1}


@pytest.mark.parametrize("value,expected", [
    (None, "[]"), ([], "[]"), (["₹ 20 LPA", "Bengaluru"], '["₹ 20 LPA", "Bengaluru"]'),
    ("Java, Spring", '["Java, Spring"]'), ("", "[]"), (("a", "b"), '["a", "b"]'),
])
def test_jl(value, expected):
    assert db.jl(value) == expected


def test_jl_pj_roundtrip_unicode():
    v = ["हिंदी", "emoji 🚀", 'quote "x"']
    assert db.pj(db.jl(v)) == v


def test_kv_get_set_and_overwrite():
    assert db.kv_get("missing") == ""
    assert db.kv_get("missing", "dflt") == "dflt"
    db.kv_set("telegram_last_id:123", "456")
    db.kv_set("telegram_last_id:123", "789")
    assert db.kv_get("telegram_last_id:123") == "789"


def test_job_dict_decodes_json_columns():
    jid = insert_job(fit_reasons=["payments match"], red_flags=None)
    with db.tx() as c:
        d = db.job_dict(c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
    assert d["skills"] == ["Java", "Spring Boot", "Kafka"] and d["fit_reasons"] == ["payments match"] and d["red_flags"] == []


def test_tx_rolls_back_on_error():
    with pytest.raises(RuntimeError):
        with db.tx() as c:
            c.execute("INSERT INTO kv(k,v) VALUES('x','1')")
            raise RuntimeError("boom")
    assert db.kv_get("x") == ""


def test_now_format():
    assert len(db.now()) == 19 and db.now()[4] == "-" and db.now()[10] == " "


# ------------------------------------------------------------------ config

def test_load_settings_defaults_are_not_shared():
    s = config.load_settings()
    s["target_roles"].append("astronaut")
    assert "astronaut" not in config.load_settings()["target_roles"]
    assert "astronaut" not in config.DEFAULT_SETTINGS["target_roles"]


def test_save_and_load_settings_roundtrip_and_coercion():
    s = config.load_settings()
    s.update({"daily_top_n": "15", "followup_after_days": None, "max_experience_years": "2.5",
              "preferred_locations": "Bengaluru, Remote ,", "max_followups": -3})
    config.save_settings(s)
    out = config.load_settings()
    assert out["daily_top_n"] == 15
    assert out["followup_after_days"] == config.DEFAULT_SETTINGS["followup_after_days"]
    assert out["max_experience_years"] == 2.5
    assert out["preferred_locations"] == ["Bengaluru", "Remote"]
    assert out["max_followups"] == 0
    assert not list(config.DATA.glob(".settings.json.*"))  # no temp files left behind


def test_corrupt_or_wrong_type_settings_fall_back_to_defaults():
    config.SETTINGS_FILE.write_text("{not json")
    assert config.load_settings()["daily_top_n"] == config.DEFAULT_SETTINGS["daily_top_n"]
    config.SETTINGS_FILE.write_text("[1, 2, 3]")
    assert config.load_settings()["target_roles"] == config.DEFAULT_SETTINGS["target_roles"]


def test_set_env_var_upserts_and_is_private(monkeypatch):
    monkeypatch.delenv("GMAIL_ADDRESS", raising=False)
    config.ENV_FILE.write_text("# my secrets\nexport GMAIL_ADDRESS=old@gmail.com\nOTHER=1\nGMAIL_ADDRESS=older@gmail.com\n")
    config.set_env_var("GMAIL_ADDRESS", "new@gmail.com")
    config.set_env_var("SENDER_NAME", "Koushik\nINJECTED=1")
    lines = config.ENV_FILE.read_text().splitlines()
    assert lines.count("GMAIL_ADDRESS=new@gmail.com") == 1
    assert not any("old@" in ln or "older@" in ln for ln in lines)
    assert "OTHER=1" in lines and "# my secrets" in lines
    assert "INJECTED=1" not in lines
    assert os.environ["GMAIL_ADDRESS"] == "new@gmail.com"
    assert stat.S_IMODE(config.ENV_FILE.stat().st_mode) == 0o600


def test_env_strips_whitespace(monkeypatch):
    monkeypatch.setenv("APPLYKARO_X", "  v  ")
    assert config.env("APPLYKARO_X") == "v" and config.env("APPLYKARO_MISSING", "d") == "d"


def test_settings_file_is_valid_json():
    config.save_settings(config.load_settings())
    assert json.loads(config.SETTINGS_FILE.read_text())["model_fast"] == "haiku"


def test_applykaro_home_tilde_is_expanded(tmp_path):
    import subprocess
    import sys
    env = {**os.environ, "HOME": str(tmp_path), "APPLYKARO_HOME": "~/akhome"}
    out = subprocess.run([sys.executable, "-c", "from applykaro import config; print(config.ROOT)"],
                         env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == str((tmp_path / "akhome").resolve())
    assert (tmp_path / "akhome" / "data").is_dir()
