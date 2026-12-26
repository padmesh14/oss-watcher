#!/usr/bin/env python3
"""
oss_issue_watcher.py - get alerted the moment a fresh, unclaimed GitHub issue
appears, tap CONFIRM on your phone, and the "I'll take this" comment is posted.

Flow:  new issue -> Telegram alert with [Claim] [Skip] buttons -> you tap Claim
       -> the script re-checks the issue is still free -> posts your comment.

  python oss_issue_watcher.py telegram-id                    # one-time setup helper
  python oss_issue_watcher.py watch --keywords python docs   # poll + alert + handle taps
  python oss_issue_watcher.py list  --check-prs              # what is free right now
  python oss_issue_watcher.py claim openvinotoolkit/openvino 41568   # claim from terminal
  python oss_issue_watcher.py status                         # your open claims

Standard library only (Python 3.9+).
Environment:
  GITHUB_TOKEN        required for claiming (classic PAT public_repo, or fine-grained Issues: write)
  TELEGRAM_BOT_TOKEN  from @BotFather          } enables the tap-to-confirm buttons
  TELEGRAM_CHAT_ID    from `telegram-id`       }
  NTFY_TOPIC / WEBHOOK_URL   optional notify-only channels (no buttons)
"""
import argparse
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.github.com"
DEFAULT_REPOS = [
    "openvinotoolkit/openvino",
    "openvinotoolkit/openvino.genai",
    "openvinotoolkit/nncf",
    "openvinotoolkit/model_server",
    "openvinotoolkit/openvino_tokenizers",
]
DEFAULT_EXCLUDE = ["[aw]", "CI Failure Doctor"]  # bot-generated issues
STATE_FILE = Path(os.environ.get("WATCHER_STATE", "~/.oss_issue_watcher.json")).expanduser()
DEFAULT_MESSAGE = os.environ.get(
    "CLAIM_MESSAGE",
    "Hi! I'd like to work on this issue. I'll open a PR soon and "
    "post here if I get blocked.",
)
CLAIM_RE = re.compile(
    r"work(ing)? on (this|it)|(take|pick|grab) (this|it|up)|assign(ed)? (this )?(to )?me"
    r"|i['’]?ll (fix|take|try|handle)|can i (work|take|try)",
    re.I,
)
MAINTAINER_ROLES = {"OWNER", "MEMBER", "COLLABORATOR"}


class GitHubError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"GitHub API error {code}: {msg}")


class RateLimited(Exception):
    def __init__(self, reset):
        super().__init__("rate limited")
        self.reset = reset


# ---------------------------------------------------------------- HTTP helpers
def gh(method, path, token=None, body=None, etag=None, params=None):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "oss-issue-watcher",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if etag:
        headers["If-None-Match"] = etag
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode() or "null"), r.headers
    except urllib.error.HTTPError as e:
        if e.code == 304:  # not modified; does not cost rate limit
            return 304, None, e.headers
        if e.code in (403, 429) and e.headers.get("X-RateLimit-Remaining") == "0":
            raise RateLimited(int(e.headers.get("X-RateLimit-Reset", "0")))
        raise GitHubError(e.code, e.read().decode(errors="replace")[:300])


def post(url, data, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:  # alerts must never crash the watcher
        print(f"  (alert delivery failed: {e})")


def tg(method, payload, timeout=30):
    bot = os.environ["TELEGRAM_BOT_TOKEN"]
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot}/{method}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def tg_conf():
    bot, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    return (bot, int(chat)) if bot and chat else (None, None)


# ---------------------------------------------------------------------- state
def load_state():
    try:
        st = json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        st = {}
    for k, default in (("seen", {}), ("etags", {}), ("claims", []), ("tg_offset", 0)):
        st.setdefault(k, default)
    return st


def save_state(st):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(STATE_FILE)


