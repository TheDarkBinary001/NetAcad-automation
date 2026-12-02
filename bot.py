import re
import time
import quiz_test as qt
from playwright.sync_api import sync_playwright

# ---------- what to run ----------
MODULES = [14,15]                 # "all", or a list/range, e.g. [4] or [4, 5, 6] or range(4, 9)
SKIP_MODULES = [1,2,3,4]               # modules to leave out, e.g. [1, 2]
QUIZ_TITLE_KEYWORDS = ("Check Your Understanding", "Quiz", "Exam")
RETAKE_COMPLETED = False        # True = reset and redo quizzes that already show a result

# ---------- speed knobs ----------
DEFAULT_TIMEOUT_MS = 5000
SIDEBAR_MAX_X_FRAC = 0.20       # element must START in the left 20% of the window to count as sidebar
EXPAND_TIMEOUT = 3.0
EXPAND_RETRIES = 3
HEADER_SETTLE = 0.15
ITEM_LOAD_TIMEOUT = 2.0
ITEM_SETTLE = 0.3
POLL = 0.1

MODULE_SEL = r"text=/^Module \d+:/"               # "Module 3: Protocols and Models"
ITEM_SEL = r"text=/^\d+\.\d+\./"                  # headers ("3.2. Protocols") and items ("3.2.4 ...")
MODULE_RE = re.compile(r"^Module (\d+):")
ITEM_RE = re.compile(r"^(\d+\.\d+\.\d+)")
HEADER_RE = re.compile(r"^(\d+\.\d+\.)(?!\d)")

_JS_COMMON = r"""
const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden'
        && (el.offsetParent !== null || cs.position === 'fixed');
};
const textOf = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
"""

STATE_JS = "(els, a) => {" + _JS_COMMON + r"""
    const vw = window.innerWidth;
    return els.filter(el => isVisible(el) && el.getBoundingClientRect().left < vw * a.maxX)
              .map(textOf);
}"""

CLICK_JS = "(els, a) => {" + _JS_COMMON + r"""
    const vw = window.innerWidth;
    const re = new RegExp(a.pattern);
    for (const el of els) {
        if (!isVisible(el)) continue;
        if (el.getBoundingClientRect().left >= vw * a.maxX) continue;
        if (!re.test(textOf(el))) continue;
        el.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
        const r = el.getBoundingClientRect();
        return {x: r.left + r.width / 2, y: r.top + r.height / 2};
    }
    return null;
}"""


# ---------- sidebar helpers ----------
def key_pattern(key):
    return "^" + re.escape(key) + r"(?!\d)"


def num_key(k):
    return [int(x) for x in k.strip(".").split(".")]


def sidebar_state(page):
    """One browser call -> (headers, items). headers: {'3.2.': text}, items: {'3.2.4': text}."""
    try:
        texts = page.locator(ITEM_SEL).evaluate_all(STATE_JS, {"maxX": SIDEBAR_MAX_X_FRAC})
    except Exception as e:
        print(f"  [Sidebar] state read failed: {str(e)[:80]}")
        return {}, {}
    headers, items = {}, {}
    for t in texts:
        m = ITEM_RE.match(t)
        if m:
            items.setdefault(m.group(1), t)
            continue
        h = HEADER_RE.match(t)
        if h:
            headers.setdefault(h.group(1), t)
    return headers, items


def sidebar_modules(page):
    """{3: 'Module 3: Protocols and Models', ...} for every module header visible in the sidebar."""
    try:
        texts = page.locator(MODULE_SEL).evaluate_all(STATE_JS, {"maxX": SIDEBAR_MAX_X_FRAC})
    except Exception as e:
        print(f"  [Sidebar] module read failed: {str(e)[:80]}")
        return {}
    mods = {}
    for t in texts:
        m = MODULE_RE.match(t)
        if m:
            mods.setdefault(int(m.group(1)), t)
    return mods


def click_sidebar(page, locator, pattern, settle=False):
    """Scroll the matching sidebar element into view and click it.
    settle=True re-reads the position after a short wait, so a header that is still
    sliding (accordion animation) is clicked where it ends up."""
    args = {"pattern": pattern, "maxX": SIDEBAR_MAX_X_FRAC}
    try:
        pos = locator.evaluate_all(CLICK_JS, args)
        if pos and settle:
            qt.safe_sleep(HEADER_SETTLE)
            pos = locator.evaluate_all(CLICK_JS, args) or pos
    except Exception as e:
        print(f"  [Sidebar] click lookup failed: {str(e)[:80]}")
        return False
    if not pos:
        return False
    page.mouse.click(pos["x"], pos["y"])
    return True


