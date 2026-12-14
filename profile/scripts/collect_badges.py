"""Collect open-source contributor badges posted on my merged PRs into README.md.

Projects such as Kestra comment a shields.io badge snippet on a contributor's
merged PR ("Claim your Contributor Badge"). This script finds those comments,
keeps every badge in profile/badges.json (so a deleted comment never removes a
badge), and rewrites the block between the BADGES markers in README.md. It
also refreshes per-org merged-PR counts wrapped in MERGED:<org> markers.

Only comments by the project's own people or bots are trusted, and only
https://img.shields.io images with https links are accepted, so a stranger
commenting on a PR cannot inject content into the profile.

Usage: GITHUB_TOKEN=... python profile/scripts/collect_badges.py [--full]
--full rescans every merged PR; otherwise only PRs updated in the last WINDOW_DAYS
(posting a badge comment bumps the PR's updated time, so new badges fall in it).
"""

import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

USER = os.environ.get("BADGE_USER", "Blacksujit")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
README = os.path.join(ROOT, "README.md")
STATE = os.path.join(ROOT, "profile", "badges.json")
START, END = "<!-- BADGES:START -->", "<!-- BADGES:END -->"
COUNT_RE = re.compile(r"<!-- MERGED:([\w.-]+) -->\d*<!-- /MERGED -->")
BADGE_RE = re.compile(
    r"\[!\[([^\]]*)\]\((https://img\.shields\.io/[^)\s]+)\)\]\((https://[^)\s]+)\)"
)
MILESTONE_RE = re.compile(r"/badge/(\d+)%20PRs?%20MERGED", re.I)
TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
# Staff whose org membership is private show up as association NONE. Add a
# login here after checking a skipped badge in the run log is genuine.
TRUSTED_USERS = {"coding-with-adam"}
WINDOW_DAYS = 7


def api(path, params=None):
    url = "https://api.github.com" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "profile-badge-collector",
    })
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            # search API: 30 requests/min; back off on rate limits and 5xx
            if err.code in (403, 429) or err.code >= 500:
                if attempt < 3:
                    time.sleep(20 * (attempt + 1))
                    continue
            raise RuntimeError(f"GitHub API {err.code} for {url}: {err.read()[:300]!r}") from err
    raise AssertionError("unreachable")


def search_prs(query):
    """Search caps at 1000 results; enough for a contributor's merged PRs."""
    items, page = [], 1
    while True:
        data = api("/search/issues", {"q": query, "per_page": 100, "page": page})
        items += data["items"]
        if len(data["items"]) < 100 or len(items) >= 1000:
            return items
        page += 1


def is_trusted(comment):
    user = comment.get("user") or {}
    if user.get("login", "").lower() == USER.lower():
        return False
    return (user.get("type") == "Bot"
            or user.get("login", "").lower() in TRUSTED_USERS
            or comment.get("author_association") in TRUSTED)


def badges_in(comment):
    body = comment.get("body") or ""
    if "badge" not in body.lower():
        return []
    return [
        {"alt": alt, "image": img, "link": link}
        for alt, img, link in BADGE_RE.findall(body)
    ]


def org_name(owner, cache={}):
    if owner not in cache:
        try:
            cache[owner] = api(f"/users/{owner}").get("name") or owner
        except RuntimeError:
            cache[owner] = owner
    return cache[owner]


def sort_key(badge):
    milestone = MILESTONE_RE.search(badge["image"])
    # milestones first, biggest first; then per-repo badges oldest first
    return (0, -int(milestone.group(1)), "") if milestone else (1, 0, badge["found_at"])


def render(badges):
    by_org = {}
    for badge in badges:
        by_org.setdefault(badge["org"], []).append(badge)
    blocks = []
    for org in sorted(by_org, key=lambda o: org_name(o).lower()):
        items = sorted(by_org[org], key=sort_key)
        milestones = [b for b in items if MILESTONE_RE.search(b["image"])]
        others = [b for b in items if not MILESTONE_RE.search(b["image"])]
        lines = [f"**{org_name(org)} contributor badges**", ""]
        for group in (milestones, others):
            if group:
                lines += [f"[![{b['alt']}]({b['image']})]({b['link']})" for b in group]
                lines.append("")
        blocks.append("\n".join(lines).rstrip())
    return "\n\n".join(blocks)


def main():
    full = "--full" in sys.argv
    state = {"badges": []}
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as fh:
            state = json.load(fh)

    query = f"author:{USER} is:pr is:merged"
    if not full:
        since = dt.date.today() - dt.timedelta(days=WINDOW_DAYS)
        query += f" updated:>={since.isoformat()}"

    known = {b["image"] for b in state["badges"]}
    prs = search_prs(query)
    print(f"scanning {len(prs)} merged PRs ({query})")
    for pr in prs:
        repo = pr["repository_url"].split("/repos/", 1)[1]
        page = 1
        while True:
            comments = api(f"/repos/{repo}/issues/{pr['number']}/comments",
                           {"per_page": 100, "page": page})
            for comment in comments:
                if not is_trusted(comment):
                    if badges_in(comment):
                        print(f"::warning::skipped badge from untrusted "
                              f"{comment['user']['login']}: {comment['html_url']}")
                    continue
                for badge in badges_in(comment):
                    if badge["image"] in known:
                        continue
                    known.add(badge["image"])
                    badge.update(org=repo.split("/")[0], source=comment["html_url"],
                                 found_at=comment["created_at"])
                    state["badges"].append(badge)
                    print(f"new badge from {comment['html_url']}")
            if len(comments) < 100:
                break
            page += 1

    with open(README, encoding="utf-8") as fh:
        readme = fh.read()
    if START not in readme or END not in readme:
        sys.exit(f"README.md needs the markers {START} and {END}; add them where badges belong.")
    head, rest = readme.split(START, 1)
    _, tail = rest.split(END, 1)
    new = f"{head}{START}\n{render(state['badges'])}\n{END}{tail}"

    def count(match):
        org = match.group(1)
        total = api("/search/issues", {"q": f"org:{org} author:{USER} is:pr is:merged",
                                       "per_page": 1})["total_count"]
        return f"<!-- MERGED:{org} -->{total}<!-- /MERGED -->"
    new = COUNT_RE.sub(count, new)

    if new != readme:
        with open(README, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(new)
        print("README.md updated")
    state["badges"].sort(key=lambda b: (b["org"], b["found_at"]))
    with open(STATE, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")


if __name__ == "__main__":
    main()
