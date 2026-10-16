#!/usr/bin/env python3
"""Bulk verify/delete CyberArk accounts from input.txt.

Reads input.txt, writes ids.txt. Uses parent config.ini + token.
Exact address match only. Action loop uses a frozen ID list, not a re-search.

Input lines (blank / # ignored):
  hostname
  Safe<TAB>address<TAB>username
  Safe|address|username
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from cyberark_fuzzy.api import APIError, CyberArkAPI
from cyberark_fuzzy.auth import AuthManager
from cyberark_fuzzy.config import load_config

INPUT_FILE = HERE / "input.txt"
IDS_FILE = HERE / "ids.txt"
ID_RE = re.compile(r"^\d+_\d+$")
SPLIT_RE = re.compile(r"[\t|]+|\s{2,}")


@dataclass(frozen=True)
class Target:
    """One delete/verify target. safe/username None = host-wide match."""

    address: str
    safe: str | None = None
    username: str | None = None

    @property
    def label(self) -> str:
        if self.safe is None:
            return self.address
        return f"{self.safe} | {self.address} | {self.username}"


def die(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def epoch_to_date(value) -> str:
    if value in (None, "", 0, "0", "null"):
        return "n/a"
    try:
        return datetime.fromtimestamp(int(value)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return str(value)


def parse_line(line: str) -> Target:
    parts = [p.strip() for p in SPLIT_RE.split(line) if p.strip()]
    if len(parts) == 1:
        return Target(address=parts[0])
    if len(parts) == 3:
        return Target(safe=parts[0], address=parts[1], username=parts[2])
    die(f"bad line (want host OR Safe/address/username): {line!r}")


def read_targets(path: Path) -> list[Target]:
    if not path.exists():
        die(f"missing {path} (host per line, or Safe\\taddress\\tusername)")
    targets: list[Target] = []
    seen: set[tuple] = set()
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        t = parse_line(line)
        key = (
            (t.safe or "").lower(),
            t.address.lower(),
            (t.username or "").lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        targets.append(t)
    if not targets:
        die(f"no targets in {path}")
    return targets


def write_ids(path: Path, ids: list[str]) -> None:
    path.write_text("\n".join(ids) + ("\n" if ids else ""))


def address_matches_host(address: str, host: str) -> bool:
    """equal, or one is the other plus a DNS suffix. Not a substring match."""
    a = address.strip().lower().rstrip(".")
    h = host.strip().lower().rstrip(".")
    if not a or not h:
        return False
    return a == h or a.startswith(h + ".") or h.startswith(a + ".")


def search_term_for(target: Target) -> str:
    """Prefer short hostname so CyberArk search still hits FQDN addresses."""
    host = target.address.strip().rstrip(".")
    return host.split(".", 1)[0]


def exact_ids_for_target(api: CyberArkAPI, target: Target) -> list[str]:
    results = api.search_accounts(search_term_for(target), limit=100)
    ids: list[str] = []
    for acc in results:
        address = str(acc.get("address") or "")
        if not address_matches_host(address, target.address):
            continue
        if target.username is not None:
            if (acc.get("userName") or "").lower() != target.username.lower():
                continue
        if target.safe is not None:
            if (acc.get("safeName") or "").lower() != target.safe.lower():
                continue
        acc_id = str(acc.get("id") or "")
        if not ID_RE.match(acc_id):
            print(f"  skip invalid id {acc_id!r}")
            continue
        ids.append(acc_id)
        safe = acc.get("safeName") or "?"
        print(f"  id {acc_id}  {safe} | {acc.get('userName') or '?'}@{address}")
    return ids


def preview(api: CyberArkAPI, ids: list[str]) -> None:
    print()
    print("=== account preview ===")
    for acc_id in ids:
        info = api.get_account(acc_id)
        sm = info.get("secretManagement") or {}
        print(f"id:                 {acc_id}")
        print(f"safe:               {info.get('safeName') or 'n/a'}")
        print(f"account name:       {info.get('name') or info.get('userName') or 'n/a'}")
        print(f"username:           {info.get('userName') or 'n/a'}")
        print(f"address:            {info.get('address') or 'n/a'}")
        print(f"date last used:     {epoch_to_date(sm.get('lastModifiedTime'))}  (lastModifiedTime)")
        print(f"date last verified: {epoch_to_date(sm.get('lastVerifiedTime'))}")
        print("---")


def confirm_action(count: int) -> str:
    ans = input(f"Proceed with action on these {count} account(s)? [y/N] ").strip().lower()
    if ans not in ("y", "yes"):
        print("Aborted")
        sys.exit(0)

    choice = input("Action: 1) verify  2) delete\nChoice [1/2]: ").strip().lower()
    if choice in ("1", "verify", "v"):
        return "verify"
    if choice in ("2", "delete", "d"):
        day = datetime.now().strftime("%A").upper()
        print()
        print(
            f"YOU ARE ABOUT TO DELETE {count} ACCOUNTS, "
            f"TYPE THE DAY OF THE WEEK (EG {day}) TO PROCEED..."
        )
        got = input("> ").strip().upper()
        if got != day:
            die(f"day mismatch (wanted {day}), aborting")
        return "delete"
    die("invalid choice")


def run_action(api: CyberArkAPI, action: str, ids: list[str]) -> None:
    print()
    print(f"=== running {action} on {len(ids)} frozen id(s) ===")
    ok = 0
    fail = 0
    for acc_id in ids:
        if not ID_RE.match(acc_id):
            print(f"FAIL {action} {acc_id} (refused: not in id scope format)")
            fail += 1
            continue
        try:
            if action == "verify":
                api.verify_account(acc_id)
            else:
                api.delete_account(acc_id)
            print(f"OK  {action} {acc_id}")
            ok += 1
        except APIError as e:
            print(f"FAIL {action} {acc_id} HTTP {e.status_code}: {e.message}")
            fail += 1
    print()
    print(f"Done: {ok} ok, {fail} failed")


def read_ids(path: Path) -> list[str]:
    if not path.exists():
        die(f"missing {path}")
    ids: list[str] = []
    seen: set[str] = set()
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        acc_id = line.split()[0]
        if not ID_RE.match(acc_id):
            print(f"  skip invalid id {acc_id!r}")
            continue
        if acc_id in seen:
            continue
        seen.add(acc_id)
        ids.append(acc_id)
    if not ids:
        die(f"no ids in {path}")
    return ids


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bulk verify/delete CyberArk accounts")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="resolve IDs, write ids.txt, preview, then exit (no verify/delete)",
    )
    p.add_argument(
        "--from-ids",
        action="store_true",
        help="use existing ids.txt (no search/re-resolve); then preview + action",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()
    config = load_config()
    if not config.username or not config.endpoint:
        die("config.ini missing cyberark.username or cyberark.endpoint")

    print(f"Using {config.username} @ {config.endpoint} (from config.ini)")
    api = CyberArkAPI(config)
    auth = AuthManager(config, api)
    if not auth.check_and_refresh():
        die("authentication failed")

    if args.from_ids:
        frozen = read_ids(IDS_FILE)
        print(f"Loaded {len(frozen)} id(s) from {IDS_FILE} (--from-ids)")
    else:
        targets = read_targets(INPUT_FILE)
        frozen: list[str] = []
        seen: set[str] = set()
        miss = 0
        multi = 0

        for target in targets:
            print(f"Searching: {target.label}")
            try:
                found = exact_ids_for_target(api, target)
            except APIError as e:
                die(f"search failed for {target.label}: {e.message}")
            if not found:
                print(f"  no match for {target.label}")
                miss += 1
                continue
            if target.safe is not None and len(found) > 1:
                print(f"  WARNING: {len(found)} matches for exact Safe/address/user (keeping all)")
                multi += 1
            for acc_id in found:
                if acc_id in seen:
                    continue
                seen.add(acc_id)
                frozen.append(acc_id)

        write_ids(IDS_FILE, frozen)
        print()
        print(
            f"Wrote {len(frozen)} id(s) to {IDS_FILE} "
            f"(no match: {miss}, multi-match targets: {multi})"
        )
    if not frozen:
        die("nothing to do")

    preview(api, frozen)
    if args.dry_run:
        print()
        print("Dry run complete - no verify/delete performed")
        return

    action = confirm_action(len(frozen))
    run_action(api, action, frozen)


if __name__ == "__main__":
    main()
