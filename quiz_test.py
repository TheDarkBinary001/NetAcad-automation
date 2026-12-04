import os
import re
import time
import ctypes
import difflib
import getpass
import traceback
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright

# ---------- settings ----------
GEMINI_MODEL = "gemini-3.5-flash-lite"
CDP_URL = "http://127.0.0.1:9222"
MAX_QUESTIONS = 120   # final exams can be long
WAIT_TIMEOUT = 6.0
MAX_ATTEMPTS = 3   # retries per question before aborting
DEBUG = True
ALLOW_GUESS_FALLBACK = False   # True = if Gemini fails, submit rule-based guesses instead of stopping


class AIUnavailable(Exception):
    """Gemini failed or gave no usable answer; the quiz is stopped instead of submitting guesses."""


# ---------- API key ----------
def _clean_key(k):
    return (k or "").strip().strip('"').strip("'").strip()


def describe_key(k):
    return "EMPTY" if not k else f"{k[:4]}...{k[-3:]} (length {len(k)})"


GEMINI_API_KEY = _clean_key(os.environ.get("GEMINI_API_KEY", ""))
KEY_SOURCE = "GEMINI_API_KEY environment variable"
if not GEMINI_API_KEY:
    GEMINI_API_KEY = _clean_key(getpass.getpass("Paste your Gemini API key (input is hidden): "))
    KEY_SOURCE = "typed prompt"
if not GEMINI_API_KEY:
    raise SystemExit("No API key entered.")

client = genai.Client(api_key=GEMINI_API_KEY)   # replaced by verify_api_key() if another mode works


def verify_api_key(allow_retype=True):
    """Tests the key once at startup. Tries the standard Gemini API, then Vertex express for 'AQ.' keys.
    If both fail, offers to type a different key."""
    global client, GEMINI_API_KEY, KEY_SOURCE
    for attempt in range(2):
        log(f"Testing Gemini key from {KEY_SOURCE}: {describe_key(GEMINI_API_KEY)}")
        modes = [("Gemini Developer API", {})]
        if GEMINI_API_KEY.startswith("AQ."):
            modes.append(("Vertex AI express", {"vertexai": True}))
        for name, kw in modes:
            try:
                c = genai.Client(api_key=GEMINI_API_KEY, **kw)
                c.models.generate_content(
                    model=GEMINI_MODEL,
                    contents="Reply with the single word OK",
                    config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=16),
                )
                client = c
                log(f"Gemini key OK via {name}")
                return True
            except Exception as e:
                log(f"  {name} failed: {str(e)[:200]}", "WARN")
        if not allow_retype or attempt:
            break
        new = _clean_key(getpass.getpass("Key rejected. Paste a different key (Enter to quit): "))
        if not new:
            break
        GEMINI_API_KEY, KEY_SOURCE = new, "typed prompt"
    return False

OPTION_SEL = "label, [role='radio'], [role='checkbox'], [class*='option' i], [class*='answer' i]"
CHECKBOX_SEL = "input[type='checkbox'], [role='checkbox']"
FRAME_SEL = '.start-button, .reset-button, :has-text("Skip Question"), :has-text("Submit")'

RESET_SELS = [".reset-button", "[role='button']:has-text('Reset')", "button:has-text('Reset')"]
START_SELS = [".start-button", "[role='button']:has-text('Start')", "button:has-text('Start')"]
CONFIRM_TEXT = "Yes, confirm my submission."

IGNORED = {
    "skip all", "skip question", "submit", "submit page", "next", "reset", "start",
    "resultpage", "check", "finish", CONFIRM_TEXT.lower(), "cancel",
    "arrow_back_ios", "arrow_forward_ios", "radio_button_unchecked", "radio_button_checked",
    "check_box_outline_blank", "check_box", "questions", "signal_cellular_4_bar",
}
PROGRESS_RE = re.compile(r"^(\d+)\s+of\s+(\d+)\s+questions?$", re.I)
HEADING_RE = re.compile(r"^question\s+(\d+)$", re.I)
BADGE_RE = re.compile(r"^Q\d+$")
CHOOSE_RE = re.compile(r"choose\s+(two|three|four|2|3|4)", re.I)

WALK_JS = """() => {
    const out = new Set();
    const vw = window.innerWidth, vh = window.innerHeight;
    (function walk(root) {
        if (root.shadowRoot) walk(root.shadowRoot);
        for (const c of root.children || []) {
            if (c.shadowRoot) walk(c.shadowRoot);
            if (c.children.length) { walk(c); continue; }
            const t = (c.innerText || c.textContent || '').trim();
            const r = c.getBoundingClientRect();
            const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
            if (t && r.width > 0 && r.height > 0 && cx >= 0 && cx <= vw && cy >= 0 && cy <= vh)
                out.add(t);
        }
    })(document.body);
    return [...out];
}"""

