import argparse
import asyncio
import base64
import json
import os
import random
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from playwright.async_api import Error as PWError
from playwright.async_api import TimeoutError as PWTimeout

from fb_core import (
    IS_LOW_RAM,
    IdentityRejectedError,
    REACTIONS,
    RateLimitError,
    SHOT_DIR,
    USER_AGENT,
    get_action_retries,
    get_comment_delay,
    get_join_delay,
    get_max_parallel_contexts,
    get_post_delay,
    get_profile_delay,
    increment_state,
    log,
    lookup_profile,
    parse_proxy_config,
    randomize_text,
    set_profile_id,
)

RESOLVED_URLS = {}
_MAX_RESOLVED_URLS = 500

_LOGIN_URL_RE = re.compile(r"/(login(\.php)?|checkpoint)(/|\?|$)", re.I)
_LOGIN_TITLE_RE = re.compile(
    r"(facebook\s*[-–—]\s*log\s*in|log\s*in(to)?\s+facebook|\bcheckpoint\b)",
    re.I,
)
_RATE_LIMIT_RE = re.compile(
    r"(you['’]re temporarily blocked|"
    r"we limit how often you can post|"
    r"you can['’]t (comment|react|use this feature) right now|"
    r"your account has been locked|"
    r"we suspended your account|"
    r"confirm your identity)",
    re.I,
)
_COMMENTS_DISABLED_RE = re.compile(
    r"(turned off commenting|comments are turned off|can['’]t comment on this post|who can comment on this post)",
    re.I,
)
_TRANSIENT_NAV_RE = re.compile(
    r"(ERR_ABORTED|ERR_NAME_NOT_RESOLVED|ERR_CONNECTION|ERR_TIMED_OUT|ERR_NETWORK|ERR_INTERNET|interrupted|Timeout)",
    re.I,
)

REACT_BTN_PRIMARY = re.compile(r"^React with \w+ to .*(post|reel|video|photo)", re.I)
REACT_BTN_FALLBACK = re.compile(r"^Like(,\s*[\d.,KMB]+\s+reactions?)?$", re.I)
DONE_BTN = re.compile(
    r"^(Remove\s+(Like|Love|Care|Haha|Wow|Sad|Angry|reaction)|Unlike|Change\s+\w+\s+reaction)\b",
    re.I,
)
_CUR_REACT_RE = re.compile(r"^(?:Remove|Change)\s+(Like|Love|Care|Haha|Wow|Sad|Angry)\b", re.I)
JOIN_BTN_RE = re.compile(r"^(Join(\s+group)?|Request to join)$", re.I)
JOINED_BTN_RE = re.compile(r"^(Joined|Cancel request|Request sent|Pending)$", re.I)
WALL_COMPOSER_RE = re.compile(r"what['’]s on your mind", re.I)
GROUP_COMPOSER_RE = re.compile(
    r"(write something|start a discussion|create a public post|share something|what['’]s on your mind)",
    re.I,
)
COMPOSER_SUBMIT_RE = re.compile(r"^(Post|Publish)$", re.I)
COMPOSER_NEXT_RE = re.compile(r"^Next$", re.I)
COMPOSER_STEP_RE = re.compile(r"^(Post|Publish|Next)$", re.I)
POST_PENDING_RE = re.compile(
    r"(pending approval|submitted for approval|admin approval|post has been submitted|your post is now published|post published)",
    re.I,
)
COMMENT_BOX_RE = re.compile(
    r"(Write a (public )?comment|Comment as|Add a comment|Write an answer|Leave a comment)",
    re.I,
)
COMMENT_OPEN_RE = re.compile(
    r"^(Leave a comment|Write a comment|Comment(,\s*[\d.,KMB]+\s+comments?)?|Comments|Show comments|Comment on .+)$",
    re.I,
)
SWITCH_RE = re.compile(r"^Switch to (.+)$")


async def wait(page, ms, fast):
    await page.wait_for_timeout(int(ms * 0.25) if fast else ms)


async def shot(page, name):
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    p = SHOT_DIR / f"{datetime.now():%H%M%S}_{name}.png"
    try:
        await page.screenshot(path=str(p))
        log(f"Screenshot: {p}")
    except Exception:
        pass


async def _block_heavy(route):
    if route.request.resource_type in ("image", "media", "font"):
        await route.abort()
    else:
        await route.continue_()


async def _block_media_fonts(route):
    if route.request.resource_type in ("media", "font"):
        await route.abort()
    else:
        await route.continue_()


def _chromium_launch_args():
    args = ["--disable-blink-features=AutomationControlled"]
    if IS_LOW_RAM or os.name != "nt":
        args.extend([
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-default-apps",
            "--disable-sync",
            "--metrics-recording-only",
            "--mute-audio",
            "--no-first-run",
        ])
    if IS_LOW_RAM:
        try:
            js_mb = max(128, min(1024, int(os.environ.get("CHROME_JS_MAX_MB", "256"))))
        except ValueError:
            js_mb = 256
        try:
            r_lim = max(1, min(4, int(os.environ.get("CHROME_RENDERER_LIMIT", "1"))))
        except ValueError:
            r_lim = 1
        args.append(f"--js-flags=--max-old-space-size={js_mb}")
        args.append(f"--renderer-process-limit={r_lim}")
    return args


async def launch_browser(p, cfg):
    kwargs = {
        "headless": cfg["headless"],
        "args": _chromium_launch_args(),
    }
    proxy = parse_proxy_config(cfg)
    if proxy:
        kwargs["proxy"] = proxy
        log(f"Using proxy: {proxy['server']}")
    return await p.chromium.launch(**kwargs)


async def new_profile_context(browser, cookies, fast, i_user=None, allow_images=False):
    ctx = await browser.new_context(
        viewport={"width": 1280, "height": 860},
        locale="en-US",
        user_agent=USER_AGENT,
    )
    clean_cookies = [c for c in cookies if c["name"] != "i_user"]
    if i_user:
        clean_cookies.append({
            "name": "i_user",
            "value": str(i_user),
            "domain": ".facebook.com",
            "path": "/",
            "secure": True,
            "sameSite": "None",
        })
    await ctx.add_cookies(clean_cookies)
    if fast:
        await ctx.route("**/*", _block_media_fonts if allow_images else _block_heavy)
    page = await ctx.new_page()
    page.set_default_timeout(25000)
    return ctx, page


async def dismiss_popups(page):
    for name in ("Not now", "Decline optional cookies", "Allow all cookies", "Allow essential and optional cookies"):
        try:
            btn = page.get_by_role("button", name=name, exact=True).first
            if await btn.is_visible():
                await btn.click()
                await page.wait_for_timeout(250)
        except Exception:
            pass


async def _check_rate_limit(page):
    try:
        hit = await page.evaluate("""() => {
            const nodes = document.querySelectorAll('[role="dialog"], [role="alertdialog"], [role="alert"]');
            for (const el of nodes) {
                if (!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)) continue;
                const txt = (el.innerText || '').trim();
                if (txt) return txt.slice(0, 600);
            }
            return '';
        }""")
        if hit and _RATE_LIMIT_RE.search(hit):
            m = _RATE_LIMIT_RE.search(hit)
            raise RateLimitError(f"Facebook restriction/block detected: {m.group(0)}")
    except RateLimitError:
        raise
    except Exception:
        pass


async def _is_logged_out_page(page):
    url = page.url or ""
    if _LOGIN_URL_RE.search(url):
        return True
    try:
        title = await page.title()
        if _LOGIN_TITLE_RE.search(title or ""):
            return True
    except Exception:
        pass
    try:
        has_login_form = await page.evaluate("""() => {
            const email = document.querySelector('input[name="email"]');
            const pass = document.querySelector('input[name="pass"]');
            if (!email || !pass) return false;
            const vis = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
            return vis(email) && vis(pass);
        }""")
        if has_login_form:
            return True
    except Exception:
        pass
    try:
        cookies = await page.context.cookies()
        has_user = any(
            c["name"] == "c_user" and c.get("value") and c["value"].lower() != "deleted"
            for c in cookies
        )
        if not has_user:
            return True
    except Exception:
        pass
    return False


async def goto(page, url, fast, expected_i_user=None, check_identity=True):
    target = RESOLVED_URLS.get(url, url)
    same_page = target.startswith("http") and page.url.split("#")[0] == target.split("#")[0]
    last_err = None
    for attempt in range(3):
        try:
            if same_page and attempt == 0:
                await page.reload(wait_until="domcontentloaded", timeout=60000)
            else:
                await page.goto(target, wait_until="domcontentloaded", timeout=60000)
            last_err = None
            break
        except (PWError, PWTimeout) as e:
            last_err = e
            if not _TRANSIENT_NAV_RE.search(str(e)):
                raise
            if "ERR_ABORTED" in str(e) or "interrupted" in str(e):
                await page.wait_for_timeout(1000)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=20000)
                except PWError:
                    pass
                if page.url and "facebook.com" in page.url and "/share/" not in page.url:
                    last_err = None
                    break
            if attempt < 2:
                await page.wait_for_timeout(2000 * (attempt + 1))
    if last_err is not None:
        raise last_err
    if "/share/" in page.url:
        try:
            await page.wait_for_url(lambda u: "/share/" not in u, timeout=10000)
        except PWTimeout:
            pass
    if "/share/" in url and "/share/" not in page.url and "facebook.com" in page.url:
        if not _LOGIN_URL_RE.search(page.url) and page.url.rstrip("/") != "https://www.facebook.com":
            if len(RESOLVED_URLS) >= _MAX_RESOLVED_URLS:
                RESOLVED_URLS.clear()
            RESOLVED_URLS[url] = page.url
    await page.wait_for_timeout(random.randint(400, 800) if fast else random.randint(900, 1800))
    if await _is_logged_out_page(page):
        raise RateLimitError(
            f"Landed on a login/checkpoint page ({page.url}) - cookies expired or account has a checkpoint."
        )
    if check_identity and expected_i_user:
        cur = [c["value"] for c in await page.context.cookies() if c["name"] == "i_user"]
        if str(expected_i_user) not in cur:
            raise IdentityRejectedError(f"i_user {expected_i_user} rejected")
    await dismiss_popups(page)
    await _check_rate_limit(page)