# -------------------------------------------------------------------- filters
def is_candidate(issue, args):
    if "pull_request" in issue:
        return False
    if issue.get("assignees") or issue.get("assignee"):
        return False
    if issue.get("comments", 0) > args.max_comments:
        return False
    title = issue["title"].lower()
    if any(x.lower() in title for x in args.exclude):
        return False
    if args.keywords:
        hay = " ".join([
            title,
            " ".join(l["name"] for l in issue.get("labels", [])),
            (issue.get("body") or "")[:1500],
        ]).lower()
        if not any(k.lower() in hay for k in args.keywords):
            return False
    return True


def fetch_issues(repo, token, etag=None, page=1, per_page=50):
    params = {"state": "open", "assignee": "none", "sort": "created",
              "direction": "desc", "per_page": per_page, "page": page}
    status, data, headers = gh("GET", f"/repos/{repo}/issues", token, etag=etag, params=params)
    return status, data, headers.get("ETag")


def open_prs_referencing(repo, number, token):
    """Open PRs that mention this issue (via the issue timeline)."""
    _, events, _ = gh("GET", f"/repos/{repo}/issues/{number}/timeline", token,
                      params={"per_page": 100})
    found = set()
    for ev in events or []:
        if ev.get("event") == "cross-referenced":
            src = (ev.get("source") or {}).get("issue") or {}
            if "pull_request" in src and src.get("state") == "open":
                found.add(src["number"])
    return sorted(found)


# ------------------------------------------------------------- claim machinery
def check_claim(repo, num, token):
    """Fresh look at an issue right before commenting. Returns (issue, problems)."""
    _, issue, _ = gh("GET", f"/repos/{repo}/issues/{num}", token)
    problems = []
    if "pull_request" in issue:
        problems.append("this is a pull request, not an issue")
    if issue["state"] != "open":
        problems.append("the issue is closed")
    if issue.get("assignees"):
        problems.append("already assigned to " + ", ".join(a["login"] for a in issue["assignees"]))
    _, comments, _ = gh("GET", f"/repos/{repo}/issues/{num}/comments", token,
                        params={"per_page": 100})
    for c in comments or []:
        if CLAIM_RE.search(c["body"] or ""):
            problems.append(f"{c['user']['login']} already commented like a claim: "
                            f"\"{c['body'][:100].strip()}\"")
    prs = open_prs_referencing(repo, num, token)
    if prs:
        problems.append("open PR(s) mention it: " + ", ".join(f"#{p}" for p in prs))
    return issue, problems


def post_claim(repo, num, token, issue, message, st):
    gh("POST", f"/repos/{repo}/issues/{num}/comments", token, body={"body": message})
    st["claims"].append({"repo": repo, "number": num, "title": issue["title"],
                         "url": issue["html_url"],
                         "claimed_at": datetime.now(timezone.utc).isoformat()})
    save_state(st)


# --------------------------------------------------------------------- alerts
def describe(repo, issue, token):
    assoc = issue.get("author_association", "NONE")
    who = f"@{issue['user']['login']} ({assoc.lower().replace('_', ' ')})"
    notes = []
    try:
        prs = open_prs_referencing(repo, issue["number"], token) if token else []
    except (GitHubError, RateLimited, urllib.error.URLError):
        prs = []
    if prs:
        verdict = "LIKELY TAKEN - open PR: " + ", ".join(f"#{p}" for p in prs)
    elif issue.get("assignees"):
        verdict = "TAKEN - already assigned"
    else:
        verdict = "FREE - unassigned, " + (
            "no comments" if issue.get("comments", 0) == 0 else f"{issue['comments']} comment(s)")
    if assoc in MAINTAINER_ROLES:
        notes.append("Filed by a maintainer: may be tracked internally or fixed by them.")
    body = " ".join((issue.get("body") or "").split())[:350]
    lines = [f"New issue: {repo}#{issue['number']}", issue["title"],
             f"Opened by {who}", f"Verdict: {verdict}"] + notes
    if body:
        lines.append(f"\n{body}{'...' if len(issue.get('body') or '') > 350 else ''}")
    lines.append(f"\n{issue['html_url']}")
    return "\n".join(lines), not prs and not issue.get("assignees")


