"""Refresh at most one ready branch. Only trusted main runs this with write access."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from urllib.parse import quote

REPO = "rumman52/Shuddho"
SHA = re.compile(r"[0-9a-f]{40}")


def get(path: str, *options: str):
    return json.loads(subprocess.check_output(
        ["gh", "api", f"repos/{REPO}/{path}", *options], timeout=30,
    ))


def update(number: int, head: str) -> None:
    # GitHub merges the base into the PR. No direct ref write or conflict strategy.
    subprocess.run([
        "gh", "api", f"repos/{REPO}/pulls/{number}/update-branch",
        "--method", "PUT", "-f", f"expected_head_sha={head}", "--silent",
    ], check=True, timeout=30)


def eligible(pr: dict) -> bool:
    return (
        pr["state"] == "open" and pr["draft"] is False
        and pr["base"]["ref"] == "main" and pr["head"]["ref"] != "main"
        and all((pr[side]["repo"] or {}).get("full_name") == REPO for side in ("base", "head"))
    )


def run(main_sha: str) -> None:
    if not SHA.fullmatch(main_sha):
        raise ValueError("Invalid main revision")
    pages = get("pulls?state=open&base=main&sort=created&direction=asc&per_page=100",
                "--paginate", "--slurp")
    for item in (row for page in pages for row in page if eligible(row)):
        number = int(item["number"])
        # GitHub computes mergeability asynchronously, especially after a push.
        for delay in (0, 2, 4, 8):
            if delay:
                time.sleep(delay)
            pr = get(f"pulls/{number}")
            if pr["mergeable"] is not None:
                break
        if not eligible(pr) or pr["mergeable"] is False:
            print(f"Skipping ineligible or conflicting PR #{number}.")
            continue
        head, ref = pr["head"]["sha"], pr["head"]["ref"]
        if (pr["mergeable"] is not True or pr["base"]["sha"] != main_sha
                or head != item["head"]["sha"] or not SHA.fullmatch(head)):
            print(f"PR #{number} changed or is still being evaluated. No update.")
            return
        branch = get(f"branches/{quote(ref, safe='')}")
        if branch["protected"] is not False:
            continue
        if branch["name"] != ref or branch["commit"]["sha"] != head:
            print(f"PR #{number} moved during selection. No update.")
            return
        behind = get(f"compare/{main_sha}...{head}?per_page=1")["behind_by"]
        if type(behind) is not int or behind < 0:
            print("Could not verify the comparison. No update.")
            return
        if behind == 0:
            print(f"PR #{number} already contains main. Leaving later PRs alone.")
            return
        main = get("branches/main")
        if main["protected"] is not True or main["commit"]["sha"] != main_sha:
            print("Main changed or protection is unavailable. No update.")
            return
        update(number, head)
        print(f"Requested a clean update for PR #{number}. Check its new CI run.")
        return
    print("No eligible pull request.")


if __name__ == "__main__":
    run(os.environ["GITHUB_SHA"])