SELECTED_JS = """el => {
    const re = /(^|[\\s_-])(selected|checked|active)([\\s_-]|$)/i;
    const nodes = [el, ...el.querySelectorAll('*')];
    for (const n of nodes) {
        if (n.checked === true) return true;
        if (n.getAttribute && n.getAttribute('aria-checked') === 'true') return true;
        if (typeof n.className === 'string' && re.test(n.className)) return true;
    }
    return /radio_button_checked|check_box$/.test(el.innerText || '');
}"""


# ---------- logging ----------
def log(msg, lvl="INFO"):
    print(f"[{time.strftime('%H:%M:%S')}] [{lvl}] {msg}")


def dbg(msg):
    if DEBUG:
        log(msg, "DBG")


# ---------- kill switch ----------
class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def check_abort():
    pt = POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    if pt.x <= 5 and pt.y <= 5:
        raise KeyboardInterrupt("Mouse moved to top-left corner — emergency stop")


def safe_sleep(seconds):
    end = time.time() + seconds
    while time.time() < end:
        check_abort()
        time.sleep(0.05)


def wait_until(cond, timeout=WAIT_TIMEOUT, interval=0.2):
    end = time.time() + timeout
    while time.time() < end:
        check_abort()
        try:
            result = cond()
            if result:
                return result
        except Exception as e:
            dbg(f"wait_until condition error: {e}")
        time.sleep(interval)
    return None


# ---------- element helpers ----------
def viewport(page):
    return page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})")


def on_screen(page, el, vp):
    try:
        if not el.is_visible():
            return False
        box = el.bounding_box()
        if not box or box["width"] <= 0 or box["height"] <= 0:
            return False
        cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        return 0 <= cx <= vp["w"] and 0 <= cy <= vp["h"]
    except Exception:
        return False


def find_visible(locator):
    try:
        for i in range(locator.count()):
            el = locator.nth(i)
            if el.is_visible():
                return el
    except Exception as e:
        dbg(f"find_visible error: {e}")
    return None


def real_click(page, el, label=""):
    try:
        el.scroll_into_view_if_needed(timeout=3000)
    except Exception as e:
        log(f"scroll_into_view failed for {label}: {e}", "WARN")
    safe_sleep(0.15)
    box = el.bounding_box()
    if not box:
        log(f"No bounding box for {label}", "WARN")
        return False
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    log(f"CLICK {label} @ ({int(cx)}, {int(cy)})")
    page.mouse.click(cx, cy)
    return True


def click_button(page, frame, name, selectors=None, text=None, wait_enabled=0):
    """Find a visible match, optionally wait until enabled, then click."""
    candidates = [(s, frame.locator(s)) for s in (selectors or [])]
    if text:
        candidates.append((f"text='{text}'", frame.get_by_text(text, exact=True)))
    for desc, loc in candidates:
        try:
            cnt = loc.count()
        except Exception:
            cnt = 0
        dbg(f"{name}: selector {desc} -> {cnt} match(es)")
        el = find_visible(loc)
        if not el:
            continue
        if wait_enabled:
            if not wait_until(lambda: el.is_enabled(), timeout=wait_enabled):
                log(f"{name} is still DISABLED after {wait_enabled}s", "WARN")
                return False
        return real_click(page, el, f"{name} (via {desc})")
    return False


# ---------- quiz reading ----------
def find_quiz_frame(page):
    log(f"Page has {len(page.frames)} frame(s):")
    for i, f in enumerate(page.frames):
        log(f"  frame[{i}] {f.url[:100]}")
    for frame in reversed(page.frames):
        try:
            if frame.locator(FRAME_SEL).count() > 0:
                log(f"Quiz frame = {frame.url[:100]}")
                return frame
        except Exception:
            continue
    return None


