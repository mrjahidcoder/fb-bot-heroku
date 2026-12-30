import argparse
import asyncio
import hmac
import json
import secrets
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from fb_core import (
    ACTIONS,
    COOKIES_FILE,
    REACTIONS,
    STORE_LOCK,
    TOKEN_FILE,
    get_c_user,
    get_capture,
    load_state,
    load_store,
    log,
    parse_cookies,
    save_store,
    set_capture,
    setup_env,
)


def prompt_profiles(names, allow_refresh=False):
    print("\nWhich profile do you want to act as?")
    print("  0) Main profile (no switch)")
    for i, n in enumerate(names, 1):
        print(f"  {i}) {n}")
    print("  A) All profiles")
    if names:
        print("  M) All profiles (without Main profile)")
    if allow_refresh:
        print("  R) Refresh profiles from Facebook")
    while True:
        c = input("Choice: ").strip().upper()
        if allow_refresh and c == "R":
            return "REFRESH"
        if c == "A":
            return [None] + list(names)
        if c == "M" and names:
            return list(names)
        if c.isdigit() and 0 <= int(c) <= len(names):
            idx = int(c)
            return [None] if idx == 0 else [names[idx - 1]]
        print("Invalid choice.")


def resolve_targets_before_launch(args, store):
    if args.action == "profiles":
        return None
    if args.ask:
        profiles = store.get("profiles", {})
        if profiles:
            res = prompt_profiles(list(profiles.keys()), allow_refresh=True)
            if res != "REFRESH":
                return res
        return None
    if getattr(args, "as_file", None):
        items = json.loads(Path(args.as_file).read_text(encoding="utf-8"))
        return [None if p == "@main" else p for p in items]
    if args.as_profile:
        return [None if p == "@main" else p for p in args.as_profile]
    return [None]


def _build_jobs(targets, args):
    urls = list(args.url) if getattr(args, "url", None) else None
    if args.action == "publish":
        pub_targets = urls if urls else ["@wall"]
        return [(t, pub_targets, None) for t in targets]
    if urls and args.action in ("post", "comment", "message"):
        urls = urls[:1]
    return [(t, urls, None) for t in targets]


async def _discover_profiles(browser, cookies, fast, store):
    from fb_browser import list_profiles, new_profile_context

    ctx, page = await new_profile_context(browser, cookies, fast, i_user=None)
    found_ids = {}
    try:
        names = await list_profiles(page, fast, id_map=found_ids)
    finally:
        await ctx.close()
    with STORE_LOCK:
        old = store.get("profiles", {})
        store["profiles"] = {n: old.get(n) or found_ids.get(n) for n in names}
        save_store(store)
    return names


async def _run_browser(args, cfg, cookies, fast, state, store, c_user, targets, jobs):
    from playwright.async_api import async_playwright
    from fb_browser import launch_browser, run_parallel_profiles

    async with async_playwright() as p:
        browser = await launch_browser(p, cfg)
        try:
            if args.action == "profiles":
                names = await _discover_profiles(browser, cookies, fast, store)
                print(f"Profiles/Pages you can switch to ({len(names)}):")
                for n in names:
                    pid = store["profiles"].get(n)
                    print(f"  - {n}" + (f" (id {pid})" if pid else ""))
                print('Use:  python fb.py --as "NAME" <command>   or   python fb.py --ask <command>')
                return
            if targets is None:
                names = await _discover_profiles(browser, cookies, fast, store)
                targets = prompt_profiles(names, allow_refresh=False)
                jobs = _build_jobs(targets, args)
            if jobs:
                await run_parallel_profiles(browser, jobs, args, cfg, cookies, state, store, fast)
        finally:
            await browser.close()


