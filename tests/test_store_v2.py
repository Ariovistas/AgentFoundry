"""Schema migrations, passwords and sessions, roles, audit, drafts and durable memory."""
import sqlite3

import pytest

from agentfoundry import store as store_mod
from agentfoundry.store import DraftConflict, Store, hash_password, verify_password

PW = "correct-horse-battery"


def test_new_database_applies_every_migration(tmp_path):
    s = Store(tmp_path / "h")
    assert s.applied == [1, 2]
    assert s.schema_version() == store_mod.SCHEMA_VERSION
    s.close()
    again = Store(tmp_path / "h")
    assert again.applied == []
    again.close()


@pytest.mark.parametrize("drop_meta", [False, True])
def test_beta_database_upgrades_to_v2(tmp_path, drop_meta):
    home = tmp_path / "beta"
    home.mkdir()
    con = sqlite3.connect(home / "agentfoundry.db")
    con.executescript(store_mod.SCHEMA)
    if drop_meta:
        con.execute("DROP TABLE meta")
    con.commit()
    con.close()
    s = Store(home)
    assert s.applied == [2]
    assert s.schema_version() == 2
    ws, uid, _ = s.bootstrap("demo")
    assert s.memory_save(ws, uid, "t", "content here", "ref")
    s.close()


def test_newer_database_is_refused(tmp_path):
    s = Store(tmp_path / "h")
    with s.tx() as c:
        c.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
    s.close()
    with pytest.raises(RuntimeError, match="newer"):
        Store(tmp_path / "h")


def test_password_hash_roundtrip_and_salt():
    a, b = hash_password(PW), hash_password(PW)
    assert a != b and a.startswith("scrypt$")
    assert verify_password(PW, a) and not verify_password("wrong-password", a)


@pytest.fixture
def s(tmp_path):
    st = Store(tmp_path / "h")
    yield st
    st.close()


def boot(s):
    ws, uid, _ = s.bootstrap("demo")
    return ws, uid


def test_bootstrap_is_idempotent(s):
    a = s.bootstrap("demo")
    b = s.bootstrap("demo")
    assert a[0] == b[0] and a[1] == b[1]


def test_short_password_refused(s):
    _, uid = boot(s)
    with pytest.raises(ValueError):
        s.set_password(uid, "short")


def test_login_session_logout(s):
    _ws, uid = boot(s)
    assert s.login("local", PW) is None
    s.set_password(uid, PW)
    assert s.login("local", "not-the-password") is None
    assert s.login("nobody", PW) is None
    token, csrf, who = s.login("local", PW)
    assert who == uid and csrf
    assert s.session(token)["user_id"] == uid
    s.logout(token)
    assert s.session(token) is None


def test_session_expires(s):
    _, uid = boot(s)
    s.set_password(uid, PW)
    token, _, _ = s.login("local", PW, now=1000.0)
    assert s.session(token, now=1001.0) is not None
    assert s.session(token, now=1000.0 + store_mod.SESSION_SECONDS + 1) is None


def test_password_change_revokes_sessions(s):
    _, uid = boot(s)
    s.set_password(uid, PW)
    token, _, _ = s.login("local", PW)
    s.set_password(uid, PW + "-new")
    assert s.session(token) is None


def test_model_users_cannot_log_in(s):
    ws, _ = boot(s)
    bot, _ = s.add_user(ws, "bot", ["viewer"], kind="model")
    s.set_password(bot, PW)
    assert s.login("bot", PW) is None


def test_tokens_are_stored_hashed(s):
    _ws, uid = boot(s)
    tok = s.rotate_token(uid)
    assert s.user_by_token(tok)["id"] == uid
    raw = s.conn.execute("SELECT token_hash FROM user WHERE id=?", (uid,)).fetchone()[0]
    assert tok not in raw


def test_roles_grant_revoke_and_last_admin(s):
    ws, uid = boot(s)
    other, _ = s.add_user(ws, "priya", ["reviewer"])
    s.grant_role(ws, other, "operator", uid)
    assert {"reviewer", "operator"} <= s.roles(ws, other)
    with pytest.raises(ValueError):
        s.grant_role(ws, other, "wizard", uid)
    s.change_role(ws, other, "operator", uid)
    assert "operator" not in s.roles(ws, other)
    with pytest.raises(ValueError, match="last admin"):
        s.change_role(ws, uid, "admin", uid)


def test_role_removal_revokes_sessions(s):
    ws, uid = boot(s)
    other, _ = s.add_user(ws, "priya", ["reviewer", "operator"])
    s.set_password(other, PW)
    token, _, _ = s.login("priya", PW)
    assert s.change_role(ws, other, "operator", uid) == 1
    assert s.session(token) is None