def read_screen(page, frame):
    lines = frame.evaluate(WALK_JS)
    vp = viewport(page)

    def collect(require_on_screen):
        els, txts = [], []
        for el in frame.locator(OPTION_SEL).all():
            if require_on_screen and not on_screen(page, el, vp):
                continue
            if not require_on_screen and not el.is_visible():
                continue
            raw = el.inner_text().strip()
            first = raw.splitlines()[0].strip() if raw else ""
            low = first.lower()
            if not first or low in IGNORED or "questions" in low or BADGE_RE.match(first):
                continue
            if first not in txts:
                els.append(el)
                txts.append(first)
        return els, txts

    elements, texts = collect(True)
    if not elements:
        elements, texts = collect(False)
        if elements:
            dbg("No options inside viewport — using DOM-visible fallback")

    progress, cur, total, heading = "", None, None, None
    for l in lines:
        m = PROGRESS_RE.match(l)
        if m:
            progress, cur, total = l, int(m.group(1)), int(m.group(2))
        h = HEADING_RE.match(l)
        if h:
            heading = int(h.group(1))

    question = "\n".join(
        l for l in lines
        if l not in texts and l.lower() not in IGNORED
        and not PROGRESS_RE.match(l) and not HEADING_RE.match(l)
        and not BADGE_RE.match(l) and len(l) > 4
    )
    return {"question": question, "progress": progress, "cur": cur, "total": total,
            "heading": heading, "elements": elements, "texts": texts}


def finish_visible(frame):
    return find_visible(frame.get_by_text(CONFIRM_TEXT, exact=False)) is not None


def screen_state(page, frame):
    """'finish' on the Submit My Assessment screen, a screen dict if options exist, else None."""
    if finish_visible(frame):
        return "finish"
    s = read_screen(page, frame)
    return s if s["elements"] else None


def signature(s):
    return (s["heading"], s["progress"], s["question"], tuple(s["texts"]))


def is_selected(el):
    try:
        return bool(el.evaluate(SELECTED_JS))
    except Exception:
        return None


def dump_screen(frame, why):
    log(f"--- SCREEN DUMP: {why} ---", "WARN")
    try:
        for l in frame.evaluate(WALK_JS):
            print(f"      | {l[:120]}")
    except Exception as e:
        log(f"dump failed: {e}", "ERR")
    log("--- END DUMP ---", "WARN")


# ---------- AI answer selection ----------
MULTI_JS = """el => {
    const nodes = [el, ...el.querySelectorAll('*')];
    for (const n of nodes) {
        const t = (n.type || '').toLowerCase();
        const r = ((n.getAttribute && n.getAttribute('role')) || '').toLowerCase();
        if (t === 'checkbox' || r === 'checkbox') return 'multi';
        if (t === 'radio' || r === 'radio') return 'single';
    }
    const txt = el.innerText || '';
    if (/check_box/.test(txt)) return 'multi';
    if (/radio_button/.test(txt)) return 'single';
    return null;
}"""


def detect_mode(s):
    """'single' (radio), 'multi' (checkbox) or None if the page doesn't say."""
    try:
        return s["elements"][0].evaluate(MULTI_JS)
    except Exception:
        return None


def stated_count(question):
    """Count from '(Choose two.)' text, or None if the question doesn't say."""
    m = CHOOSE_RE.search(question)
    if not m:
        return None
    return {"two": 2, "2": 2, "three": 3, "3": 3, "four": 4, "4": 4}[m.group(1).lower()]


def fallback_indices(q_num, n, count):
    if count == 1:
        return [(q_num - 1) % n]
    indices = [0]
    nxt = (q_num - 1) % n
    while len(indices) < min(count, n):
        if nxt not in indices:
            indices.append(nxt)
        nxt = (nxt + 1) % n
    return indices


def parse_reply(raw_reply, texts):
    """Map each reply line to an option index (exact match first, then fuzzy)."""
    chosen = []
    for line in raw_reply.splitlines():
        cleaned = re.sub(r"^(?:[-*•]|\d+[.)])\s+", "", line.strip()).strip()
        if not cleaned:
            continue
        exact = next((i for i, t in enumerate(texts) if t.lower() == cleaned.lower()), None)
        if exact is not None:
            if exact not in chosen:
                chosen.append(exact)
            continue
        matches = difflib.get_close_matches(cleaned, texts, n=1, cutoff=0.45)
        if matches:
            idx = texts.index(matches[0])
            if idx not in chosen:
                chosen.append(idx)
        else:
            dbg(f"Reply line matched no option: '{cleaned[:60]}'")
    return chosen