def notify(repo, issue, token=None):
    text, claimable = describe(repo, issue, token)
    print("\n" + text)
    if os.environ.get("NTFY_TOPIC"):
        post(f"https://ntfy.sh/{os.environ['NTFY_TOPIC']}", text.encode(),
             {"Title": f"New issue {repo}#{issue['number']}", "Click": issue["html_url"]})
    if os.environ.get("WEBHOOK_URL"):
        post(os.environ["WEBHOOK_URL"], json.dumps({"text": text, "content": text}).encode(),
             {"Content-Type": "application/json"})
    bot, chat = tg_conf()
    if bot:
        key = f"{repo}|{issue['number']}"
        buttons = [[{"text": "✅ Claim it", "callback_data": f"c|{key}"},
                    {"text": "Skip", "callback_data": f"s|{key}"}]] if claimable else \
                  [[{"text": "Claim anyway", "callback_data": f"f|{key}"},
                    {"text": "Skip", "callback_data": f"s|{key}"}]]
        try:
            tg("sendMessage", {"chat_id": chat, "text": text,
                               "reply_markup": {"inline_keyboard": buttons}})
        except Exception as e:
            print(f"  (telegram send failed: {e})")


# ------------------------------------------------------- telegram button taps
def handle_callback(cb, st, token, message):
    action, repo, num = cb["data"].split("|")
    num = int(num)
    chat, mid = cb["message"]["chat"]["id"], cb["message"]["message_id"]

    def edit(text, keyboard=None):
        payload = {"chat_id": chat, "message_id": mid, "text": text}
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        try:
            tg("editMessageText", payload)
        except Exception:
            pass

    tg("answerCallbackQuery", {"callback_query_id": cb["id"]})
    if action == "s":
        edit(f"Skipped {repo}#{num}")
        return
    if not token:
        edit("GITHUB_TOKEN is not set on the machine running the watcher, so I can't comment.")
        return
    issue, problems = check_claim(repo, num, token)
    if problems and action != "f":
        edit(f"⚠️ {repo}#{num} has changed since the alert:\n- " + "\n- ".join(problems)
             + f"\n{issue['html_url']}",
             [[{"text": "Claim anyway", "callback_data": f"f|{repo}|{num}"},
               {"text": "Cancel", "callback_data": f"s|{repo}|{num}"}]])
        return
    post_claim(repo, num, token, issue, message, st)
    edit(f"✅ Claimed {repo}#{num} - comment posted.\n"
         f"Next: fork, branch fix/issue-{num}, reproduce it, write a failing test first.\n"
         f"{issue['html_url']}")


def poll_telegram(st, token, message, wait):
    bot, chat = tg_conf()
    if not bot:
        return
    try:
        res = tg("getUpdates", {"offset": st["tg_offset"], "timeout": wait,
                                "allowed_updates": ["callback_query"]}, timeout=wait + 15)
    except Exception as e:
        print(f"(telegram poll failed: {e})")
        time.sleep(5)
        return
    for upd in res.get("result", []):
        st["tg_offset"] = upd["update_id"] + 1
        cb = upd.get("callback_query")
        if not cb or (cb.get("message") or {}).get("chat", {}).get("id") != chat:
            continue  # ignore taps from anyone but you
        try:
            handle_callback(cb, st, token, message)
        except RateLimited:
            print("Rate limited while handling a tap; tap again later.")
        except Exception as e:
            print(f"(tap handling failed: {e})")
            try:
                tg("answerCallbackQuery", {"callback_query_id": cb["id"], "text": f"Error: {e}"[:190]})
            except Exception:
                pass
    save_state(st)