def module_open(page, n):
    headers, _ = sidebar_state(page)
    return any(k.startswith(f"{n}.") for k in headers)


def ensure_module_open(page, n):
    if module_open(page, n):
        return True
    print(f"  Expanding Module {n}...")
    if not click_sidebar(page, page.locator(MODULE_SEL), rf"^Module {n}:", settle=True):
        print(f"  [!] 'Module {n}' header not visible in the sidebar")
        return False
    if qt.wait_until(lambda: module_open(page, n), timeout=EXPAND_TIMEOUT, interval=POLL):
        return True
    print(f"  [!] Module {n} still collapsed after clicking its header")
    return False


def module_sections(headers, n):
    return sorted((k for k in headers if k.startswith(f"{n}.")), key=num_key)


def section_entries(items, prefix):
    found = [(k, t) for k, t in items.items() if k.startswith(prefix)]
    found.sort(key=lambda kt: num_key(kt[0]))
    return found


def ensure_section_open(page, n, prefix):
    """Returns [(key, title)] for the section, expanding it only if collapsed.
    None = header not found. [] = could not open it."""
    headers, items = sidebar_state(page)
    if prefix not in headers:
        return None
    entries = section_entries(items, prefix)
    if entries:
        print(f"  '{prefix}' already expanded")
        return entries

    opened = lambda: section_entries(sidebar_state(page)[1], prefix)
    for attempt in range(1, EXPAND_RETRIES + 1):
        print(f"  Expanding '{prefix}'..." + (f" (attempt {attempt})" if attempt > 1 else ""))
        if not click_sidebar(page, page.locator(ITEM_SEL), key_pattern(prefix), settle=True):
            return []
        entries = qt.wait_until(opened, timeout=EXPAND_TIMEOUT, interval=POLL)
        if entries:
            return entries

        # Re-check before retrying so a section that opened late isn't toggled shut again
        headers, items = sidebar_state(page)
        entries = section_entries(items, prefix)
        if entries:
            return entries
        if not any(k.startswith(f"{n}.") for k in headers):
            ensure_module_open(page, n)
    print(f"  [!] '{prefix}' would not open after {EXPAND_RETRIES} attempts")
    return []


def wait_for_item(page, key):
    """Wait until the tab title shows the clicked item's number, then a short settle."""
    ok = qt.wait_until(lambda: key in page.title(), timeout=ITEM_LOAD_TIMEOUT, interval=POLL)
    if not ok:
        print(f"     [note] title didn't change to {key} within {ITEM_LOAD_TIMEOUT}s — continuing")
    qt.safe_sleep(ITEM_SETTLE)


# ---------- quiz hand-off ----------
def wait_for_quiz_frame(page, timeout=10):
    def probe():
        for frame in reversed(page.frames):
            try:
                if frame.locator(qt.FRAME_SEL).count() > 0:
                    return frame
            except Exception:
                continue
        return None
    return qt.wait_until(probe, timeout=timeout, interval=0.25)


def completed_reason(frame):
    """Why this quiz looks already attempted, or None if it's fresh."""
    try:
        body = frame.inner_text("body").lower()
    except Exception:
        body = ""
    if "passed the exam" in body:
        return "page says 'passed the exam'"
    if "you have scored" in body:
        return "page shows a score"
    if qt.find_visible(frame.locator(", ".join(qt.RESET_SELS))) is not None:
        return "Reset button visible"
    return None


def report_result(frame):
    def hits():
        try:
            lines = frame.evaluate(qt.WALK_JS)
        except Exception:
            return None
        return [l for l in lines if re.search(r"score|pass|fail|%|result", l, re.I)] or None

    found = qt.wait_until(hits, timeout=3.0, interval=0.2)
    if not found:
        print("     [Result] No score text found on screen")
        return
    for l in found[:6]:
        print(f"     [Result] {l[:120]}")


def run_quiz_solver(page):
    """Calls quiz_test.solve_quiz_on_page; falls back to _quiz_loop if quiz_test.py is an older version."""
    fn = getattr(qt, "solve_quiz_on_page", None)
    if fn:
        return fn(page)
    print("     [!] quiz_test.py has no solve_quiz_on_page — using _quiz_loop directly")
    try:
        qt._quiz_loop(page)
        return True
    except KeyboardInterrupt:
        raise
    except Exception as e:
        print(f"     [!] quiz_test._quiz_loop crashed: {e}")
        return False