def ask_gemini_indices(question, texts, hint=None):
    check_abort()
    rules = (
        "You are answering a Cisco CCNA networking quiz question. "
        "Some questions have exactly one correct option and some have several "
        "(the question may say 'Choose two'). "
        "Return ONLY the exact text of every correct option, one per line, "
        "with no bullets, no numbers, no letters (A/B/C), and no explanation. "
        "Do not include incorrect options."
    )
    if hint:
        rules += f" This question has exactly {hint} correct options."
    prompt = (
        f"Question:\n{question}\n\n"
        "Options:\n" + "\n".join(f"- {t}" for t in texts)
    )

    if DEBUG:
        print("  ┌──────────────── [PROMPT SENT TO GEMINI] ────────────────")
        for line in prompt.splitlines():
            print(f"  │ {line}")
        print("  └─────────────────────────────────────────────────────────")

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(system_instruction=rules, temperature=0.0),
    )
    raw_reply = (response.text or "").strip()

    if DEBUG:
        print("  ┌──────────────── [RAW GEMINI RESPONSE] ──────────────────")
        for line in raw_reply.splitlines():
            print(f"  │ {line}")
        print("  └─────────────────────────────────────────────────────────")

    return parse_reply(raw_reply, texts)


def ask_with_retry(question, texts, hint=None):
    try:
        return ask_gemini_indices(question, texts, hint)
    except Exception as e:
        if "API_KEY_INVALID" in str(e) or "API key not valid" in str(e):
            raise                                   # retrying can't fix a bad key
        log(f"Gemini call failed ({str(e)[:100]}) — retrying once in 3s", "WARN")
        safe_sleep(3)
        return ask_gemini_indices(question, texts, hint)


def choose_indices(q_num, n, question, texts, mode=None):
    """AI decides how many answers. Page type and 'Choose N' text are only cross-checks."""
    stated = stated_count(question)
    log(f"Answer-count signals: page={mode or 'unknown'}, question text={stated or 'not stated'}")
    try:
        indices = ask_with_retry(question, texts)
        log(f"Gemini picked {len(indices)} option(s)")

        if stated and len(indices) != stated:
            log(f"Question says choose {stated} but Gemini gave {len(indices)} — re-asking with hint", "WARN")
            retry = ask_with_retry(question, texts, hint=stated)
            if retry:
                indices = retry

        if mode == "single" and len(indices) > 1:
            log("Page uses radio buttons (single answer) but Gemini gave several — keeping the first", "WARN")
            indices = indices[:1]

        if mode == "multi" and len(indices) == 1 and not stated:
            log("Page uses checkboxes but Gemini gave only 1 — check this question manually", "WARN")

        if indices:
            return indices

        log("Gemini returned no usable option", "ERR")
        if not ALLOW_GUESS_FALLBACK:
            raise AIUnavailable("Gemini returned no usable option")
    except AIUnavailable:
        raise
    except Exception as e:
        log(f"Gemini API failed: {str(e)[:200]}", "ERR")
        if not ALLOW_GUESS_FALLBACK:
            raise AIUnavailable(str(e)[:200]) from e

    log("ALLOW_GUESS_FALLBACK is on — using rule-based guesses", "WARN")
    fb_count = stated or (2 if mode == "multi" else 1)
    return fallback_indices(q_num, n, fb_count)

def select_options(page, s, indices):
    """Click each target option unless already selected. Returns True if all end up selected."""
    ok = True
    for idx in indices:
        el, name = s["elements"][idx], s["texts"][idx]
        if is_selected(el):
            dbg(f"Option #{idx + 1} already selected — skipping click")
            continue
        if not real_click(page, el, f"Option #{idx + 1}: '{name}'"):
            return False
        safe_sleep(0.35)
        sel = is_selected(el)
        log(f"Option #{idx + 1} selected after click? {sel}")
        if sel is False:
            log("Not selected — retrying click once", "WARN")
            real_click(page, el, f"Retry option #{idx + 1}")
            safe_sleep(0.35)
            sel = is_selected(el)
        ok = ok and sel is not False
    return ok


# ---------- finish screen ----------
CONFIRM_STATE_JS = """el => {
    const re = /(^|[\\s_-])checked([\\s_-]|$)/i;
    let node = el;
    for (let i = 0; i < 5 && node; i++, node = node.parentElement) {
        const cb = node.querySelector("input[type='checkbox'], [role='checkbox'], [class*='checkbox' i]");
        if (cb) {
            const inp = cb.matches('input') ? cb : cb.querySelector('input');
            const checked = inp ? inp.checked
                : (cb.getAttribute('aria-checked') === 'true' || re.test(cb.className));
            return {found: true, checked: checked, html: node.outerHTML.slice(0, 500)};
        }
    }
    return {found: false, checked: null,
            html: el.parentElement ? el.parentElement.outerHTML.slice(0, 500) : ''};
}"""