def _split_type_tokens(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    tokens = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\n" or ord(ch) < 128:
            tokens.append(ch)
            i += 1
            continue
        j = i + 1
        while j < n:
            code = ord(text[j])
            if code in (0xFE0E, 0xFE0F) or 0x1F3FB <= code <= 0x1F3FF:
                j += 1
            elif code == 0x200D and j + 1 < n:
                j += 2
            else:
                break
        tokens.append(text[i:j])
        i = j
    return tokens


async def human_type(page, locator, text, cfg):
    await locator.click()
    lo, hi = cfg["typing_delay_ms"]
    for tok in _split_type_tokens(text):
        if tok == "\n":
            await page.keyboard.press("Shift+Enter")
        elif len(tok) == 1 and ord(tok) < 128:
            await page.keyboard.type(tok, delay=random.randint(lo, hi))
        else:
            await page.keyboard.insert_text(tok)
            await page.wait_for_timeout(random.randint(lo, hi))


async def pick(page, role, name, timeout=15000):
    vis = page.locator(":visible")
    vis_all = page.get_by_role(role, name=name).and_(vis)
    await vis_all.first.wait_for(timeout=timeout)
    vis_dlg = page.get_by_role("dialog").get_by_role(role, name=name).and_(vis)
    if await vis_dlg.count():
        return vis_dlg.first
    return vis_all.first


async def _in_viewport(page, loc):
    try:
        box = await loc.bounding_box()
    except Exception:
        return False
    vp = page.viewport_size or {"height": 860}
    return bool(box and 0 <= box["y"] and (box["y"] + box["height"]) <= vp["height"])


def _current_reaction_from_label(aria):
    aria = (aria or "").strip()
    if not aria:
        return None
    m = _CUR_REACT_RE.search(aria)
    if m:
        return m.group(1).lower()
    if re.search(r"^Unlike\b", aria, re.I):
        return "like"
    if DONE_BTN.search(aria):
        return "unknown"
    return None


def _target_done_re(rtype):
    label = REACTIONS[rtype]
    if rtype == "like":
        return re.compile(r"^(?:(?:Remove|Change)\s+Like|Unlike)\b", re.I)
    return re.compile(rf"^(?:Remove|Change)\s+{re.escape(label)}\b", re.I)


async def _button_label(loc):
    aria = (await loc.get_attribute("aria-label") or "").strip()
    if aria:
        return aria
    try:
        return (await loc.inner_text(timeout=1000) or "").strip()
    except Exception:
        return ""


async def _pick_react_btn(page, timeout=2500):
    vis = page.locator(":visible")
    if "/reel/" in page.url:
        for pat in (REACT_BTN_PRIMARY, REACT_BTN_FALLBACK, DONE_BTN):
            vis_all = page.get_by_role("button", name=pat).and_(vis)
            for i in range(await vis_all.count()):
                cand = vis_all.nth(i)
                if await _in_viewport(page, cand):
                    return cand, _current_reaction_from_label(await _button_label(cand))
        return None, None

    scopes = [page.get_by_role("dialog"), page]
    for scope in scopes:
        r1 = scope.get_by_role("button", name=REACT_BTN_PRIMARY).and_(vis)
        r2 = scope.get_by_role("button", name=REACT_BTN_FALLBACK).and_(vis)
        dn = scope.get_by_role("button", name=DONE_BTN).and_(vis)
        first = r1.or_(r2).or_(dn).first
        if await first.count():
            aria = await _button_label(first)
            return first, _current_reaction_from_label(aria)

    try:
        btn = await pick(page, "button", REACT_BTN_PRIMARY, timeout=timeout)
        return btn, None
    except PWTimeout:
        try:
            btn = await pick(page, "button", REACT_BTN_FALLBACK, timeout=timeout)
            return btn, None
        except PWTimeout:
            return None, None


async def _center_and_stable_box(page, loc):
    if not await _in_viewport(page, loc):
        try:
            await loc.evaluate("el => el.scrollIntoView({block: 'center', inline: 'center'})")
        except Exception:
            await loc.scroll_into_view_if_needed()
    prev = await loc.bounding_box()
    for _ in range(4):
        await page.wait_for_timeout(150)
        cur = await loc.bounding_box()
        if prev and cur and abs(cur["x"] - prev["x"]) < 3 and abs(cur["y"] - prev["y"]) < 3:
            return cur
        prev = cur
    return prev


async def human_hover(page, loc, attempt=0):
    box = await _center_and_stable_box(page, loc)
    if not box:
        await loc.hover()
        return
    cx = box["x"] + box["width"] / 2
    cy = box["y"] + box["height"] / 2
    start_x = max(10, cx - 120)
    start_y = max(10, cy - 80 if cy > 150 else cy + 80)
    await page.mouse.move(start_x, start_y)
    await page.wait_for_timeout(80)
    if attempt == 1:
        await loc.hover()
        await page.mouse.move(cx + 2, cy - 1, steps=5)
    else:
        await page.mouse.move(cx - 10, cy + 4, steps=8)
        await page.mouse.move(cx, cy, steps=5)
        await page.wait_for_timeout(100)
        await page.mouse.move(cx + 2, cy, steps=2)


async def _wait_for_react_controls(page):
    vis = page.locator(":visible")
    r1 = page.get_by_role("button", name=REACT_BTN_PRIMARY).and_(vis)
    r2 = page.get_by_role("button", name=REACT_BTN_FALLBACK).and_(vis)
    done_loc = page.get_by_role("button", name=DONE_BTN).and_(vis)
    any_ctrl = r1.or_(r2).or_(done_loc).first
    try:
        await any_ctrl.wait_for(timeout=12000)
        return done_loc
    except PWTimeout:
        pass
    for dy in (380, 420, -800):
        try:
            await page.evaluate("(d) => window.scrollBy(0, d)", dy)
        except Exception:
            break
        await page.wait_for_timeout(700)
        if await any_ctrl.count():
            return done_loc
    await any_ctrl.wait_for(timeout=12000)
    return done_loc


async def _detect_gql_outcome(resp, kind):
    if "/api/graphql" not in resp.url:
        return None
    if resp.request.method != "POST":
        return None
    try:
        txt = await resp.text()
    except Exception:
        return None
    low = txt.lower()
    if kind == "react":
        matched = "feedback_react" in low or "ufi_feedback_react" in low or "viewer_feedback_reaction" in low
    elif kind == "publish":
        matched = (
            "story_create" in low
            or "composer_story_create" in low
            or "group_feed_story_create" in low
            or "profile_timeline_story_create" in low
        )
    else:
        matched = "comment_create" in low or "feedback_comment_edge" in low
    if not matched:
        return None
    for chunk in _parse_gql_chunks(txt):
        errs = chunk.get("errors") or chunk.get("error")
        if errs:
            err_s = str(errs)
            if "368" in err_s or _RATE_LIMIT_RE.search(err_s):
                return ("rate_limit", err_s[:220])
            return ("error", err_s[:220])
        data = chunk.get("data")
        if isinstance(data, dict):
            for k, v in data.items():
                if kind == "publish":
                    if "story_create" in k.lower() and v:
                        return ("ok", "")
                elif kind in k.lower() and v:
                    if kind == "comment" and isinstance(v, dict) and "feedback_comment_edge" in v and v["feedback_comment_edge"] is None:
                        continue
                    return ("ok", "")
    return None


async def _click_tray_reaction(page, label, timeout=3500):
    anchor_name = "Haha" if label == "Like" else label
    vis = page.locator(":visible")
    anchor = page.get_by_role("button", name=anchor_name, exact=True).and_(vis).first
    anchor_fb = page.locator(f'[aria-label="{anchor_name}"]:visible').first
    try:
        await anchor.wait_for(timeout=min(2800, timeout))
    except PWTimeout:
        await anchor_fb.wait_for(timeout=max(1200, timeout - 2000))

    if label == "Like":
        clicked = await page.evaluate("""() => {
            const labels = ['Like', 'Love', 'Care', 'Haha', 'Wow', 'Sad', 'Angry'];
            const vis = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
            const anchors = Array.from(document.querySelectorAll('[aria-label="Haha"], [aria-label="Love"]')).filter(vis);
            for (const a of anchors) {
                let cur = a.parentElement;
                for (let depth = 0; depth < 6 && cur; depth++, cur = cur.parentElement) {
                    let hits = 0;
                    for (const lb of labels) {
                        if (cur.querySelector(`[aria-label="${lb}"]`)) hits++;
                    }
                    if (hits >= 5) {
                        const likeEl = cur.querySelector('[aria-label="Like"]');
                        if (likeEl && vis(likeEl)) {
                            likeEl.click();
                            return true;
                        }
                    }
                }
            }
            return false;
        }""")
        if not clicked:
            raise PWTimeout("Could not locate 'Like' option inside reaction tray")
        return

    try:
        if await anchor.count():
            await anchor.click(timeout=3500)
            return
    except PWError:
        pass
    await anchor_fb.click(timeout=3500)


async def do_react(page, url, cfg, fast, rtype="like", load=True, expected_i_user=None):
    if load:
        await goto(page, url, fast, expected_i_user=expected_i_user)
    label = REACTIONS[rtype]
    done_loc = await _wait_for_react_controls(page)
    like_btn, current_react = await _pick_react_btn(page, timeout=2500)
    if like_btn is None:
        raise RuntimeError("React button not found on page")
    if current_react == rtype:
        log(f"Already reacted ({label}): {url}")
        return False

    changing = current_react is not None
    if changing:
        log(f"Changing reaction ({current_react} -> {rtype}): {url}")

    target_done_loc = page.get_by_role("button", name=_target_done_re(rtype)).and_(page.locator(":visible"))
    before_done_count = await done_loc.count()
    before_target_done = await target_done_loc.count()
    await page.wait_for_timeout(random.randint(250, 500) if fast else random.randint(500, 1200))

    gql_state = {"status": None, "err": ""}
    pending_tasks = []

    def _on_resp(resp):
        if "/api/graphql" in resp.url and resp.request.method == "POST":
            async def _check():
                res = await _detect_gql_outcome(resp, "react")
                if res and gql_state["status"] != "ok":
                    gql_state["status"], gql_state["err"] = res

            pending_tasks.append(asyncio.create_task(_check()))

    async def _hover_and_pick(btn_ref):
        last_err = None
        for attempt in range(3):
            cur_btn = btn_ref
            if attempt > 0:
                await dismiss_popups(page)
                cur_btn, cur_r = await _pick_react_btn(page, timeout=2500)
                if cur_r == rtype:
                    return "already"
                if cur_btn is None:
                    raise RuntimeError("React button disappeared before hover")
            await human_hover(page, cur_btn, attempt=attempt)
            try:
                await _click_tray_reaction(page, label, timeout=3500)
                return "clicked"
            except (PWTimeout, PWError) as e:
                last_err = e
                await page.mouse.move(10, 10)
                await page.wait_for_timeout(350)
        raise last_err

    page.on("response", _on_resp)
    try:
        if not changing and rtype == "like":
            await _center_and_stable_box(page, like_btn)
            await like_btn.click()
        else:
            try:
                res = await _hover_and_pick(like_btn)
                if res == "already":
                    log(f"Already reacted ({label}): {url}")
                    return False
            except (PWTimeout, PWError):
                if not changing:
                    raise
                # Fallback when changing an existing reaction: un-react cleanly, then apply new reaction
                await _center_and_stable_box(page, like_btn)
                await like_btn.click()
                await page.wait_for_timeout(900 if fast else 1400)
                gql_state["status"] = None
                fresh_btn, cur_r = await _pick_react_btn(page, timeout=3500)
                if fresh_btn is None:
                    raise RuntimeError("React button not found after removing old reaction")
                if cur_r == rtype:
                    log(f"Already reacted ({label}): {url}")
                    return False
                before_done_count = await done_loc.count()
                before_target_done = await target_done_loc.count()
                if rtype == "like" and cur_r is None:
                    await _center_and_stable_box(page, fresh_btn)
                    await fresh_btn.click()
                else:
                    await _hover_and_pick(fresh_btn)

        confirmed = False
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if gql_state["status"] == "rate_limit":
                raise RateLimitError(f"Facebook blocked reaction: {gql_state['err']}")
            if gql_state["status"] == "ok":
                confirmed = True
                break
            try:
                if await target_done_loc.count() > before_target_done:
                    confirmed = True
                    break
                if not changing and await done_loc.count() > before_done_count:
                    confirmed = True
                    break
            except Exception:
                pass
            await page.wait_for_timeout(250)
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        if gql_state["status"] == "rate_limit":
            raise RateLimitError(f"Facebook blocked reaction: {gql_state['err']}")
        if gql_state["status"] == "ok":
            confirmed = True
    finally:
        page.remove_listener("response", _on_resp)

    await _check_rate_limit(page)
    if not confirmed:
        raise RuntimeError(f"Reaction '{rtype}' click was not confirmed on page")
    await page.wait_for_timeout(random.randint(600, 1000) if fast else random.randint(1200, 2200))
    return True


async def _textbox_text(box):
    try:
        if await box.count() == 0:
            return ""
        return (await box.inner_text(timeout=1500) or "").strip()
    except Exception:
        try:
            return (await box.text_content(timeout=1500) or "").strip()
        except Exception:
            return ""


async def _comments_disabled(page):
    try:
        hit = await page.evaluate("""() => {
            const root = document.querySelector('[role="dialog"]') || document.querySelector('[role="main"]') || document.body;
            return (root ? root.innerText : '').slice(0, 4000);
        }""")
        return bool(hit and _COMMENTS_DISABLED_RE.search(hit))
    except Exception:
        return False


async def _find_comment_box(page, fast):
    try:
        return await pick(page, "textbox", COMMENT_BOX_RE, timeout=5000)
    except PWTimeout:
        pass

    async def _try_open_comments():
        try:
            open_btn = await pick(page, "button", COMMENT_OPEN_RE, timeout=3000)
            await _center_and_stable_box(page, open_btn)
            await open_btn.click()
            await page.wait_for_timeout(600 if fast else 1100)
            return True
        except Exception:
            return False

    await _try_open_comments()
    try:
        return await pick(page, "textbox", COMMENT_BOX_RE, timeout=9000)
    except PWTimeout:
        pass

    for dy in (420, 450):
        try:
            await page.evaluate("(d) => window.scrollBy(0, d)", dy)
        except Exception:
            break
        await page.wait_for_timeout(700)
        try:
            return await pick(page, "textbox", COMMENT_BOX_RE, timeout=3500)
        except PWTimeout:
            if await _try_open_comments():
                try:
                    return await pick(page, "textbox", COMMENT_BOX_RE, timeout=6000)
                except PWTimeout:
                    pass

    # Fallback: visible contenteditable textbox inside dialog or main (excluding search/message boxes)
    for scope in (page.get_by_role("dialog"), page.locator('[role="main"]')):
        cand = scope.locator('[role="textbox"][contenteditable="true"]:visible')
        cnt = await cand.count()
        for i in range(cnt):
            el = cand.nth(i)
            aria = (await el.get_attribute("aria-label") or "").lower()
            if any(bad in aria for bad in ("search", "messenger", "message", "what's on your mind", "create a post", "filter")):
                continue
            return el

    return await pick(page, "textbox", COMMENT_BOX_RE, timeout=8000)


async def _click_comment_submit(page, box):
    try:
        clicked = await box.evaluate("""(el) => {
            const form = el.closest('form') || el.closest('[role="dialog"]') || el.parentElement?.parentElement?.parentElement;
            if (!form) return false;
            const btns = form.querySelectorAll('[role="button"], button');
            for (const b of btns) {
                if (!(b.offsetWidth || b.offsetHeight || b.getClientRects().length)) continue;
                if (b.getAttribute('aria-disabled') === 'true' || b.disabled) continue;
                const aria = (b.getAttribute('aria-label') || '').trim().toLowerCase();
                if (aria === 'comment' || aria === 'send' || aria === 'post comment' || aria === 'submit') {
                    b.click();
                    return true;
                }
            }
            return false;
        }""")
        return bool(clicked)
    except Exception:
        return False


async def do_comment(page, url, text, cfg, fast, load=True, expected_i_user=None):
    if load:
        await goto(page, url, fast, expected_i_user=expected_i_user)
    try:
        box = await _find_comment_box(page, fast)
    except PWTimeout:
        if await _comments_disabled(page):
            log(f"Comments disabled/restricted on post: {url}")
            return False
        raise

    await _center_and_stable_box(page, box)
    await page.wait_for_timeout(random.randint(300, 600) if fast else random.randint(600, 1200))

    final_text = randomize_text(text, cfg)
    await human_type(page, box, final_text, cfg)
    await page.wait_for_timeout(random.randint(500, 900) if fast else random.randint(1000, 2000))

    gql_state = {"status": None, "err": ""}
    pending_tasks = []

    def _on_resp(resp):
        if "/api/graphql" in resp.url and resp.request.method == "POST":
            async def _check():
                res = await _detect_gql_outcome(resp, "comment")
                if res and gql_state["status"] != "ok":
                    gql_state["status"], gql_state["err"] = res

            pending_tasks.append(asyncio.create_task(_check()))

    page.on("response", _on_resp)
    try:
        await page.keyboard.press("Enter")

        async def _wait_submit(max_sec=5.5):
            deadline = time.time() + max_sec
            while time.time() < deadline:
                if gql_state["status"] == "rate_limit":
                    raise RateLimitError(f"Facebook blocked comment: {gql_state['err']}")
                if gql_state["status"] == "ok":
                    return True
                rem = await _textbox_text(box)
                if not rem:
                    await page.wait_for_timeout(1000)
                    return True
                await page.wait_for_timeout(350)
            return False

        confirmed = await _wait_submit(5.5)
        if not confirmed:
            rem = await _textbox_text(box)
            if rem and await _click_comment_submit(page, box):
                confirmed = await _wait_submit(5.5)
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        if gql_state["status"] == "rate_limit":
            raise RateLimitError(f"Facebook blocked comment: {gql_state['err']}")
        if gql_state["status"] == "ok":
            confirmed = True
    finally:
        page.remove_listener("response", _on_resp)

    await _check_rate_limit(page)
    if not confirmed:
        if gql_state["status"] == "error":
            raise RuntimeError(f"Comment GraphQL error: {gql_state['err']}")
        raise RuntimeError("Comment submission was not confirmed (textbox did not clear)")
    await page.wait_for_timeout(random.randint(1000, 1600) if fast else random.randint(2000, 3500))
    return True


async def do_join(page, url, cfg, fast, expected_i_user=None):
    await goto(page, url, fast, expected_i_user=expected_i_user)
    vis = page.locator(":visible")
    join_btn = page.get_by_role("button", name=JOIN_BTN_RE).and_(vis).first
    joined_btn = page.get_by_role("button", name=JOINED_BTN_RE).and_(vis).first
    try:
        await join_btn.or_(joined_btn).first.wait_for(timeout=15000)
    except PWTimeout:
        log(f"No Join button (maybe already a member / unavailable): {url}")
        return False
    if not await join_btn.count():
        log(f"Already joined or request pending: {url}")
        return False

    await _center_and_stable_box(page, join_btn)
    await page.wait_for_timeout(random.randint(400, 800) if fast else random.randint(700, 1400))
    await join_btn.click()
    await page.wait_for_timeout(random.randint(1500, 2200) if fast else random.randint(2000, 3200))
    await _check_rate_limit(page)

    dlg = page.get_by_role("dialog").and_(vis).first
    if await dlg.count():
        # Tick any visible group-rules agreement checkboxes
        try:
            checks = dlg.locator('input[type="checkbox"]:visible, [role="checkbox"]:visible')
            for i in range(await checks.count()):
                cb = checks.nth(i)
                checked = await cb.get_attribute("aria-checked")
                if checked != "true":
                    try:
                        await cb.click(timeout=1500)
                        await page.wait_for_timeout(250)
                    except Exception:
                        pass
        except Exception:
            pass

        has_questions = await dlg.locator("textarea:visible, input[type=text]:visible").count() > 0
        submit = dlg.get_by_role("button", name=re.compile(r"^(Submit|Join(\s+group)?|Send request)$", re.I)).and_(vis).last
        if not has_questions:
            if await submit.count():
                try:
                    await submit.click(timeout=3000)
                    await page.wait_for_timeout(1500)
                except Exception:
                    pass
        else:
            if not cfg.get("headless", True):
                log("Group has membership questions - answer them in the browser (waiting 30 seconds).")
                await page.wait_for_timeout(30000)
            else:
                if await submit.count():
                    disabled = await submit.get_attribute("aria-disabled")
                    if disabled != "true":
                        try:
                            await submit.click(timeout=3000)
                            await page.wait_for_timeout(2000)
                        except Exception:
                            pass
                if await dlg.count() and await dlg.locator("textarea:visible, input[type=text]:visible").count() > 0:
                    log(f"Group requires answering membership questions (run with --show or join manually): {url}")
                    return False

    await _check_rate_limit(page)
    deadline = time.time() + 5.0
    confirmed = False
    while time.time() < deadline:
        if await joined_btn.count() or not await join_btn.count():
            confirmed = True
            break
        await page.wait_for_timeout(350)
    if not confirmed:
        raise RuntimeError("Join request was not confirmed on page")
    await page.wait_for_timeout(random.randint(900, 1500) if fast else random.randint(1500, 2500))
    return True


async def do_add(page, url, cfg, fast, expected_i_user=None):
    await goto(page, url, fast, expected_i_user=expected_i_user)
    btn = page.get_by_role("button", name=re.compile(r"^Add friend$", re.I)).first
    try:
        await btn.wait_for(timeout=12000)
    except PWTimeout:
        log(f"No 'Add friend' button (already friends / pending / follow-only): {url}")
        return False
    await btn.click()
    await wait(page, 2000, fast)
    return True


async def _type_post_body(page, box, text, cfg):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(text) <= 180:
        await human_type(page, box, text, cfg)
        return
    await box.click()
    await page.wait_for_timeout(random.randint(150, 350))
    lines = text.split("\n")
    for li, line in enumerate(lines):
        if li > 0:
            await page.keyboard.press("Shift+Enter")
            await page.wait_for_timeout(random.randint(80, 180))
        words = line.split(" ")
        chunk = []
        for wi, w in enumerate(words):
            chunk.append(w)
            if len(chunk) >= 4 or wi == len(words) - 1:
                piece = " ".join(chunk)
                if wi < len(words) - 1:
                    piece += " "
                await page.keyboard.insert_text(piece)
                await page.wait_for_timeout(random.randint(60, 150))
                chunk = []


async def _find_composer_dialog(page, timeout=12000):
    vis = page.locator(":visible")
    dlg_with_box = page.get_by_role("dialog").filter(
        has=page.locator('[role="textbox"][contenteditable="true"]:visible')
    ).and_(vis)
    dlg_with_step = page.get_by_role("dialog").filter(
        has=page.get_by_role("button", name=COMPOSER_STEP_RE)
    ).and_(vis)
    combined = dlg_with_box.or_(dlg_with_step).first
    await combined.wait_for(timeout=timeout)
    if await dlg_with_step.count():
        return dlg_with_step.first
    return dlg_with_box.first


async def _open_post_composer(page, is_group, fast):
    vis = page.locator(":visible")
    pat = GROUP_COMPOSER_RE if is_group else WALL_COMPOSER_RE

    async def _find_trigger(timeout=4000):
        scopes = [page.locator('[role="main"]'), page]
        for scope in scopes:
            btn = scope.get_by_role("button", name=pat).and_(vis).first
            if await btn.count():
                return btn
            txt = scope.get_by_text(pat).and_(vis).first
            if await txt.count():
                return txt
        try:
            btn = page.get_by_role("button", name=pat).and_(vis).first
            await btn.wait_for(timeout=timeout)
            return btn
        except PWTimeout:
            txt = page.get_by_text(pat).and_(vis).first
            await txt.wait_for(timeout=timeout)
            return txt

    trigger = None
    try:
        trigger = await _find_trigger(timeout=6000)
    except PWTimeout:
        for dy in (360, 420, -780):
            try:
                await page.evaluate("(d) => window.scrollBy(0, d)", dy)
            except Exception:
                break
            await page.wait_for_timeout(700)
            try:
                trigger = await _find_trigger(timeout=2500)
                break
            except PWTimeout:
                pass
    if trigger is None:
        raise RuntimeError("Post composer box not found on page")

    await _center_and_stable_box(page, trigger)
    await page.wait_for_timeout(random.randint(300, 600) if fast else random.randint(600, 1100))
    await trigger.click()
    dlg = await _find_composer_dialog(page, timeout=12000)
    await page.wait_for_timeout(random.randint(500, 900) if fast else random.randint(900, 1500))
    return dlg


def _needs_jpeg_convert(path):
    p = Path(path)
    ext = p.suffix.lower()
    if ext in (".webp", ".bmp", ".avif", ".jfif"):
        return True
    try:
        with open(p, "rb") as f:
            head = f.read(16)
        if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return True
        if head[:2] == b"BM":
            return True
        if len(head) >= 12 and head[4:8] == b"ftyp" and b"avif" in head[8:16]:
            return True
    except OSError:
        pass
    return False


async def _prepare_fb_images(page, images):
    """Convert WebP/BMP/AVIF (or disguised WebP) to clean JPEG using Chromium canvas so Facebook never rejects them."""
    out = []
    temp_files = []
    conv_page = None
    try:
        for img_path in images:
            p = Path(img_path)
            if not _needs_jpeg_convert(p):
                out.append(str(p))
                continue
            raw = p.read_bytes()
            ext = p.suffix.lower()
            mime = "image/webp"
            if ext == ".bmp" or raw[:2] == b"BM":
                mime = "image/bmp"
            elif ext == ".avif" or (len(raw) >= 12 and raw[4:8] == b"ftyp"):
                mime = "image/avif"
            elif ext in (".jpg", ".jpeg", ".jfif") and not (len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"):
                mime = "image/jpeg"
            if conv_page is None:
                conv_page = await page.context.new_page()
            b64_in = base64.b64encode(raw).decode("ascii")
            b64_jpg = await conv_page.evaluate("""async ([mime, b64]) => {
                const img = new Image();
                await new Promise((res, rej) => {
                    img.onload = res;
                    img.onerror = () => rej(new Error('decode failed'));
                    img.src = `data:${mime};base64,${b64}`;
                });
                const c = document.createElement('canvas');
                c.width = img.naturalWidth || img.width;
                c.height = img.naturalHeight || img.height;
                const ctx = c.getContext('2d');
                ctx.fillStyle = '#ffffff';
                ctx.fillRect(0, 0, c.width, c.height);
                ctx.drawImage(img, 0, 0);
                const dataUrl = c.toDataURL('image/jpeg', 0.92);
                return dataUrl.split(',')[1] || '';
            }""", [mime, b64_in])
            if not b64_jpg:
                raise RuntimeError(f"Could not convert image to JPEG: {p.name}")
            tf = tempfile.NamedTemporaryFile(suffix=".jpg", prefix="fb_photo_", dir=str(p.parent), delete=False)
            tf.write(base64.b64decode(b64_jpg))
            tf.close()
            temp_files.append(tf.name)
            out.append(tf.name)
            log(f"Converted {p.name} -> JPEG for Facebook compatibility")
        return out, temp_files
    except Exception:
        for tf in temp_files:
            try:
                os.unlink(tf)
            except OSError:
                pass
        raise
    finally:
        if conv_page is not None:
            try:
                await conv_page.close()
            except Exception:
                pass


async def _attach_post_images(page, dlg, images, fast):
    vis = page.locator(":visible")
    ready_images, temp_converted = await _prepare_fb_images(page, images)
    try:
        img_input = dlg.locator('input[type="file"][accept*="image"]')
        any_input = dlg.locator('input[type="file"]')

        if await img_input.count() == 0 and await any_input.count() == 0:
            photo_btn = dlg.get_by_role(
                "button",
                name=re.compile(r"(Photo/video|Add photos/videos|Photos?/videos?)", re.I),
            ).and_(vis).first
            if await photo_btn.count():
                await photo_btn.click()
                deadline = time.time() + 4.5
                while time.time() < deadline:
                    if await img_input.count() > 0 or await any_input.count() > 0:
                        break
                    await page.wait_for_timeout(250)

        target_input = None
        if await img_input.count() > 0:
            target_input = img_input.last
        elif await any_input.count() > 0:
            target_input = any_input.last

        if target_input is not None:
            await target_input.set_input_files(ready_images)
        else:
            add_btn = dlg.get_by_role(
                "button",
                name=re.compile(r"(Add photos/videos|Photo/video)", re.I),
            ).and_(vis).first
            if not await add_btn.count():
                raise RuntimeError("Could not find photo upload input in post composer")
            async with page.expect_file_chooser(timeout=6000) as fc_info:
                await add_btn.click()
            fc = await fc_info.value
            await fc.set_files(ready_images)

        # Wait for image upload & preview to settle and Post/Next button to enable
        step_btn = dlg.get_by_role("button", name=COMPOSER_STEP_RE).and_(vis).last
        preview_img = dlg.locator('img[src^="blob:"], img[src^="https://scontent"], img[src^="data:image"]')
        spinner = dlg.locator('[role="progressbar"]:visible')
        deadline = time.time() + 30.0
        while time.time() < deadline:
            try:
                bad_txt = await page.evaluate("""() => {
                    const txt = (document.body ? document.body.innerText : '').slice(0, 3000);
                    return /unsupported file type|file can.?t be uploaded/i.test(txt) ? txt : '';
                }""")
                if bad_txt:
                    raise RuntimeError("Facebook rejected uploaded image (unsupported file type)")
            except RuntimeError:
                raise
            except Exception:
                pass
            has_preview = await preview_img.count() > 0
            has_spin = await spinner.count() > 0
            post_ready = False
            if await step_btn.count():
                disabled = await step_btn.get_attribute("aria-disabled")
                post_ready = disabled != "true"
            if has_preview and not has_spin and post_ready:
                break
            await page.wait_for_timeout(400)
        await page.wait_for_timeout(800 if fast else 1400)
    finally:
        for tf in temp_converted:
            try:
                os.unlink(tf)
            except OSError:
                pass


async def do_publish(page, target, text, link, images, cfg, fast, expected_i_user=None):
    is_group = target != "@wall"
    dlg = None
    if is_group:
        await goto(page, target, fast, expected_i_user=expected_i_user)
        vis = page.locator(":visible")
        try:
            dlg = await _open_post_composer(page, is_group=True, fast=fast)
        except RuntimeError:
            join_btn = page.get_by_role("button", name=JOIN_BTN_RE).and_(vis).first
            pending_btn = page.get_by_role("button", name=re.compile(r"^(Cancel request|Request sent|Pending)$", re.I)).and_(vis).first
            if await join_btn.count() or await pending_btn.count():
                log(f"Cannot post (not a member / join request pending): {target}")
                return False
            raise
    else:
        await goto(page, "https://www.facebook.com/me", fast, expected_i_user=expected_i_user)
        try:
            dlg = await _open_post_composer(page, is_group=False, fast=fast)
        except RuntimeError:
            # Some Pages display a dashboard on /me; fallback to Home feed composer for the active identity
            await goto(page, "https://www.facebook.com/", fast, expected_i_user=expected_i_user)
            dlg = await _open_post_composer(page, is_group=False, fast=fast)

    text_clean = (text or "").strip()
    link_clean = (link or "").strip()
    if text_clean and link_clean:
        post_body = text_clean if link_clean in text_clean else f"{text_clean}\n\n{link_clean}"
    else:
        post_body = text_clean or link_clean

    if images:
        await _attach_post_images(page, dlg, images, fast)

    if post_body:
        box = dlg.locator('[role="textbox"][contenteditable="true"]:visible').first
        await box.wait_for(timeout=10000)
        await _center_and_stable_box(page, box)
        await _type_post_body(page, box, post_body, cfg)
        if not images and (link_clean or re.search(r"https?://", post_body, re.I)):
            # Give Facebook time to fetch the rich link preview card
            await page.wait_for_timeout(1800 if fast else random.randint(2500, 4000))
        else:
            await page.wait_for_timeout(random.randint(500, 900) if fast else random.randint(900, 1600))

    vis = page.locator(":visible")
    submit_btn = dlg.get_by_role("button", name=COMPOSER_SUBMIT_RE).and_(vis).last
    next_btn = dlg.get_by_role("button", name=COMPOSER_NEXT_RE).and_(vis).last
    await submit_btn.or_(next_btn).first.wait_for(timeout=15000)

    # New Facebook Pages use a 2-step composer: Step 1 ("Create post") has "Next", Step 2 ("Post settings") has "Post"
    if not await submit_btn.count() and await next_btn.count():
        wait_next = time.time() + 25.0
        while time.time() < wait_next:
            if await next_btn.get_attribute("aria-disabled") != "true":
                break
            await page.wait_for_timeout(400)
        if await next_btn.get_attribute("aria-disabled") == "true":
            raise RuntimeError("Next button remained disabled")
        await page.wait_for_timeout(random.randint(350, 700) if fast else random.randint(600, 1100))
        await next_btn.click()
        step2_dlg = page.get_by_role("dialog").filter(
            has=page.get_by_role("button", name=COMPOSER_SUBMIT_RE)
        ).and_(vis).last
        post_btn = step2_dlg.get_by_role("button", name=COMPOSER_SUBMIT_RE).and_(vis).last
        await post_btn.wait_for(timeout=15000)
    else:
        post_btn = submit_btn

    wait_enable = time.time() + 25.0
    while time.time() < wait_enable:
        disabled = await post_btn.get_attribute("aria-disabled")
        if disabled != "true":
            break
        await page.wait_for_timeout(400)
    if await post_btn.get_attribute("aria-disabled") == "true":
        raise RuntimeError("Post button remained disabled")

    gql_state = {"status": None, "err": ""}
    pending_tasks = []

    def _on_resp(resp):
        if "/api/graphql" in resp.url and resp.request.method == "POST":
            async def _check():
                res = await _detect_gql_outcome(resp, "publish")
                if res and gql_state["status"] != "ok":
                    gql_state["status"], gql_state["err"] = res

            pending_tasks.append(asyncio.create_task(_check()))

    page.on("response", _on_resp)
    try:
        await page.wait_for_timeout(random.randint(400, 800) if fast else random.randint(700, 1300))
        await post_btn.click()

        confirmed = False
        deadline = time.time() + 20.0
        while time.time() < deadline:
            if gql_state["status"] == "rate_limit":
                raise RateLimitError(f"Facebook blocked posting: {gql_state['err']}")
            if gql_state["status"] == "ok":
                await page.wait_for_timeout(1200)
                confirmed = True
                break
            if await post_btn.count() == 0:
                confirmed = True
                break
            try:
                dlg_txt = await page.evaluate("""() => {
                    const ds = document.querySelectorAll('[role="dialog"], [role="alert"]');
                    let out = '';
                    for (const el of ds) {
                        if (!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)) continue;
                        out += ' ' + (el.innerText || '').slice(0, 500);
                    }
                    return out;
                }""")
                if dlg_txt and POST_PENDING_RE.search(dlg_txt):
                    log(f"Post submitted (pending admin approval): {target}")
                    for ok_lbl in ("OK", "Done", "Close"):
                        ok_b = page.get_by_role("dialog").get_by_role("button", name=ok_lbl, exact=True).and_(vis).first
                        if await ok_b.count():
                            try:
                                await ok_b.click(timeout=1500)
                            except Exception:
                                pass
                            break
                    confirmed = True
                    break
            except Exception:
                pass
            await page.wait_for_timeout(400)
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        if gql_state["status"] == "rate_limit":
            raise RateLimitError(f"Facebook blocked posting: {gql_state['err']}")
        if gql_state["status"] == "ok":
            confirmed = True
    finally:
        page.remove_listener("response", _on_resp)

    await _check_rate_limit(page)
    if not confirmed:
        if gql_state["status"] == "error":
            raise RuntimeError(f"Post GraphQL error: {gql_state['err']}")
        raise RuntimeError("Post submission was not confirmed (composer did not close)")
    await page.wait_for_timeout(random.randint(1200, 2000) if fast else random.randint(2000, 3500))
    return True


async def do_message(page, url, text, cfg, fast, expected_i_user=None):
    await goto(page, url, fast, expected_i_user=expected_i_user)
    btn = page.get_by_role("button", name=re.compile(r"^Message$", re.I)).first
    await btn.wait_for(timeout=15000)
    await btn.click()
    await wait(page, 2500, fast)
    box = page.get_by_role("textbox", name=re.compile(r"^Message", re.I)).last
    await box.wait_for(timeout=15000)
    await human_type(page, box, text, cfg)
    await wait(page, random.randint(500, 1000), fast)
    await page.keyboard.press("Enter")
    await wait(page, 2000, fast)
    return True


async def _run_with_retries(action_name, url, label, cfg, page, fn_with_load, tag=""):
    max_attempts = get_action_retries(cfg)
    suffix = f" | {label}" if label else ""
    tag_part = f" {tag}" if tag else ""
    last_err = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await fn_with_load(attempt > 1)
        except (IdentityRejectedError, RateLimitError):
            raise
        except Exception as e:
            last_err = e
            if attempt < max_attempts:
                backoff = random.uniform(3.0, 6.0) * attempt
                short_reason = str(e).splitlines()[0][:120]
                log(
                    f"RETRY {action_name}{tag_part} ({attempt}/{max_attempts}){suffix}: "
                    f"{short_reason} — reloading in {backoff:.1f}s..."
                )
                await asyncio.sleep(backoff)
    log(f"FAIL {action_name}{tag_part}: {url}{suffix} -> {type(last_err).__name__}: {str(last_err)[:200]}")
    await shot(page, action_name + "_fail")
    return False


def _comment_preview(text):
    clean = " ".join((text or "").split())
    return (clean[:48] + "…") if len(clean) > 48 else clean


async def do_post(page, url, args, cfg, state, fast, label="", expected_i_user=None):
    await goto(page, url, fast, expected_i_user=expected_i_user)
    steps = []
    comment_num = getattr(args, "comment_num", None)
    if args.react:
        steps.append((
            "react",
            "",
            "",
            lambda reload_page: do_react(
                page, url, cfg, fast, args.react, load=reload_page, expected_i_user=expected_i_user
            ),
        ))
    if args.comment:
        tag = f"[#{comment_num}]" if comment_num else ""
        preview = f' | "{_comment_preview(args.comment)}"' if comment_num else ""
        steps.append((
            "comment",
            tag,
            preview,
            lambda reload_page: do_comment(
                page, url, args.comment, cfg, fast, load=reload_page, expected_i_user=expected_i_user
            ),
        ))
    if not steps:
        sys.exit("Give at least --react TYPE and/or --comment TEXT.")
    suffix = f" | {label}" if label else ""
    for n, (name, tag, preview, fn) in enumerate(steps):
        ok = await _run_with_retries(name, url, label, cfg, page, fn, tag=tag)
        if ok:
            increment_state(state, name)
            tag_part = f" {tag}" if tag else ""
            log(f"OK  {name}{tag_part}: {url}{suffix}{preview}")
        if n < len(steps) - 1:
            pause = random.uniform(1.2, 2.5) if fast else random.uniform(2.5, 5.5)
            await asyncio.sleep(pause)


async def execute(page, args, cfg, state, fast, label="", expected_i_user=None):
    if args.action == "check":
        await goto(page, "https://www.facebook.com/", fast, expected_i_user=expected_i_user)
        log("Login OK (" + await page.title() + ")" + (f" | {label}" if label else ""))
        return
    if args.action == "post":
        await do_post(page, args.url[0], args, cfg, state, fast, label=label, expected_i_user=expected_i_user)
        return
    if args.action == "publish" and getattr(args, "publish_items", None):
        items = list(args.publish_items)
        suffix = f" | {label}" if label else ""
        done = 0
        for i, item in enumerate(items):
            if len(item) == 5:
                url, q_num, q_text, q_link, q_imgs = item
            else:
                url, q_num, q_text = item
                q_link = getattr(args, "link", None)
                q_imgs = getattr(args, "images", None) or []
            tag = f"[#{q_num}]"
            p_bits = []
            if q_text:
                p_bits.append(f'"{_comment_preview(q_text)}"')
            if q_imgs:
                p_bits.append(f"{len(q_imgs)} photo" + ("s" if len(q_imgs) > 1 else ""))
            preview = (" | " + " + ".join(p_bits)) if p_bits else ""
            target_label = "My Wall" if url == "@wall" else url
            try:
                ok = await _run_with_retries(
                    "publish",
                    target_label,
                    label,
                    cfg,
                    page,
                    lambda _r, u=url, qt=q_text, ql=q_link, qi=q_imgs: do_publish(
                        page,
                        u,
                        qt,
                        ql,
                        qi,
                        cfg,
                        fast,
                        expected_i_user=expected_i_user,
                    ),
                    tag=tag,
                )
            except IdentityRejectedError:
                args.publish_items = items[i:]
                raise
            if ok:
                increment_state(state, "publish")
                done += 1
                log(f"OK  publish {tag}: {target_label}{suffix}{preview}")
            if i < len(items) - 1:
                wait_s = random.uniform(cfg["delay_min"], cfg["delay_max"])
                log(f"Waiting {wait_s:.1f}s before next post{suffix}...")
                await asyncio.sleep(wait_s)
        log(f"Done{suffix}. Succeeded: {done}/{len(items)} | Today's total publish: "
            f"{state['counts'].get('publish', 0)}")
        return
    targets = args.url[:1] if args.action in ("comment", "message") else args.url
    suffix = f" | {label}" if label else ""
    comment_num = getattr(args, "comment_num", None)
    done = 0
    for i, url in enumerate(targets):
        tag = f"[#{comment_num}]" if (args.action == "comment" and comment_num) else ""
        preview = f' | "{_comment_preview(args.text)}"' if (args.action == "comment" and comment_num) else ""
        if args.action == "react":
            ok = await _run_with_retries(
                "react",
                url,
                label,
                cfg,
                page,
                lambda _r, u=url: do_react(page, u, cfg, fast, args.type, load=True, expected_i_user=expected_i_user),
            )
        elif args.action == "comment":
            ok = await _run_with_retries(
                "comment",
                url,
                label,
                cfg,
                page,
                lambda _r, u=url: do_comment(page, u, args.text, cfg, fast, load=True, expected_i_user=expected_i_user),
                tag=tag,
            )
        elif args.action == "join":
            ok = await _run_with_retries(
                "join",
                url,
                label,
                cfg,
                page,
                lambda _r, u=url: do_join(page, u, cfg, fast, expected_i_user=expected_i_user),
            )
        elif args.action == "add":
            ok = await _run_with_retries(
                "add",
                url,
                label,
                cfg,
                page,
                lambda _r, u=url: do_add(page, u, cfg, fast, expected_i_user=expected_i_user),
            )
        elif args.action == "message":
            ok = await _run_with_retries(
                "message",
                url,
                label,
                cfg,
                page,
                lambda _r, u=url: do_message(page, u, args.text, cfg, fast, expected_i_user=expected_i_user),
            )
        elif args.action == "publish":
            target_label = "My Wall" if url == "@wall" else url
            ok = await _run_with_retries(
                "publish",
                target_label,
                label,
                cfg,
                page,
                lambda _r, u=url: do_publish(
                    page,
                    u,
                    getattr(args, "text", None),
                    getattr(args, "link", None),
                    getattr(args, "images", None) or [],
                    cfg,
                    fast,
                    expected_i_user=expected_i_user,
                ),
            )
        else:
            ok = False
        if ok:
            increment_state(state, args.action)
            done += 1
            tag_part = f" {tag}" if tag else ""
            out_target = "My Wall" if (args.action == "publish" and url == "@wall") else url
            log(f"OK  {args.action}{tag_part}: {out_target}{suffix}{preview}")
        if i < len(targets) - 1:
            wait_s = random.uniform(cfg["delay_min"], cfg["delay_max"])
            log(f"Waiting {wait_s:.1f}s before next link{suffix}...")
            await asyncio.sleep(wait_s)
    log(f"Done{suffix}. Succeeded: {done}/{len(targets)} | Today's total {args.action}: "
        f"{state['counts'].get(args.action, 0)}")


async def open_account_menu(page, fast):
    await goto(page, "https://www.facebook.com/", fast, check_identity=False)
    await page.get_by_role("button", name=re.compile(r"^Account", re.I)).first.click()
    await page.get_by_role("button", name=re.compile(r"^(Switch to |See all profiles)")).first.wait_for(timeout=10000)


_IGNORE_PROFILE_LABELS = {
    "create page",
    "create new profile",
    "switch accounts",
    "see all pages",
    "see all profiles",
}


async def _grab_profiles(page, names):
    for b in await page.get_by_role("button", name=SWITCH_RE).all():
        m = SWITCH_RE.match(await b.get_attribute("aria-label") or "")
        if m and m.group(1) not in names:
            names.append(m.group(1))

    stale = 0
    for _ in range(25):
        before_len = len(names)
        res = await page.evaluate("""() => {
            const back = document.querySelector('[role="button"][aria-label="Back to previous menu"]');
            const dlg = back ? back.closest('[role="dialog"]') : null;
            if (!dlg) return {items: [], scrolled: false};
            const items = [];
            for (const li of dlg.querySelectorAll('[role="listitem"]')) {
                const btn = li.querySelector('[role="button"]');
                if (!btn) continue;
                const aria = (btn.getAttribute('aria-label') || '').trim();
                if (!aria || /currently selected/i.test(aria)) continue;
                if (/^Switch to /i.test(aria)) {
                    items.push(aria.replace(/^Switch to /i, '').trim());
                    continue;
                }
                const lines = (li.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                const name = lines[0] || aria.replace(/,\\s*\\d+\\s+notifications?$/i, '').trim();
                if (name) items.push(name);
            }
            let scrolled = false;
            for (const el of dlg.querySelectorAll('div')) {
                if (el.scrollHeight > el.clientHeight + 20 && el.scrollTop + el.clientHeight < el.scrollHeight - 5) {
                    el.scrollTop = el.scrollHeight;
                    scrolled = true;
                }
            }
            return {items, scrolled};
        }""")
        for n in res.get("items") or []:
            if n and n.lower() not in _IGNORE_PROFILE_LABELS and n not in names:
                names.append(n)
        if not res.get("scrolled"):
            break
        stale = 0 if len(names) > before_len else stale + 1
        if stale >= 2:
            break
        await page.wait_for_timeout(600)


def _record_profile(names, id_map, name, pid):
    if not name or name.lower() in _IGNORE_PROFILE_LABELS:
        return
    pid = str(pid) if pid else None
    if name not in names:
        names.append(name)
        if id_map is not None and pid:
            id_map[name] = pid
        return
    if id_map is None or not pid:
        return
    existing = id_map.get(name)
    if not existing:
        id_map[name] = pid
    elif existing != pid:
        alt = f"{name} ({pid[-4:]})"
        if alt in names and id_map.get(alt) != pid:
            alt = f"{name} ({pid})"
        if alt not in names:
            names.append(alt)
        id_map[alt] = pid


def _extract_pages_conn(data):
    if not isinstance(data, dict):
        return None
    viewer = (data.get("data") or {}).get("viewer") or {}
    actor = viewer.get("actor") or {}
    conn = actor.get("additional_profiles_with_biz_tools")
    if isinstance(conn, dict) and isinstance(conn.get("edges"), list):
        return conn
    return None


def _parse_gql_chunks(raw):
    cleaned = (raw or "").lstrip()
    if cleaned.startswith("for (;;);"):
        cleaned = cleaned[9:].lstrip()
    if not cleaned:
        return []
    try:
        obj = json.loads(cleaned)
        return [obj] if isinstance(obj, dict) else []
    except json.JSONDecodeError:
        chunks = []
        for line in cleaned.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    chunks.append(obj)
            except json.JSONDecodeError:
                continue
        return chunks


def _extract_pages_conn_from_raw(raw):
    for chunk in _parse_gql_chunks(raw):
        conn = _extract_pages_conn(chunk)
        if conn is not None:
            return conn
    return None


def _ingest_pages_conn(conn, names, id_map):
    added = 0
    for edge in conn.get("edges") or []:
        node = edge.get("node") if isinstance(edge, dict) else None
        if not isinstance(node, dict):
            continue
        name = (node.get("name") or "").strip()
        prof_plus = node.get("if_viewer_can_login_as_profile_plus")
        pid = (prof_plus.get("id") if isinstance(prof_plus, dict) else None) or node.get("id")
        before = len(names)
        _record_profile(names, id_map, name, pid)
        if len(names) > before:
            added += 1
    return added


async def _grab_your_pages(page, fast, names, id_map=None):
    import urllib.parse

    try:
        await goto(page, "https://www.facebook.com/pages/?category=your_pages", fast, check_identity=False)
        await page.wait_for_timeout(1500)
    except Exception:
        return

    async def _scrape_dom():
        items = await page.evaluate("""() => {
            const main = document.querySelector('[role="main"]') || document;
            const out = [];
            for (const a of main.querySelectorAll('a[aria-label^="Profile picture for "]')) {
                const name = (a.getAttribute('aria-label') || '').replace(/^Profile picture for /i, '').trim();
                const href = a.href || '';
                const m = href.match(/[?&]id=(\\d+)/);
                if (name) out.push({name, id: m ? m[1] : null});
            }
            return out;
        }""")
        for item in items or []:
            _record_profile(names, id_map, item.get("name"), item.get("id"))

    await _scrape_dom()

    load_more = page.get_by_role("button", name=re.compile(r"^Load More$", re.I))
    if not await load_more.count():
        return

    captured = {}

    async def _on_resp(resp):
        if "/api/graphql" not in resp.url or captured:
            return
        try:
            pd = resp.request.post_data or ""
            qs = urllib.parse.parse_qs(pd)
            fn = qs.get("fb_api_req_friendly_name", [""])[0]
            txt = await resp.text()
            if "additional_profiles_with_biz_tools" in txt or "PagesList" in fn:
                conn = _extract_pages_conn_from_raw(txt)
                if conn is not None:
                    captured["post_data"] = pd
                    captured["conn"] = conn
        except Exception:
            pass

    page.on("response", _on_resp)
    try:
        await load_more.first.scroll_into_view_if_needed()
        await load_more.first.click()
        for _ in range(20):
            if captured:
                break
            await page.wait_for_timeout(200)
    except Exception:
        pass
    finally:
        page.remove_listener("response", _on_resp)

    if captured:
        conn = captured["conn"]
        _ingest_pages_conn(conn, names, id_map)
        pinfo = conn.get("page_info") or {}
        cursor = pinfo.get("end_cursor")
        has_next = bool(pinfo.get("has_next_page") and cursor)
        batch_size = 100
        last_logged = len(names)
        for _ in range(150):
            if not has_next or not cursor:
                break
            res = await page.evaluate("""async ([pd, cur, cnt]) => {
                try {
                    const params = new URLSearchParams(pd);
                    const vars = JSON.parse(params.get('variables') || '{}');
                    vars.cursor = cur;
                    if (cnt) vars.count = cnt;
                    params.set('variables', JSON.stringify(vars));
                    const r = await fetch('/api/graphql/', {
                        method: 'POST',
                        credentials: 'include',
                        headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                        body: params.toString(),
                    });
                    return {ok: r.ok, text: await r.text()};
                } catch (e) {
                    return {ok: false, text: String(e)};
                }
            }""", [captured["post_data"], cursor, batch_size])
            conn = None
            if res.get("ok"):
                try:
                    conn = _extract_pages_conn_from_raw(res.get("text", ""))
                except Exception:
                    conn = None
            if conn is None and batch_size > 20:
                batch_size = 20
                continue
            if conn is None:
                break
            _ingest_pages_conn(conn, names, id_map)
            pinfo = conn.get("page_info") or {}
            next_cursor = pinfo.get("end_cursor")
            has_next = bool(pinfo.get("has_next_page") and next_cursor and next_cursor != cursor)
            cursor = next_cursor
            if len(names) - last_logged >= 100:
                log(f"Discovering pages... {len(names)} found so far")
                last_logged = len(names)
        return

    for _ in range(200):
        await _scrape_dom()
        if not await load_more.count():
            break
        try:
            await load_more.first.scroll_into_view_if_needed()
            await load_more.first.click(timeout=5000)
            await page.wait_for_timeout(1500)
        except Exception:
            break
    await _scrape_dom()


async def _expand_all_profiles(page):
    btn = page.get_by_role("button", name=re.compile(r"^See all profiles\b", re.I))
    if await btn.count():
        await btn.first.click()
        try:
            await page.locator('[role="button"][aria-label="Back to previous menu"]').first.wait_for(timeout=5000)
        except PWTimeout:
            pass
        await page.wait_for_timeout(800)
        return True
    return False


async def list_profiles(page, fast, keep_open=False, id_map=None):
    await open_account_menu(page, fast)
    await page.wait_for_timeout(1500)
    names = []
    await _grab_profiles(page, names)
    if await _expand_all_profiles(page):
        await _grab_profiles(page, names)
    if not keep_open:
        await page.keyboard.press("Escape")
        await _grab_your_pages(page, fast, names, id_map=id_map)
    return names


async def _click_in_panel(page, name):
    low = name.strip().lower()
    dlg_loc = page.locator('[role="dialog"]').filter(
        has=page.locator('[role="button"][aria-label="Back to previous menu"]')
    )
    if await dlg_loc.count():
        dlg = dlg_loc.first
        for li in await dlg.locator('[role="listitem"]').all():
            btn = li.locator('[role="button"]').first
            if not await btn.count():
                continue
            aria = (await btn.get_attribute("aria-label") or "").strip()
            if not aria or "currently selected" in aria.lower():
                continue
            lines = [s.strip() for s in (await li.inner_text()).splitlines() if s.strip()]
            cand = lines[0] if lines else aria
            if cand.lower() == low or aria.lower() == low or aria.lower().startswith(low + ","):
                await btn.scroll_into_view_if_needed()
                await btn.click()
                return True
    width = page.viewport_size["width"]
    for el in await page.get_by_text(name, exact=True).all():
        try:
            box = await el.bounding_box()
        except Exception:
            continue
        if box and box["x"] > width * 0.6:
            await el.click()
            return True
    return False


async def ui_switch_profile(page, name, fast, store, menu_open=False):
    before_ids = [c["value"] for c in await page.context.cookies() if c["name"] == "i_user"]
    if not menu_open:
        await open_account_menu(page, fast)
        await page.wait_for_timeout(1500)
    pat = re.compile(r"^Switch to " + re.escape(name) + r"$", re.I)
    btn = page.get_by_role("button", name=pat)
    clicked = False
    if await btn.count():
        try:
            await btn.first.click(timeout=3000)
            clicked = True
        except (PWTimeout, PWError):
            pass
    if not clicked:
        await _expand_all_profiles(page)
        clicked = await _click_in_panel(page, name)
    if not clicked:
        await shot(page, "switch_fail")
        raise RuntimeError(f"Profile/Page '{name}' not found. Run:  python fb.py profiles")
    deadline = time.time() + 8
    ids = before_ids
    while time.time() < deadline:
        await page.wait_for_timeout(300)
        ids = [c["value"] for c in await page.context.cookies() if c["name"] == "i_user"]
        if ids != before_ids:
            break
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except PWError:
        pass
    await page.wait_for_timeout(1500)
    if ids:
        key = set_profile_id(store, name, ids[0])
    else:
        key, _ = lookup_profile(store, name)
    log(f"Acting as: {key}" + (f" (id {ids[0]}, cached)" if ids else ""))
    return ids[0] if ids else None


def _clone_args(args, urls, overrides=None):
    data = dict(vars(args))
    if urls is not None:
        data["url"] = list(urls)
    if overrides:
        data.update(overrides)
    return argparse.Namespace(**data)


def _unpack_job(job):
    if len(job) == 3:
        return job[0], job[1], job[2]
    return job[0], job[1], None


def _job_has_comment(args, overrides):
    if getattr(args, "comments", None):
        return True
    if args.action == "comment":
        return True
    if args.action == "post":
        c = overrides.get("comment") if overrides and "comment" in overrides else getattr(args, "comment", None)
        return bool(c)
    return False


async def run_parallel_profiles(browser, jobs, args, cfg, cookies, state, store, fast):
    cached = []
    uncached = []
    for job in jobs:
        profile_name, urls, overrides = _unpack_job(job)
        if profile_name is None:
            cached.append((None, None, "Main Profile", urls, overrides))
        else:
            key, pid = lookup_profile(store, profile_name)
            if pid:
                cached.append((profile_name, pid, f"{key} (id {pid})", urls, overrides))
            else:
                uncached.append((profile_name, urls, overrides))

    raw_comments = getattr(args, "comments", None)
    comment_queue = [(i + 1, txt) for i, txt in enumerate(raw_comments)] if raw_comments else None
    raw_plan = getattr(args, "plan", None) if args.action == "publish" else None
    raw_texts = getattr(args, "texts", None) if args.action == "publish" else None
    if raw_plan:
        publish_queue = [
            (
                i + 1,
                it.get("text"),
                it.get("link") if it.get("link") is not None else getattr(args, "link", None),
                list(it.get("images") or []),
            )
            for i, it in enumerate(raw_plan)
        ]
    elif raw_texts:
        publish_queue = [
            (i + 1, txt, getattr(args, "link", None), list(getattr(args, "images", None) or []))
            for i, txt in enumerate(raw_texts)
        ]
    else:
        publish_queue = None

    def _assign_job(urls, overrides):
        if publish_queue is not None:
            if overrides and "publish_items" in overrides:
                items = overrides.get("publish_items") or []
                return (overrides if items else None), False
            if not publish_queue:
                return None, False
            target_urls = list(urls or ["@wall"])
            items = []
            for u in target_urls:
                if not publish_queue:
                    break
                q_num, q_text, q_link, q_imgs = publish_queue.pop(0)
                items.append((u, q_num, q_text, q_link, q_imgs))
            if not items:
                return None, False
            ov = dict(overrides or {})
            ov["publish_items"] = items
            return ov, False
        if comment_queue is None:
            return overrides, _job_has_comment(args, overrides)
        if overrides and "comment_num" in overrides:
            has_c = bool(overrides.get("comment") if args.action == "post" else overrides.get("text"))
            return overrides, has_c
        ov = dict(overrides or {})
        if comment_queue:
            q_num, q_text = comment_queue.pop(0)
            if args.action == "post":
                ov["comment"] = q_text
            else:
                ov["text"] = q_text
            ov["comment_num"] = q_num
            return ov, True
        if args.action == "post":
            ov["comment"] = None
            ov["comment_num"] = None
            if not getattr(args, "react", None):
                return None, False
            return ov, False
        return None, False

    c_lo, c_hi = get_comment_delay(cfg)
    p_lo, p_hi = get_profile_delay(cfg)
    j_lo, j_hi = get_join_delay(cfg)
    pub_lo, pub_hi = get_post_delay(cfg)
    has_comments = bool(comment_queue) or any(_job_has_comment(args, item[4]) for item in cached) or any(
        _job_has_comment(args, ov) for _, _, ov in uncached
    )
    is_join_batch = args.action == "join"
    is_publish_batch = args.action == "publish"
    if len(cached) > 1:
        random.shuffle(cached)

    stop_event = asyncio.Event()
    rejected = []

    async def _exec_one(profile_name, pid, label, urls, overrides):
        if stop_event.is_set():
            return False
        t0 = time.perf_counter()
        ctx, page = await new_profile_context(
            browser, cookies, fast, i_user=pid, allow_images=is_publish_batch
        )
        ms = (time.perf_counter() - t0) * 1000
        log(f"Acting as: {label} (context ready in {ms:.0f}ms)")
        job_args = _clone_args(args, urls, overrides)
        try:
            await execute(page, job_args, cfg, state, fast, label=label, expected_i_user=pid)
            return True
        except IdentityRejectedError:
            if profile_name is not None:
                set_profile_id(store, profile_name, None)
                saved_ov = dict(overrides or {})
                if hasattr(job_args, "publish_items"):
                    saved_ov["publish_items"] = job_args.publish_items
                rejected.append((profile_name, urls, saved_ov if saved_ov else overrides))
            return False
        except RateLimitError as e:
            if not stop_event.is_set():
                stop_event.set()
                log(f"STOP: {e} — halting remaining profiles to protect account.")
                await shot(page, "rate_limit_stop")
            return False
        except Exception as e:
            log(f"FAIL profile '{label}': {type(e).__name__}: {str(e)[:200]}")
            await shot(page, "profile_fail")
            if "checkpoint" in str(e).lower():
                stop_event.set()
            return True
        finally:
            await ctx.close()

    ran_any = False
    prev_had_comment = False

    if cached:
        if has_comments or is_join_batch or is_publish_batch:
            # Strict sequential execution with slow human pacing for comments, group joins, and publishing
            for profile_name, pid, label, urls, overrides in cached:
                if stop_event.is_set():
                    break
                assigned_ov, this_has_comment = _assign_job(urls, overrides)
                if assigned_ov is None and (comment_queue is not None or publish_queue is not None):
                    continue
                if ran_any:
                    if is_publish_batch:
                        wait_s = random.uniform(pub_lo, pub_hi)
                        log(f"Safe post cooldown: waiting {wait_s:.1f}s before next profile...")
                    elif is_join_batch:
                        wait_s = random.uniform(j_lo, j_hi)
                        log(f"Safe join cooldown: waiting {wait_s:.1f}s before next profile...")
                    elif prev_had_comment and this_has_comment:
                        wait_s = random.uniform(c_lo, c_hi)
                        log(f"Safe comment cooldown: waiting {wait_s:.1f}s before next comment...")
                    else:
                        wait_s = random.uniform(p_lo, p_hi)
                    await asyncio.sleep(wait_s)
                    if stop_event.is_set():
                        break
                did_run = await _exec_one(profile_name, pid, label, urls, assigned_ov)
                if did_run:
                    ran_any = True
                    prev_had_comment = this_has_comment
        else:
            # Controlled concurrency with staggered launches so contexts never burst together
            max_par = get_max_parallel_contexts(cfg)
            sem = asyncio.Semaphore(max_par)
            start_gate = asyncio.Lock()
            launched = 0

            async def _run_staggered(item):
                nonlocal launched
                async with sem:
                    if stop_event.is_set():
                        return
                    async with start_gate:
                        if stop_event.is_set():
                            return
                        if launched > 0 and p_hi > 0:
                            gap = random.uniform(p_lo, p_hi)
                            await asyncio.sleep(gap)
                        launched += 1
                    await _exec_one(*item)

            await asyncio.gather(*[_run_staggered(item) for item in cached])
            ran_any = True

    sequential = uncached + rejected
    if sequential and not stop_event.is_set():
        if len(sequential) > 1:
            random.shuffle(sequential)
        ctx, page = await new_profile_context(
            browser, cookies, fast, i_user=None, allow_images=is_publish_batch
        )
        try:
            for profile_name, urls, overrides in sequential:
                if stop_event.is_set():
                    break
                assigned_ov, this_has_comment = _assign_job(urls, overrides)
                if assigned_ov is None and (comment_queue is not None or publish_queue is not None):
                    continue
                if ran_any:
                    if is_publish_batch:
                        wait_s = random.uniform(pub_lo, pub_hi)
                        log(f"Safe post cooldown: waiting {wait_s:.1f}s before next profile...")
                    elif is_join_batch:
                        wait_s = random.uniform(j_lo, j_hi)
                        log(f"Safe join cooldown: waiting {wait_s:.1f}s before next profile...")
                    elif prev_had_comment and this_has_comment:
                        wait_s = random.uniform(c_lo, c_hi)
                        log(f"Safe comment cooldown: waiting {wait_s:.1f}s before next comment...")
                    else:
                        wait_s = random.uniform(p_lo, p_hi)
                    await asyncio.sleep(wait_s)
                    if stop_event.is_set():
                        break
                try:
                    pid = await ui_switch_profile(page, profile_name, fast, store, menu_open=False)
                    job_args = _clone_args(args, urls, assigned_ov)
                    label = f"{profile_name} (id {pid})" if pid else profile_name
                    await execute(page, job_args, cfg, state, fast, label=label, expected_i_user=pid)
                    ran_any = True
                    prev_had_comment = this_has_comment
                except RateLimitError as e:
                    stop_event.set()
                    log(f"STOP: {e} — halting remaining profiles to protect account.")
                    await shot(page, "rate_limit_stop")
                    break
                except Exception as e:
                    log(f"FAIL profile '{profile_name}': {type(e).__name__}: {str(e)[:200]}")
                    await shot(page, "profile_fail")
                    if "checkpoint" in str(e).lower():
                        stop_event.set()
                        break
        finally:
            await ctx.close()