def test_audit_log_records_actions(s):
    ws, uid = boot(s)
    other, _ = s.add_user(ws, "priya", ["reviewer"])
    s.grant_role(ws, other, "operator", uid)
    kinds = [a["kind"] for a in s.audit_log(ws)]
    assert "membership.granted" in kinds


def test_members_groups_roles(s):
    ws, _uid = boot(s)
    s.add_user(ws, "priya", ["reviewer", "viewer"])
    m = {x["name"]: x for x in s.members(ws)}
    assert sorted(m["priya"]["roles"]) == ["reviewer", "viewer"]


@pytest.mark.parametrize("bad", ["", "has space", "x" * 41, "semi;colon"])
def test_workspace_names(s, bad):
    _, uid = boot(s)
    with pytest.raises(ValueError):
        s.create_workspace(bad, uid)


def test_second_workspace_is_isolated(s):
    ws, uid = boot(s)
    ws2 = s.create_workspace("lab", uid)
    assert {w["name"] for w in s.workspaces_for(uid)} == {"demo", "lab"}
    s.memory_save(ws, uid, "Pilot", "Harbor Lights pilot shipped", "ref")
    assert s.memory_search(ws2, "harbor pilot") == []


def test_draft_revisions_conflict(s):
    ws, uid = boot(s)
    assert s.save_draft(ws, "triage", "{}", uid, None)["revision"] == 1
    assert s.save_draft(ws, "triage", "{ }", uid, 1)["revision"] == 2
    with pytest.raises(DraftConflict):
        s.save_draft(ws, "triage", "{}", uid, 1)
    with pytest.raises(DraftConflict):
        s.save_draft(ws, "new-one", "{}", uid, 4)
    assert [d["name"] for d in s.drafts(ws)] == ["triage"]
    assert s.draft(ws, "triage")["body"] == "{ }"


def test_memory_save_is_content_addressed(s):
    ws, uid = boot(s)
    a = s.memory_save(ws, uid, "Pilot", "Harbor Lights pilot shipped", "ref")
    b = s.memory_save(ws, uid, "Pilot again", "Harbor Lights pilot shipped", "ref2")
    assert a == b and len(s.memory_list(ws)) == 1


def test_memory_search_ranks_and_ignores_short_words(s):
    ws, uid = boot(s)
    s.memory_save(ws, uid, "Pilot", "Harbor Lights pilot cut support costs", "r1")
    s.memory_save(ws, uid, "Weather", "Rain expected on Friday", "r2")
    hits = s.memory_search(ws, "support costs of the pilot")
    assert hits[0]["title"] == "Pilot"
    assert s.memory_search(ws, "a an of") == []


def test_memory_search_tolerates_fts_syntax(s):
    ws, uid = boot(s)
    s.memory_save(ws, uid, "Pilot", "Harbor Lights pilot", "r1")
    assert isinstance(s.memory_search(ws, 'pilot" OR NEAR(x'), list)


def test_memory_expiry(s):
    ws, uid = boot(s)
    s.memory_save(ws, uid, "Pilot", "Harbor Lights pilot", "r1", ttl_days=1)
    import time
    assert s.memory_search(ws, "pilot")
    assert s.memory_search(ws, "pilot", now=time.time() + 2 * 86400) == []


def test_memory_delete_leaves_tombstone_and_clears_content(s):
    ws, uid = boot(s)
    mid = s.memory_save(ws, uid, "Pilot", "Harbor Lights pilot", "r1")
    assert s.memory_delete(ws, mid, uid) is True
    assert s.memory_delete(ws, mid, uid) is False
    assert s.memory_search(ws, "pilot") == []
    assert s.tombstones(ws)[0]["ref"] == mid
    row = s.conn.execute("SELECT content FROM memory_item WHERE id=?", (mid,)).fetchone()
    assert row[0] == ""


def test_memory_saved_again_after_delete(s):
    ws, uid = boot(s)
    mid = s.memory_save(ws, uid, "Pilot", "Harbor Lights pilot", "r1")
    s.memory_delete(ws, mid, uid)
    assert s.memory_save(ws, uid, "Pilot", "Harbor Lights pilot", "r1") == mid
    assert s.memory_search(ws, "pilot")


def test_memory_needs_operator(s):
    ws, _ = boot(s)
    viewer, _ = s.add_user(ws, "v", ["viewer"])
    with pytest.raises(PermissionError):
        s.memory_save(ws, viewer, "t", "c", "r")
    with pytest.raises(PermissionError):
        s.memory_delete(ws, "mx", viewer)


@pytest.mark.parametrize("title,content", [("", "c"), ("t", ""), ("t" * 121, "c"), ("t", "c" * 4001)])
def test_memory_limits(s, title, content):
    ws, uid = boot(s)
    with pytest.raises(ValueError):
        s.memory_save(ws, uid, title, content, "r")