def confirm_state(confirm):
    try:
        return confirm.evaluate(CONFIRM_STATE_JS)
    except Exception as e:
        return {"found": False, "checked": None, "html": f"eval error: {e}"}


CONFIRM_INPUT_SELS = [
    "#confirm-exam",
    "input[name='confirm']",
    "input[type='checkbox'][aria-labelledby='confirm-label']",
]
JS_FORCE_CHECK = ("el => { el.checked = true;"
                  " el.dispatchEvent(new Event('input', {bubbles: true}));"
                  " el.dispatchEvent(new Event('change', {bubbles: true})); }")


def confirm_input(frame):
    """The real confirmation <input>, found by its own id/name (NOT the first checkbox in the frame)."""
    for sel in CONFIRM_INPUT_SELS:
        try:
            loc = frame.locator(sel)
            if loc.count() > 0:
                return loc.first
        except Exception:
            continue
    return None


def tick_confirm(page, frame, confirm):
    """Tick the confirmation checkbox. Returns True once it reads as checked."""
    inp = confirm_input(frame)
    log(f"Confirm input located: {'yes' if inp else 'NO (falling back to label-relative clicks)'}")

    def is_checked():
        if inp is not None:
            try:
                return inp.is_checked()
            except Exception:
                pass
        return confirm_state(confirm)["checked"]

    if is_checked():
        return True

    def mouse_on_input():
        box = inp.bounding_box()            # measured fresh, right before the click
        if not box:
            raise RuntimeError("input has no bounding box")
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    def mouse_left_of_label(dx):
        box = confirm.bounding_box()        # also measured fresh
        if not box:
            raise RuntimeError("label has no bounding box")
        page.mouse.click(box["x"] - dx, box["y"] + box["height"] / 2)

    strategies = []
    if inp is not None:
        strategies += [
            ("JS click on the input", lambda: inp.evaluate("el => el.click()")),
            ("mouse click on the input", mouse_on_input),
            ("check(force)", lambda: inp.check(force=True, timeout=2000)),
            ("JS set checked + change event", lambda: inp.evaluate(JS_FORCE_CHECK)),
        ]
    for dx in (20, 14, 26):
        strategies.append((f"mouse click {dx}px left of label", lambda dx=dx: mouse_left_of_label(dx)))

    for name, action in strategies:
        try:
            action()
        except Exception as e:
            dbg(f"Strategy '{name}' errored: {str(e)[:100]}")
            continue
        safe_sleep(0.4)
        c = is_checked()
        log(f"Strategy '{name}' -> checked={c}")
        if c:
            return True
    return False

def result_visible(frame):
    """True once the result page is showing (score text or a Reset button)."""
    try:
        body = frame.inner_text("body").lower()
    except Exception:
        body = ""
    if "passed the exam" in body or "you have scored" in body:
        return True
    return find_visible(frame.locator(", ".join(RESET_SELS))) is not None

def handle_finish(page, frame):
    log("Finish screen detected ('Submit My Assessment')")
    confirm = find_visible(frame.get_by_text(CONFIRM_TEXT, exact=False))
    if not confirm:
        log("Confirm text not found", "ERR")
        return False

    ticked = tick_confirm(page, frame, confirm)
    if ticked is False:
        log("Could not tick the confirmation checkbox", "ERR")
        dump_screen(frame, "checkbox not ticked")
        return False
    if ticked is None:
        log("Checkbox state unreadable — assuming the last click worked", "WARN")

    submit = find_visible(frame.get_by_text("Submit", exact=True))
    if not submit:
        log("Final Submit button not found", "ERR")
        dump_screen(frame, "finish screen, no Submit")
        return False

    safe_sleep(0.4)
    real_click(page, submit, "FINAL Submit")
    if wait_until(lambda: result_visible(frame) or not finish_visible(frame), timeout=8.0):
        log("Finish screen closed — quiz submitted")
        return True
    log("Finish screen still showing after Submit", "WARN")
    dump_screen(frame, "after final Submit")
    return False


# ---------- main flow ----------
def solve_quiz_on_page(page):
    """Reusable entry point (used by bot.py). True only if the quiz was submitted."""
    try:
        return bool(_quiz_loop(page))
    except KeyboardInterrupt:
        raise
    except AIUnavailable as e:
        log(f"Stopped this quiz: {e}", "ERR")
        return False
    except Exception:
        log("UNEXPECTED ERROR:", "ERR")
        traceback.print_exc()
        try:
            page.screenshot(path="quiz_error.png")
            log("Saved screenshot: quiz_error.png", "ERR")
        except Exception:
            pass
        return False
