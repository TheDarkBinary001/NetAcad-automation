import re
import time
import quiz_test as qt
from playwright.sync_api import sync_playwright

# ---------- what to run ----------
MODULES = [15,16,17]                 # "all", or a list/range, e.g. [4] or [4, 5, 6] or range(4, 9)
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
# ---------- step tabs ("Step 1. FIN", "Step 2. ACK", ...) ----------
CLICK_STEPS = True              # click every "Step N" tab on a page before moving to the next item
CLICK_STEPS = True              # click every tab on a page before moving to the next item
STEP_WAIT = 0.5                 # how long to wait for tabs to appear (pages without tabs cost this much)
STEP_STALE_WAIT = 1.5           # if the tabs equal the previous page's tabs, wait this long for the page to refresh
STEP_DELAY = 0.5                # pause after each tab click so its content can load
STEP_WAIT = 0.5                 # how long to wait for tabs to appear on a page (pages without them cost this much)
STEP_DELAY = 0.5                # pause after each tab click so its content can load
MODULE_SEL = r"text=/^Module \d+:/"               # "Module 3: Protocols and Models"
ITEM_SEL = r"text=/^\d+\.\d+\./"                  # headers ("3.2. Protocols") and items ("3.2.4 ...")
MODULE_RE = re.compile(r"^Module (\d+):")
ITEM_RE = re.compile(r"^(\d+\.\d+\.\d+)")
HEADER_RE = re.compile(r"^(\d+\.\d+\.)(?!\d)")
#----------- Other stuff ------------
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

# ---------- tabbed pages ("Select each tab...", "Click each button...") ----------


# Finds the tab row by anchoring on the instruction line ("Select each tab...", "Click each button...").
# Only the instruction that is really on screen counts, and only a tab row right below it,
# so pages that are pre-loaded off-screen are ignored. Tabs are tagged with data-bot-tab.
STEP_JS = r"""(arg) => {
    const INSTR = /(select|click|tap)\s+(on\s+)?(each|every)\s+(tab|button|step|item)/i;
    const vw = window.innerWidth, vh = window.innerHeight;

    const roots = [];
    (function collect(root) {
        roots.push(root);
        for (const el of root.querySelectorAll('*')) if (el.shadowRoot) collect(el.shadowRoot);
    })(document);
    const all = [];
    for (const r of roots) for (const el of r.querySelectorAll('*')) all.push(el);

    const textOf = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    const parentOf = n => n.parentNode || n.host || null;
    const inside = (el, hit) => { for (let n = hit; n; n = parentOf(n)) if (n === el) return true; return false; };
    const deepHit = (x, y) => {
        let el = document.elementFromPoint(x, y);
        while (el && el.shadowRoot) {
            const inner = el.shadowRoot.elementFromPoint(x, y);
            if (!inner || inner === el) break;
            el = inner;
        }
        return el;
    };
    const onTop = el => {
        const r = el.getBoundingClientRect();
        const x = r.left + r.width / 2, y = r.top + r.height / 2;
        if (r.width <= 0 || r.height <= 0 || x < 0 || y < 0 || x > vw || y > vh) return false;
        const hit = deepHit(x, y);
        return !!hit && inside(el, hit);
    };

    // 1. the instruction line that is really visible
    const instrs = all.filter(el => {
        const t = textOf(el);
        if (!INSTR.test(t) || t.length > 200) return false;
        for (const c of el.children) if (INSTR.test(textOf(c))) return false;
        return true;
    }).filter(onTop);
    if (!instrs.length) return [];
    instrs.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
    const ir = instrs[0].getBoundingClientRect();

    // 2. clickable things in a band just below it
    const clickable = el => {
        const role = (el.getAttribute('role') || '').toLowerCase();
        if (role === 'tab' || role === 'button') return true;
        if (el.tagName === 'BUTTON' || el.tagName === 'A' || el.tagName === 'LI') return true;
        return getComputedStyle(el).cursor === 'pointer';
    };
    let cands = all.filter(el => {
        if (!clickable(el)) return false;
        const r = el.getBoundingClientRect();
        const t = textOf(el);
        return t.length > 0 && t.length <= 60 && r.width >= 50 && r.height >= 24 && r.height <= 150
            && r.top >= ir.bottom - 4 && r.top <= ir.bottom + 170
            && r.left >= ir.left - 60 && r.right <= vw + 2;
    });
    const set = new Set(cands);
    cands = cands.filter(el => { for (let n = parentOf(el); n; n = parentOf(n)) if (set.has(n)) return false; return true; });

    // 3. the nearest row with 2+ items = the tabs
    cands.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
    const groups = [];
    for (const el of cands) {
        const top = el.getBoundingClientRect().top;
        const g = groups.find(g => Math.abs(g.top - top) <= 6);
        if (g) g.els.push(el); else groups.push({top, els: [el]});
    }
    const row = groups.find(g => g.els.length >= 2);
    if (!row) return [];
    const tabs = row.els
        .sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left)
        .filter(el => { const r = el.getBoundingClientRect(); return (r.top + r.height / 2 > vh) || onTop(el); });
    if (tabs.length < 2) return [];
    return tabs.map((el, i) => { el.setAttribute('data-bot-tab', arg.scan + ':' + i); return {i, text: textOf(el).slice(0, 40)}; });
}"""

