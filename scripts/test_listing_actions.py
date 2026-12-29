import json
import subprocess

import listing_actions as la
import pytest

SID = "11111111-1111-1111-1111-111111111111"


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name, sid in (("acme/app", SID), ("acme/other", SID.replace("1", "2"))):
        folder = la.SPECS / name
        write(folder / "listing.json", {"name": name, "status": "ready"})
        write(folder / "service.json", {"name": name, "service_id": sid})
    return tmp_path


def commit():
    for args in (["add", "-A"], ["commit", "-qm", "x"]):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True
        )
    return la.git("rev-parse", "HEAD").strip()


def visibility(name):
    return la.load(la.SPECS / name / "listing.json")["service_options"][
        "default_visibility"
    ]


def test_hide_then_publish(repo):
    assert la.set_visibility(["acme/app"], "unlisted")
    assert visibility("acme/app") == "unlisted"
    assert la.set_visibility(["acme/app"], "unlisted") == []
    assert la.set_visibility(["acme/app"], "public")
    assert visibility("acme/app") == "public"


def test_one_unknown_name_changes_nothing(repo):
    before = (la.SPECS / "acme/app/listing.json").read_text()
    with pytest.raises(la.ActionError, match="acme/nope"):
        la.set_visibility(["acme/app", "acme/nope"], "unlisted")
    assert (la.SPECS / "acme/app/listing.json").read_text() == before


@pytest.mark.parametrize("raw", ["", "a;rm -rf /", "$(id)", "--all"])
def test_bad_names_are_refused(raw):
    with pytest.raises(la.ActionError):
        la.parse_names(raw)


def test_split(repo, tmp_path):
    la.set_visibility(["acme/app"], "unlisted")
    out = tmp_path / "split"
    la.split_by_visibility(la.SPECS, out)
    ids = {
        kind: [la.load(p)["name"] for p in (out / kind).rglob("service.json")]
        for kind in ("public", "unlisted")
    }
    assert ids == {"public": ["acme/other"], "unlisted": ["acme/app"]}


def test_transfer_removes_and_claims(repo):
    subprocess.run(["git", "init", "-q"], check=True)
    before = commit()
    la.remove_for_transfer(["acme/app"], "Acme Inc")
    assert not (la.SPECS / "acme/app").exists()
    assert (la.SPECS / "acme/other").exists()
    assert la.new_claims(before) == [("acme/app", "Acme Inc", SID)]


def test_a_hand_written_claim_cannot_move_another_service(repo):
    subprocess.run(["git", "init", "-q"], check=True)
    before = commit()
    other = "99999999-9999-9999-9999-999999999999"
    la.CLAIMED.write_text(la.CLAIMED_HEADER + f"| acme/app | x | {other} | today |\n")
    with pytest.raises(la.ActionError, match="not this repository"):
        la.new_claims(before)


def test_transfer_without_a_key_moves_nothing(repo, monkeypatch):
    subprocess.run(["git", "init", "-q"], check=True)
    before = commit()
    la.remove_for_transfer(["acme/app"], "acme")
    monkeypatch.delenv("UNITYSVC_ADMIN_API_KEY", raising=False)
    monkeypatch.setattr(la, "admin_transfer", lambda *a, **k: pytest.fail("called"))
    with pytest.raises(la.ActionError, match="usvc admin services transfer"):
        la.transfer(before)


def test_transfer_dry_runs_all_first(repo, monkeypatch):
    subprocess.run(["git", "init", "-q"], check=True)
    before = commit()
    la.remove_for_transfer(["acme/app", "acme/other"], "acme")
    calls = []
    monkeypatch.setenv("UNITYSVC_ADMIN_API_KEY", "test-key")
    monkeypatch.setattr(
        la, "admin_transfer", lambda sid, seller, dry_run: calls.append(dry_run)
    )
    la.transfer(before)
    assert calls == [True, True, False, False]