# ------------------------------------------------------------------- commands
def scan_once(args, st, token):
    """One pass over all repos. Returns a timestamp to retry at if rate limited."""
    for repo in args.repos:
        try:
            status, data, etag = fetch_issues(repo, token, st["etags"].get(repo))
        except RateLimited as e:
            print(f"Rate limited; pausing scans until {datetime.fromtimestamp(e.reset):%H:%M:%S}.")
            return e.reset + 5
        except (GitHubError, urllib.error.URLError) as e:
            print(f"[{repo}] {e}")
            continue
        if status == 304:
            continue
        if etag:
            st["etags"][repo] = etag
        issues = [i for i in data if "pull_request" not in i]
        seen = set(st["seen"].get(repo, []))
        first_run = repo not in st["seen"]
        fresh = [i for i in issues if i["number"] not in seen]
        if first_run and not args.notify_existing:
            print(f"[{repo}] baseline saved ({len(issues)} existing issues). "
                  "Alerts start with the next new issue.")
            fresh = []
        for i in sorted(fresh, key=lambda x: x["number"]):
            if is_candidate(i, args):
                notify(repo, i, token)
        st["seen"][repo] = sorted(seen | {i["number"] for i in issues})[-2000:]
        save_state(st)
    return None


def cmd_watch(args):
    token = os.environ.get("GITHUB_TOKEN")
    bot, _ = tg_conf()
    if not token:
        print("WARNING: no GITHUB_TOKEN. Scans are limited to 60 requests/hour and the "
              "Claim button cannot post comments.")
        args.interval = max(args.interval, 300)
    if not bot:
        print("Telegram not configured: alerts will print only (no tap-to-confirm buttons).")
    st = load_state()
    print(f"Watching {len(args.repos)} repos every {args.interval}s. Ctrl+C to stop.")
    next_scan = 0.0
    while True:
        if time.time() >= next_scan:
            retry_at = scan_once(args, st, token)
            next_scan = retry_at or time.time() + args.interval + random.uniform(0, 10)
        if args.once:
            poll_telegram(st, token, args.message, 0)  # handle taps made since last run
            return
        remaining = max(next_scan - time.time(), 1)
        if bot:
            poll_telegram(st, token, args.message, int(min(remaining, 25)))
        else:
            time.sleep(min(remaining, 60))


def cmd_list(args):
    token = os.environ.get("GITHUB_TOKEN")
    now = datetime.now(timezone.utc)
    for repo in args.repos:
        rows = []
        for page in range(1, args.pages + 1):
            _, data, _ = fetch_issues(repo, token, page=page, per_page=100)
            if not data:
                break
            rows += [i for i in data if is_candidate(i, args)]
            if len(rows) >= args.limit * 3:
                break
        print(f"\n=== {repo} ===")
        shown = 0
        for i in rows:
            if shown >= args.limit:
                break
            prs = open_prs_referencing(repo, i["number"], token) if args.check_prs else []
            if prs and not args.show_with_pr:
                continue
            age = (now - datetime.fromisoformat(i["created_at"].replace("Z", "+00:00"))).days
            labels = ",".join(l["name"] for l in i["labels"])
            flag = f"  [PR open: {', '.join('#%d' % p for p in prs)}]" if prs else ""
            print(f"#{i['number']:<6} {age:>3}d  by @{i['user']['login']:<18} {i['title'][:80]}{flag}")
            if labels:
                print(f"        labels: {labels}")
            print(f"        {i['html_url']}")
            shown += 1
        if shown == 0:
            print("(nothing free matching your filters)")


