"""Publish, hide, or hand over the listings of a seller catalog repository.

Used by the reusable workflows ``seller-listing-actions.yml``,
``seller-transfer-services.yml`` and ``seller-upload-production.yml``.
Run from the root of the catalog repository.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SPECS = Path("services/specs")
CLAIMED = Path("CLAIMED.md")
CLAIMED_HEADER = """# Claimed services

Services handed over to their own sellers. Their specs no longer live here.

| Service | Seller | Service ID | Date |
| --- | --- | --- | --- |
"""
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:+/-]*")
SELLER = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._@+-]*")
ADMIN_API_URL = "https://admin.unitysvc.com/v1"


class ActionError(Exception):
    pass


def load(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    return tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)


def listing_files(folder: Path) -> list[Path]:
    return sorted(
        p for p in folder.glob("listing*") if p.suffix in (".json", ".toml")
    )


def parse_names(raw: str) -> list[str]:
    names = list(dict.fromkeys(n for n in re.split(r"[\s,]+", raw) if n))
    if not names:
        raise ActionError("no service names given")
    bad = [n for n in names if not NAME.fullmatch(n)]
    if bad:
        raise ActionError(f"not a service name: {', '.join(bad)}")
    return names


def find(names: list[str]) -> dict[str, Path]:
    """Map each name to its listing file; refuse the whole run if any is missing."""
    found: dict[str, list[Path]] = {}
    for path in sorted(SPECS.rglob("listing*")):
        if path.suffix in (".json", ".toml"):
            found.setdefault(load(path).get("name"), []).append(path)
    problems = [f"{n}: no listing under {SPECS}" for n in names if n not in found]
    problems += [
        f"{n}: listed {len(found[n])} times" for n in names if len(found.get(n, [])) > 1
    ]
    if problems:
        raise ActionError("; ".join(problems))
    return {n: found[n][0] for n in names}


def set_visibility(names: list[str], visibility: str) -> list[str]:
    changes = {}
    for name, path in find(names).items():
        if path.suffix != ".json":
            raise ActionError(f"{name}: only JSON listings can be edited ({path})")
        data = load(path)
        options = data.get("service_options") or {}
        if options.get("default_visibility") == visibility:
            continue
        data["service_options"] = {**options, "default_visibility": visibility}
        changes[name] = (path, data)
    for path, data in changes.values():
        path.write_text(
            json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return [f"- `{name}`: `{visibility}`" for name in changes]


def remove_for_transfer(names: list[str], seller: str) -> list[str]:
    if not SELLER.fullmatch(seller):
        raise ActionError("a target seller name or ID is required")
    rows, folders = [], []
    today = datetime.date.today().isoformat()
    for name, path in find(names).items():
        folder = path.parent
        if len(listing_files(folder)) > 1:
            raise ActionError(f"{name}: {folder} holds other listings too")
        sidecar = folder / "service.json"
        service_id = load(sidecar).get("service_id") if sidecar.exists() else None
        if not service_id:
            raise ActionError(f"{name}: no service_id, so it was never uploaded")
        rows.append(f"| {name} | {seller} | {service_id} | {today} |")
        folders.append(folder)
    for folder in folders:
        shutil.rmtree(folder)
    text = CLAIMED.read_text(encoding="utf-8") if CLAIMED.exists() else CLAIMED_HEADER
    CLAIMED.write_text(text.rstrip("\n") + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return [f"- `{name}` to seller `{seller}`" for name in names]


def split_by_visibility(data_dir: Path, out: Path) -> None:
    """Copy each service.json into ``out/unlisted`` or ``out/public``.

    A service is unlisted only if a listing beside its sidecar says so;
    everything else is published, as before.
    """
    sidecars = sorted(
        {*data_dir.rglob("service.json"), *data_dir.rglob("*.service.json")}
    )
    for index, sidecar in enumerate(sidecars):
        unlisted = sidecar.name == "service.json" and any(
            (load(p).get("service_options") or {}).get("default_visibility") == "unlisted"
            for p in listing_files(sidecar.parent)
        )
        target = out / ("unlisted" if unlisted else "public") / str(index)
        target.mkdir(parents=True)
        shutil.copy(sidecar, target / sidecar.name)


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


def claimed_rows(text: str) -> list[tuple[str, str, str]]:
    rows = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 4 and re.fullmatch(r"[0-9a-f-]{36}", cells[2]):
            rows.append((cells[0], cells[1], cells[2]))
    return rows


def new_claims(before: str) -> list[tuple[str, str, str]]:
    """Rows added to CLAIMED.md since ``before``.

    Each must name a service this repository held at ``before`` and no longer
    holds, so that editing CLAIMED.md cannot move some other seller's service.
    """
    try:
        old = git("show", f"{before}:{CLAIMED}")
    except subprocess.CalledProcessError:
        old = ""
    current = CLAIMED.read_text(encoding="utf-8")
    added = [r for r in claimed_rows(current) if r not in claimed_rows(old)]
    for name, _, service_id in added:
        try:
            held = git("grep", "-l", service_id, before, "--", str(SPECS)).split()
        except subprocess.CalledProcessError:
            held = []
        folders = [Path(h.split(":", 1)[1]).parent for h in held]
        names = [
            json.loads(git("show", f"{before}:{folder}/listing.json")).get("name")
            for folder in folders
        ]
        if names != [name]:
            raise ActionError(f"{name}: {service_id} was not this repository's service")
        if folders[0].exists():
            raise ActionError(f"{name}: its specs are still in {folders[0]}")
    return added


def admin_transfer(service_id: str, seller: str, dry_run: bool) -> dict:
    base = os.environ.get("UNITYSVC_ADMIN_API_URL") or ADMIN_API_URL
    request = urllib.request.Request(
        f"{base.rstrip('/')}/services/{urllib.parse.quote(service_id)}/transfer",
        data=json.dumps({"target_seller": seller, "dry_run": dry_run}).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['UNITYSVC_ADMIN_API_KEY']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise ActionError(f"{error.code}: {error.read().decode()[:500]}") from None


def transfer(before: str) -> None:
    claims = new_claims(before)
    if not claims:
        print("No new claims.")
        return
    if not os.environ.get("UNITYSVC_ADMIN_API_KEY"):
        commands = "\n".join(
            f"usvc admin services transfer --id {sid} --to '{seller}'"
            for _, seller, sid in claims
        )
        raise ActionError(
            "UNITYSVC_ADMIN_API_KEY is not set; the specs are removed but nothing "
            f"was transferred. Run:\n{commands}"
        )
    # Check every one before moving any.
    for _, seller, service_id in claims:
        admin_transfer(service_id, seller, dry_run=True)
    for name, seller, service_id in claims:
        admin_transfer(service_id, seller, dry_run=False)
        print(f"Transferred {name} to {seller}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="edit the working tree for a PR")
    prepare.add_argument("action", choices=["publish", "hide", "transfer-and-remove"])
    prepare.add_argument("--body", type=Path, required=True)
    split = commands.add_parser("split")
    split.add_argument("data_dir", type=Path)
    split.add_argument("out", type=Path)
    commands.add_parser("transfer").add_argument("before")
    args = parser.parse_args(argv)
    try:
        if args.command == "split":
            split_by_visibility(args.data_dir, args.out)
        elif args.command == "transfer":
            transfer(args.before)
        else:
            names = parse_names(os.environ.get("SERVICES", ""))
            if args.action == "transfer-and-remove":
                lines = remove_for_transfer(names, os.environ.get("SELLER", "").strip())
                note = (
                    "Merging removes these specs and then transfers the services. "
                    "Check that the seller has proved they control each app."
                )
            else:
                visibility = "public" if args.action == "publish" else "unlisted"
                lines = set_visibility(names, visibility)
                note = "The change takes effect when this is merged and uploaded."
            if not lines:
                raise ActionError("nothing to change")
            args.body.write_text("\n".join([note, "", *lines, ""]), encoding="utf-8")
    except ActionError as error:
        print(f"::error::{error}" if os.environ.get("CI") else error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