def solve_quiz(page, title):
    """Returns 'solved', 'errors', 'skipped' or 'noframe'."""
    print(f"     [Quiz] Inspecting '{title}'...")
    frame = wait_for_quiz_frame(page)
    if not frame:
        print("     [Quiz] No quiz frame found. Moving on.")
        return "noframe"

    reason = completed_reason(frame)
    if reason and not RETAKE_COMPLETED:
        print(f"     [Quiz] Skipping — already attempted ({reason}). Set RETAKE_COMPLETED = True to redo.")
        report_result(frame)
        return "skipped"

    print("     [Quiz] Handing off to quiz_test...")
    ok = run_quiz_solver(page)
    print(f"     [Quiz] quiz_test finished ({'ok' if ok else 'with errors'})")

    frame = wait_for_quiz_frame(page, timeout=3) or frame
    report_result(frame)
    return "solved" if ok else "errors"


# ---------- module walker ----------
def pick_modules(found):
    nums = sorted(found)
    if MODULES != "all":
        wanted = set(MODULES)
        missing = sorted(wanted - set(nums))
        if missing:
            print(f"  [!] Requested module(s) not found in the sidebar: {missing}")
        nums = [n for n in nums if n in wanted]
    return [n for n in nums if n not in set(SKIP_MODULES)]


def run_module(page, n, stats):
    t_mod = time.time()
    print(f"\n{'=' * 60}\n MODULE {n}\n{'=' * 60}")
    if not ensure_module_open(page, n):
        print(f"[!] Could not open Module {n} — skipping it")
        stats["modules_failed"].append(n)
        return

    headers, _ = sidebar_state(page)
    prefixes = module_sections(headers, n)
    print(f"  {len(prefixes)} section(s): {', '.join(prefixes)}")

    for prefix in prefixes:
        qt.check_abort()
        t_sec = time.time()

        if not ensure_module_open(page, n):
            break

        entries = ensure_section_open(page, n, prefix)
        if entries is None:
            continue
        print(f"\n--- Mini-module '{prefix}' --- ({len(entries)} sub-module(s))")
        if not entries:
            print("  No sub-modules found — skipping")
            continue

        for key, title in entries:
            qt.check_abort()
            t_item = time.time()
            loc = page.locator(ITEM_SEL)

            if not click_sidebar(page, loc, key_pattern(key)):
                ensure_module_open(page, n)
                ensure_section_open(page, n, prefix)
                if not click_sidebar(page, loc, key_pattern(key)):
                    print(f"  [!] Could not find {key} in the sidebar — skipping")
                    continue

            wait_for_item(page, key)
            print(f"  -> {title}  ({time.time() - t_item:.1f}s)")

            if any(k in title for k in QUIZ_TITLE_KEYWORDS):
                try:
                    stats[solve_quiz(page, title)] += 1
                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    stats["errors"] += 1
                    print(f"     [Quiz] Error on '{title}': {e} — continuing to next item")

        print(f"  Section '{prefix}' done in {time.time() - t_sec:.1f}s")

    print(f"\n  Module {n} done in {time.time() - t_mod:.0f}s")


def main():
    print("=================================================================")
    print(" TIP: Slam your mouse to the TOP-LEFT CORNER (0,0) anytime to STOP")
    print("=================================================================\n")
    if not qt.verify_api_key():
        print("[!] Fix the Gemini API key first. Aborting before touching any quiz.")
        return
    print("[1/3] Connecting to debug Chrome on port 9222...")

    t_start = time.time()
    stats = {"solved": 0, "skipped": 0, "errors": 0, "noframe": 0, "modules_failed": []}

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(qt.CDP_URL)
        context = browser.contexts[0]

        page = next((tab for tab in context.pages if "netacad.com" in tab.url), context.pages[0])
        page.bring_to_front()
        page.set_default_timeout(DEFAULT_TIMEOUT_MS)
        print(f"[2/3] Active tab: {page.title()}")

        found = sidebar_modules(page)
        if not found:
            print("[!] No 'Module N:' headers found in the sidebar. Is the Course Outline tab open?")
            return
        targets = pick_modules(found)
        print(f"[3/3] Modules in sidebar: {sorted(found)}")
        print(f"      Will run: {targets}")

        for n in targets:
            qt.check_abort()
            run_module(page, n, stats)

    print(f"\n{'=' * 60}")
    print(f"[FINISHED] {len(targets)} module(s) in {time.time() - t_start:.0f}s")
    print(f"  Quizzes solved: {stats['solved']} | skipped (already attempted): {stats['skipped']} | "
          f"errors: {stats['errors']} | no frame: {stats['noframe']}")
    if stats["modules_failed"]:
        print(f"  Modules that would not open: {stats['modules_failed']}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt as e:
        print(f"\n[STOPPED] Program stopped by user: {e}")