def cmd_claim(args):
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        sys.exit("claim needs GITHUB_TOKEN (classic PAT with public_repo, or fine-grained "
                 "with Issues: read/write).")
    repo, num = args.repo, args.number
    issue, problems = check_claim(repo, num, token)
    print(f"\n{repo}#{num}: {issue['title']}\n{issue['html_url']}")
    if problems:
        print("\nWarnings:")
        for p in problems:
            print(f"  - {p}")
        if not args.force:
            sys.exit("\nNot posting. Re-run with --force only if you've read the thread "
                     "and still want to comment.")
    print(f"\nComment to post:\n  {args.message}\n")
    if input("Post this comment? [y/N] ").strip().lower() != "y":
        sys.exit("Cancelled.")
    post_claim(repo, num, token, issue, args.message, load_state())
    print("Posted. Open a PR soon; if you can't finish, say so on the issue.")


def cmd_status(_args):
    claims = load_state()["claims"]
    if not claims:
        print("No claims recorded.")
        return
    now = datetime.now(timezone.utc)
    for c in claims:
        days = (now - datetime.fromisoformat(c["claimed_at"])).days
        warn = "  <-- open a PR or release it" if days >= 7 else ""
        print(f"{c['repo']}#{c['number']}  claimed {days}d ago  {c['title'][:60]}{warn}\n    {c['url']}")


def cmd_telegram_id(_args):
    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        sys.exit("Set TELEGRAM_BOT_TOKEN first (create a bot with @BotFather), "
                 "then send your bot any message and run this again.")
    res = tg("getUpdates", {"timeout": 0})
    chats = {}
    for upd in res.get("result", []):
        m = upd.get("message") or {}
        if m.get("chat"):
            chats[m["chat"]["id"]] = m["chat"].get("first_name") or m["chat"].get("title") or "?"
    if not chats:
        sys.exit("No messages found. Open your bot in Telegram, press Start / send 'hi', retry.")
    for cid, name in chats.items():
        print(f"chat id {cid}  ({name})  ->  export TELEGRAM_CHAT_ID={cid}")


# ------------------------------------------------------------------------ CLI
def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repos", nargs="+", default=DEFAULT_REPOS, help="owner/name ...")
    common.add_argument("--keywords", nargs="*", default=[],
                        help="alert only if any word appears in title/labels/body")
    common.add_argument("--exclude", nargs="*", default=DEFAULT_EXCLUDE,
                        help="skip titles containing these")
    common.add_argument("--max-comments", type=int, default=0)

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("watch", parents=[common], help="poll, alert, and handle Claim taps")
    w.add_argument("--interval", type=int, default=120, help="seconds between scans")
    w.add_argument("--once", action="store_true", help="one scan + handle pending taps, then exit")
    w.add_argument("--notify-existing", action="store_true",
                   help="alert on issues that already exist on the first run")
    w.add_argument("--message", default=DEFAULT_MESSAGE, help="comment text posted on Claim")
    w.set_defaults(fn=cmd_watch)

    l = sub.add_parser("list", parents=[common], help="show free issues right now")
    l.add_argument("--pages", type=int, default=2)
    l.add_argument("--limit", type=int, default=15, help="per repo")
    l.add_argument("--check-prs", action="store_true", help="hide issues that have an open PR")
    l.add_argument("--show-with-pr", action="store_true")
    l.set_defaults(fn=cmd_list)

    c = sub.add_parser("claim", help="comment that you're taking an issue (asks to confirm)")
    c.add_argument("repo")
    c.add_argument("number", type=int)
    c.add_argument("--message", default=DEFAULT_MESSAGE)
    c.add_argument("--force", action="store_true", help="post despite warnings")
    c.set_defaults(fn=cmd_claim)

    s = sub.add_parser("status", help="list your recorded claims")
    s.set_defaults(fn=cmd_status)

    t = sub.add_parser("telegram-id", help="find your Telegram chat id (one-time setup)")
    t.set_defaults(fn=cmd_telegram_id)

    args = p.parse_args()
    try:
        args.fn(args)
    except RateLimited as e:
        when = datetime.fromtimestamp(e.reset).strftime("%H:%M:%S")
        sys.exit(f"GitHub rate limit reached (resets {when}). Set GITHUB_TOKEN for higher limits.")
    except GitHubError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