_scan_counter = [0]
_last_tab_sig = [None]


def scan_tabs(page):
    """([(text, locator), ...], frame) for the tab row that is really on screen, else ([], None)."""
    _scan_counter[0] += 1
    scan = f"s{_scan_counter[0]}"
    for frame in page.frames:
        try:
            found = frame.evaluate(STEP_JS, {"scan": scan})
        except Exception:
            continue
        if found and len(found) >= 2:
            tabs = [(f["text"], frame.locator(f'[data-bot-tab="{scan}:{f["i"]}"]').first) for f in found]
            return tabs, frame
    return [], None


def scan_or_none(page):
    tabs, frame = scan_tabs(page)
    return (tabs, frame) if tabs else None


def click_step_tabs(page):
    """Click every tab in the tab row, left to right. Returns how many were clicked."""
    res = qt.wait_until(lambda: scan_or_none(page), timeout=STEP_WAIT, interval=0.15)
    if not res:
        _last_tab_sig[0] = None
        return 0
    tabs, frame = res
    sig = tuple(t for t, _ in tabs)

    # Same tabs as the previous page right after navigating = probably the old page still on screen
    if sig == _last_tab_sig[0]:
        def changed():
            r = scan_or_none(page)
            return r if r and tuple(t for t, _ in r[0]) != sig else None
        newer = qt.wait_until(changed, timeout=STEP_STALE_WAIT, interval=0.2)
        if newer:
            tabs, frame = newer
            sig = tuple(t for t, _ in tabs)
    _last_tab_sig[0] = sig

    print(f"     [Tabs] {len(tabs)} tab(s): " + " | ".join(sig))
    clicked = 0
    for i in range(len(tabs)):
        qt.check_abort()
        text, loc = tabs[i]
        try:
            if loc.count() == 0:                       # page re-rendered: look again, take the same position
                fresh = scan_or_none(page)
                if not fresh or i >= len(fresh[0]):
                    print(f"     [Tabs] tab {i + 1} disappeared — skipping")
                    continue
                text, loc = fresh[0][i]
            if qt.real_click(page, loc, f"Tab {i + 1}/{len(tabs)}: {text}"):
                clicked += 1
                qt.safe_sleep(STEP_DELAY)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"     [Tabs] click failed on '{text}': {str(e)[:80]}")
    print(f"     [Tabs] Clicked {clicked}/{len(tabs)}")
    return clicked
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

            is_quiz = any(k in title for k in QUIZ_TITLE_KEYWORDS)
            if CLICK_STEPS and not is_quiz:
                try:
                    click_step_tabs(page)
                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    print(f"     [Steps] Error: {str(e)[:100]} — continuing")

            if is_quiz:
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