def _load_comments_file(path):
    raw = Path(path).read_text(encoding="utf-8").strip()
    if not raw:
        return []
    if raw[0] in "[{":
        data = json.loads(raw)
        if isinstance(data, dict):
            data = data.get("comments", [])
        if isinstance(data, list):
            return [str(x).strip() for x in data if isinstance(x, str) and x.strip()]
        return []
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _prepare_comments_arg(args):
    cfile = getattr(args, "comments_file", None)
    if cfile:
        items = _load_comments_file(cfile)
        if not items:
            sys.exit("Comments file is empty.")
        args.comments = items
    else:
        args.comments = None


def _load_text_file(path):
    return Path(path).read_text(encoding="utf-8").strip()


def _load_plan_file(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        sys.exit("Post plan file must be a JSON array.")
    items = []
    for raw in data:
        if not isinstance(raw, dict):
            continue
        txt = (raw.get("text") or "").strip() or None
        lnk = (raw.get("link") or "").strip() or None
        imgs = [str(Path(p).resolve()) for p in (raw.get("images") or []) if str(p).strip()]
        for img in imgs:
            if not Path(img).is_file():
                sys.exit(f"Image file not found: {img}")
        if txt or lnk or imgs:
            items.append({"text": txt, "link": lnk, "images": imgs})
    if not items:
        sys.exit("Post plan file has no valid posts.")
    return items


def run(args):
    _prepare_comments_arg(args)
    if args.action == "message" and not (args.text or "").strip():
        sys.exit("Text cannot be empty.")
    if args.action == "comment":
        if args.text is not None and not args.text.strip():
            args.text = None
        if not args.text and not args.comments:
            sys.exit("Give comment text or --comments-file PATH.")
    if args.action == "post":
        if args.comment is not None and not args.comment.strip():
            args.comment = None
        if not args.react and not args.comment and not args.comments:
            sys.exit("Give at least --react TYPE and/or --comment TEXT / --comments-file PATH.")
    if args.action == "publish":
        pfile = getattr(args, "plan_file", None)
        args.plan = _load_plan_file(pfile) if pfile else None
        tfile = getattr(args, "texts_file", None)
        if tfile:
            t_items = _load_comments_file(tfile)
            if not t_items:
                sys.exit("Post texts file is empty.")
            args.texts = t_items
        else:
            args.texts = None
        if getattr(args, "text_file", None):
            args.text = _load_text_file(args.text_file)
        if args.text is not None and not args.text.strip():
            args.text = None
        if getattr(args, "link", None) is not None and not args.link.strip():
            args.link = None
        imgs = [str(Path(p).resolve()) for p in (getattr(args, "images", None) or []) if str(p).strip()]
        for img in imgs:
            if not Path(img).is_file():
                sys.exit(f"Image file not found: {img}")
        args.images = imgs
        if not args.plan and not args.text and not args.texts and not getattr(args, "link", None) and not args.images:
            sys.exit("Give at least --text, --texts-file, --plan-file, --link, and/or --image PATH.")
    cfg, cookies, fast = setup_env(args)
    state = load_state()
    c_user = get_c_user(cookies)
    store = load_store(c_user)
    targets = resolve_targets_before_launch(args, store)
    jobs = None
    if targets is not None and args.action != "profiles":
        jobs = _build_jobs(targets, args)
        if not jobs:
            return
    asyncio.run(_run_browser(args, cfg, cookies, fast, state, store, c_user, targets, jobs))


def serve(args):
    from playwright.async_api import async_playwright
    from fb_browser import goto, launch_browser, new_profile_context, run_parallel_profiles

    cfg, cookies, fast = setup_env(args)
    c_user = get_c_user(cookies)
    store = load_store(c_user)
    targets = resolve_targets_before_launch(args, store)
    token = secrets.token_hex(24)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    pw = None
    browser = None
    token_written = False

    try:
        pw = loop.run_until_complete(async_playwright().start())
        browser = loop.run_until_complete(launch_browser(pw, cfg))

        if targets is None:
            names = loop.run_until_complete(_discover_profiles(browser, cookies, fast, store))
            targets = prompt_profiles(names, allow_refresh=False)

        async def _verify_login():
            ctx, page = await new_profile_context(browser, cookies, fast, i_user=None)
            try:
                await goto(page, "https://www.facebook.com/", fast, check_identity=False)
            finally:
                await ctx.close()

        loop.run_until_complete(_verify_login())
        TOKEN_FILE.write_text(token, encoding="utf-8")
        token_written = True
        log("Server ready: login OK. Waiting for commands (Ctrl+C to stop).")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if not hmac.compare_digest(self.headers.get("X-Token", ""), token):
                    return self._reply(403, {"error": "bad token"})
                try:
                    n = int(self.headers.get("Content-Length", 0))
                    if n < 0 or n > 1_000_000:
                        return self._reply(400, {"error": "invalid content length"})
                    d = json.loads(self.rfile.read(n))
                    act = d.get("action")
                    if act not in (*ACTIONS, "profiles"):
                        return self._reply(400, {"error": "bad action"})
                    if d.get("type", "like") not in REACTIONS or d.get("react") not in (None, *REACTIONS):
                        return self._reply(400, {"error": "bad reaction type"})
                    urls = list(d.get("url") or [])
                    if act not in ("check", "profiles", "publish") and not urls:
                        return self._reply(400, {"error": "url required"})
                    text = d.get("text")
                    link = d.get("link")
                    if isinstance(link, str) and not link.strip():
                        link = None
                    raw_images = d.get("images")
                    images = None
                    if raw_images is not None:
                        if not isinstance(raw_images, list):
                            return self._reply(400, {"error": "bad images list"})
                        images = [str(Path(x).resolve()) for x in raw_images if isinstance(x, str) and x.strip()]
                        for img in images:
                            if not Path(img).is_file():
                                return self._reply(400, {"error": f"image not found: {img}"})
                    raw_comments = d.get("comments")
                    comments = None
                    if raw_comments is not None:
                        if not isinstance(raw_comments, list):
                            return self._reply(400, {"error": "bad comments list"})
                        comments = [str(x).strip() for x in raw_comments if isinstance(x, str) and x.strip()]
                        if not comments:
                            comments = None
                    raw_texts = d.get("texts")
                    texts = None
                    if raw_texts is not None:
                        if not isinstance(raw_texts, list):
                            return self._reply(400, {"error": "bad texts list"})
                        texts = [str(x).strip() for x in raw_texts if isinstance(x, str) and x.strip()]
                        if not texts:
                            texts = None
                    raw_plan = d.get("plan")
                    plan = None
                    if raw_plan is not None:
                        if not isinstance(raw_plan, list):
                            return self._reply(400, {"error": "bad plan list"})
                        plan = []
                        for item in raw_plan:
                            if not isinstance(item, dict):
                                continue
                            pt = (item.get("text") or "").strip() or None
                            pl = (item.get("link") or "").strip() or None
                            pi = [str(Path(x).resolve()) for x in (item.get("images") or []) if isinstance(x, str) and x.strip()]
                            for img in pi:
                                if not Path(img).is_file():
                                    return self._reply(400, {"error": f"image not found: {img}"})
                            if pt or pl or pi:
                                plan.append({"text": pt, "link": pl, "images": pi})
                        if not plan:
                            plan = None
                    if act == "message" and (not isinstance(text, str) or not text.strip()):
                        return self._reply(400, {"error": "text required"})
                    if act == "comment" and not comments and (not isinstance(text, str) or not text.strip()):
                        return self._reply(400, {"error": "text or comments required"})
                    if act == "publish":
                        if isinstance(text, str) and not text.strip():
                            text = None
                        if not plan and not text and not texts and not link and not images:
                            return self._reply(400, {"error": "text, texts, plan, link, or images required"})
                    comment = d.get("comment")
                    if isinstance(comment, str) and not comment.strip():
                        comment = None
                    if act == "post" and not d.get("react") and not comment and not comments:
                        return self._reply(400, {"error": "react or comment required"})
                    raw_targets = d.get("targets")
                    if raw_targets is not None:
                        if not isinstance(raw_targets, list) or not raw_targets or not all(
                            isinstance(p, str) and p for p in raw_targets
                        ):
                            return self._reply(400, {"error": "bad targets"})
                        req_targets = [None if p == "@main" else p for p in raw_targets]
                    else:
                        req_targets = targets
                    a = argparse.Namespace(
                        action=act,
                        url=urls,
                        type=d.get("type", "like"),
                        text=text,
                        texts=texts,
                        plan=plan,
                        link=link,
                        images=images or [],
                        react=d.get("react"),
                        comment=comment,
                        comments=comments,
                    )
                except Exception as e:
                    return self._reply(400, {"error": str(e)})
                set_capture([])
                try:
                    if a.action == "profiles":
                        names = loop.run_until_complete(_discover_profiles(browser, cookies, fast, store))
                        log(f"Profiles/Pages you can switch to ({len(names)}):")
                        for name in names:
                            pid = store["profiles"].get(name)
                            log(f"  - {name}" + (f" (id {pid})" if pid else ""))
                    else:
                        st = load_state()
                        jobs = _build_jobs(req_targets, a)
                        if jobs:
                            loop.run_until_complete(
                                run_parallel_profiles(browser, jobs, a, cfg, cookies, st, store, fast)
                            )
                except SystemExit as e:
                    log(f"ERROR: {e}")
                except Exception as e:
                    log(f"ERROR: {type(e).__name__}: {str(e)[:200]}")
                out = get_capture() or []
                set_capture(None)
                self._reply(200, {"log": out})

        srv = HTTPServer(("127.0.0.1", args.port), Handler)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
    finally:
        if token_written:
            try:
                TOKEN_FILE.unlink()
            except OSError:
                pass
        if browser is not None:
            loop.run_until_complete(browser.close())
        if pw is not None:
            loop.run_until_complete(pw.stop())
        loop.close()


def _resolve_client_targets(args):
    if args.action == "profiles":
        return None
    if getattr(args, "as_file", None):
        items = json.loads(Path(args.as_file).read_text(encoding="utf-8"))
        return [str(p) for p in items]
    if getattr(args, "as_profile", None):
        return list(args.as_profile)
    if getattr(args, "ask", False):
        if COOKIES_FILE.exists():
            store = load_store(get_c_user(parse_cookies(COOKIES_FILE)))
            names = list(store.get("profiles", {}).keys())
            if names:
                chosen = prompt_profiles(names, allow_refresh=False)
                return ["@main" if p is None else p for p in chosen]
        sys.exit("No cached profiles found for --ask with --server. Run:  python fb.py --server profiles")
    return None


def client(args):
    if not TOKEN_FILE.exists():
        sys.exit("Server is not running. Start it first:  python fb.py serve")
    _prepare_comments_arg(args)
    text = getattr(args, "text", None)
    if getattr(args, "text_file", None):
        text = _load_text_file(args.text_file)
    texts = _load_comments_file(args.texts_file) if getattr(args, "texts_file", None) else None
    plan = _load_plan_file(args.plan_file) if getattr(args, "plan_file", None) else None
    imgs = [str(Path(p).resolve()) for p in (getattr(args, "images", None) or []) if str(p).strip()]
    payload = {
        "action": args.action,
        "url": getattr(args, "url", None),
        "type": getattr(args, "type", "like"),
        "text": text,
        "texts": texts,
        "plan": plan,
        "link": getattr(args, "link", None),
        "images": imgs or None,
        "react": getattr(args, "react", None),
        "comment": getattr(args, "comment", None),
        "comments": getattr(args, "comments", None),
    }
    req_targets = _resolve_client_targets(args)
    if req_targets is not None:
        payload["targets"] = req_targets
    req = urllib.request.Request(
        f"http://127.0.0.1:{args.port}/",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"X-Token": TOKEN_FILE.read_text(encoding="utf-8").strip(), "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            for line in json.load(r)["log"]:
                print(line)
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8", errors="replace")).get("error", str(e))
        except Exception:
            err = str(e)
        sys.exit(f"Server error ({e.code}): {err}")
    except OSError as e:
        sys.exit(f"Could not reach the server on port {args.port}: {e}")


def main():
    ap = argparse.ArgumentParser(description="Single-account Facebook automation")
    ap.add_argument("--fast", action="store_true",
                    help="fast mode: headless, short delays, no images (put BEFORE the command)")
    ap.add_argument("--server", action="store_true",
                    help="send the command to a running `serve` instance (put BEFORE the command)")
    ap.add_argument("--ask", action="store_true",
                    help="list your profiles/Pages and ask which one to act as (put BEFORE the command)")
    ap.add_argument("--as", dest="as_profile", metavar="NAME", action="append",
                    help="act as this profile/Page name; repeat for several, "
                         "'@main' = main profile (put BEFORE the command)")
    ap.add_argument("--as-file", dest="as_file", metavar="PATH",
                    help="JSON file listing profile/Page names to act as (put BEFORE the command)")
    ap.add_argument("--show", action="store_true",
                    help="show the browser window (default is headless, see config.json)")
    ap.add_argument("--no-anti-spam", action="store_true",
                    help="post exact comment text without adding random emojis/variation")
    ap.add_argument("--port", type=int, default=8765)
    sub = ap.add_subparsers(dest="action", required=True)

    sub.add_parser("profiles", help="List the profiles/Pages you can act as")
    sub.add_parser("serve", help="Keep one headless browser open and accept commands on 127.0.0.1")
    sub.add_parser("check", help="Check that the cookies log you in")

    r = sub.add_parser("react", help="React to posts")
    r.add_argument("url", nargs="+")
    r.add_argument("--type", choices=list(REACTIONS), default="like")

    c = sub.add_parser("comment", help="Comment on a post")
    c.add_argument("url", nargs=1)
    c.add_argument("text", nargs="?")
    c.add_argument("--comments-file", dest="comments_file", metavar="PATH",
                   help="JSON array or line-separated file of comments (1 per profile)")

    j = sub.add_parser("join", help="Join groups")
    j.add_argument("url", nargs="+")

    a = sub.add_parser("add", help="Send friend requests")
    a.add_argument("url", nargs="+")

    p_ = sub.add_parser("post", help="One URL: react and/or comment in a single page load")
    p_.add_argument("url", nargs=1)
    p_.add_argument("--react", choices=list(REACTIONS), help="reaction type")
    p_.add_argument("--comment", help="comment text")
    p_.add_argument("--comments-file", dest="comments_file", metavar="PATH",
                    help="JSON array or line-separated file of comments (1 per profile)")

    m = sub.add_parser("message", help="Send a message")
    m.add_argument("url", nargs=1)
    m.add_argument("text")

    pub = sub.add_parser("publish", help="Publish a post (text/link/images) to your wall/Page or joined groups")
    pub.add_argument("url", nargs="*", help="Group URL(s); omit to post to each selected profile/Page wall")
    pub.add_argument("--text", help="Post caption/text")
    pub.add_argument("--text-file", dest="text_file", metavar="PATH", help="Read post text from a UTF-8 file")
    pub.add_argument("--texts-file", dest="texts_file", metavar="PATH",
                     help="JSON array or line-separated file of status texts (1 unique status per post)")
    pub.add_argument("--plan-file", dest="plan_file", metavar="PATH",
                     help="JSON array of per-post objects ({text, link, images}) for paired text+photo publishing")
    pub.add_argument("--link", help="Optional URL to include in the post (auto link preview)")
    pub.add_argument("--image", dest="images", metavar="PATH", action="append",
                     help="Image file path to attach (repeat for multiple photos)")

    args = ap.parse_args()
    if args.action == "serve":
        serve(args)
    elif args.server:
        client(args)
    else:
        run(args)


if __name__ == "__main__":
    main()