def run_quiz():
    print("=" * 60)
    print(" AI QUIZ SOLVER (Gemini 3.5 Flash-Lite)")
    print(" Slam mouse to TOP-LEFT corner to STOP")
    print("=" * 60 + "\n")

    with sync_playwright() as p:
        log(f"Connecting to Chrome at {CDP_URL} ...")
        browser = p.chromium.connect_over_cdp(CDP_URL)
        context = browser.contexts[0]
        log(f"Open tabs: {[t.url[:60] for t in context.pages]}")
        page = next((t for t in context.pages if "netacad.com" in t.url), context.pages[0])
        page.bring_to_front()
        vp = viewport(page)
        log(f"Attached: '{page.title()}' | viewport {vp['w']}x{vp['h']}")

        solve_quiz_on_page(page)


def _quiz_loop(page):
    """Returns True only if the quiz was submitted successfully."""
    frame = find_quiz_frame(page)
    if not frame:
        log("No quiz frame found. Is the quiz page open and loaded?", "ERR")
        return False

    in_view = [l.strip().lower() for l in frame.evaluate(WALK_JS)]
    if "reset" in in_view and click_button(page, frame, "Reset", RESET_SELS):
        safe_sleep(1.0)
    else:
        dbg("No Reset button visible (fine on a fresh quiz)")

    if click_button(page, frame, "Start", START_SELS, text="Start"):
        log("Start clicked — waiting for first question to render...")
        safe_sleep(0.8)
    else:
        log("No Start button visible — assuming quiz is already in progress")

    if not wait_until(lambda: screen_state(page, frame), timeout=10):
        log("No answer options appeared after start.", "ERR")
        dump_screen(frame, "no options after Start")
        return False

    q_num = 1
    attempts = 0

    while q_num <= MAX_QUESTIONS:
        check_abort()

        s = wait_until(lambda: screen_state(page, frame), timeout=WAIT_TIMEOUT)
        if s == "finish":
            return handle_finish(page, frame)
        if not s:
            log("No options on screen — end of quiz reached but submission is unconfirmed", "WARN")
            dump_screen(frame, "final screen")
            return False

        if s["cur"] and s["cur"] != q_num:
            log(f"Counter says Q{q_num} but page says {s['cur']} of {s['total']}", "WARN")

        n = len(s["elements"])
        print(f"\n{'=' * 14} QUESTION {q_num}"
              f"{' (' + s['progress'] + ')' if s['progress'] else ''}"
              f"{' | attempt ' + str(attempts + 1) if attempts else ''} {'=' * 14}")
        print(f"  Question text : {s['question'] or '(NONE FOUND)'}")
        print(f"  Options ({n})   : {s['texts']}")
        if not s["question"]:
            dump_screen(frame, "question text empty")

        indices = choose_indices(q_num, n, s["question"], s["texts"], detect_mode(s))
        print(f"  Plan          : pick option(s) {[i + 1 for i in indices]} -> "
              f"{[s['texts'][i] for i in indices]}")

        if not select_options(page, s, indices):
            log("Could not select all planned options", "ERR")
            dump_screen(frame, "selection failed")
            attempts += 1
            if attempts >= MAX_ATTEMPTS:
                return False
            continue

        sig = signature(s)
        if not click_button(page, frame, "Submit", text="Submit", wait_enabled=3.0):
            log("Submit not clickable", "WARN")
            dump_screen(frame, "Submit not clickable")
            attempts += 1
            if attempts >= MAX_ATTEMPTS:
                log("Giving up on this question.", "ERR")
                return False
            continue

        def advanced():
            if finish_visible(frame):
                return True
            return signature(read_screen(page, frame)) != sig

        if wait_until(advanced, timeout=WAIT_TIMEOUT):
            log(f"Q{q_num} submitted — screen advanced")
            q_num += 1
            attempts = 0
        else:
            attempts += 1
            log(f"Screen did not advance after Submit (attempt {attempts}/{MAX_ATTEMPTS})", "WARN")
            if attempts >= MAX_ATTEMPTS:
                dump_screen(frame, "stuck after Submit")
                return False

    log(f"Hit MAX_QUESTIONS ({MAX_QUESTIONS}) — stopping.", "WARN")
    return False


if __name__ == "__main__":
    try:
        run_quiz()
    except KeyboardInterrupt as e:
        print(f"\n[STOPPED] {e}")
