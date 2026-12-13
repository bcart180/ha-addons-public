"""UI-4 production guards. Run: python3 tests/test_ui_trial.py

Synthetic checks only. No broker, no Home Assistant, no secrets.
"""
import asyncio
import hashlib
import os
import pathlib
import re

os.environ.setdefault("TD_OPTIONS", "/nonexistent")

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP = ROOT / "rootfs" / "app"
STATIC = APP / "static"
TRIAL = STATIC / "ui-trial"
sys_path = APP
import sys
sys.path.insert(0, str(sys_path))
import server  # noqa: E402

# Previous production shell, locked so /legacy stays a byte rollback.
# Previous production shell, except app.js and assets.js. Those two are shared
# with the UI-4 page and carry the 0.3.5 Schwab renderer and Detail scroll fix.
LEGACY = {
    "index.html": ("7c1088c7860443d8a138a573aca986f684a2726b0e759f8e42d1254ec114867e", 5089),
    "assets.css": ("6bdcfcaa9fb719cec0ae6c24b3b90be308679ef343c666cf3c7d1a09e182467e", 3519),
    "main.js": ("6e62b488af96c96d554ac03364a3c56918de106fe3f2967e3dda4e818e9ede08", 19993),
    "main.css": ("f22b19172dceacfe9c7a0187094904542e37acad6e1d60d63ed0e742b0b23ede", 4736),
    "style.css": ("dd1d05eeb77c9ae20a911bb3fd75e1d1c112624ffc523229e16096951d7bd980", 10963),
}

SCHEMA_KEYS = [
    "api_key_id", "api_secret_key", "trading_env", "data_feed", "data_stream",
    "status_file", "status_entity", "feed_github_repo", "feed_github_path",
    "feed_github_token", "feed_github_poll_s", "trezor_btc_entity",
    "temp_open_risk_cap_pct", "single_name_cap_pct", "mock", "log_level",
]


def _read(path):
    return path.read_text(encoding="utf-8")


def _amber(r, g, b):
    rf, gf, bf = r / 255, g / 255, b / 255
    hi, lo = max(rf, gf, bf), min(rf, gf, bf)
    if hi == lo:
        return False
    d = hi - lo
    if hi == rf:
        hue = ((gf - bf) / d) % 6
    elif hi == gf:
        hue = (bf - rf) / d + 2
    else:
        hue = (rf - gf) / d + 4
    hue *= 60
    light = (hi + lo) / 2
    sat = d / (1 - abs(2 * light - 1))
    # Hue 20–50° is orange/amber. Near-gray stays out via saturation.
    return 20 <= hue <= 50 and sat >= 0.25 and light >= 0.15


def _colors(text):
    found = []
    for m in re.finditer(r"#([0-9a-fA-F]{3,8})\b", text):
        h = m.group(1)
        if len(h) in (3, 4):
            h = "".join(c * 2 for c in h[:3])
        elif len(h) in (6, 8):
            h = h[:6]
        else:
            continue
        found.append((m.group(0), int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)))
    for m in re.finditer(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", text):
        found.append((m.group(0), int(m.group(1)), int(m.group(2)), int(m.group(3))))
    return found


def test_legacy_shell_is_the_previous_page():
    for name, (digest, size) in LEGACY.items():
        raw = (STATIC / name).read_bytes()
        assert len(raw) == size, name
        assert hashlib.sha256(raw).hexdigest() == digest, name


def test_version_bump_and_schema():
    cfg = _read(ROOT / "config.yaml")
    assert 'version: "0.4.1"' in cfg
    assert 'version: "0.3.5"' not in cfg
    assert server.VERSION == "0.4.1"
    for key in SCHEMA_KEYS:
        assert re.search(r"^  %s:" % re.escape(key), cfg, re.M), key
    schema = cfg.split("schema:", 1)[1]
    got = re.findall(r"^  ([a-z0-9_]+):", schema, re.M)
    assert got == SCHEMA_KEYS


def test_trial_routes_are_get_only():
    app = server.build_app()
    found = {}
    for route in app.router.routes():
        info = route.resource.get_info()
        path = info.get("path") or info.get("formatter") or info.get("prefix")
        found.setdefault(route.method, set()).add(path)
    assert "/" in found["GET"]
    assert "/legacy" in found["GET"]
    assert "/legacy/" in found["GET"]
    assert "/ui-trial" in found["GET"]
    assert "/ui-trial/" in found["GET"]
    for method in found:
        assert method in ("GET", "HEAD"), method
    slash = asyncio.run(server.ui_trial_slash(None))
    assert slash.status == 302 and slash.headers["Location"] == "../"
    legacy_slash = asyncio.run(server.legacy_slash(None))
    assert legacy_slash.status == 302 and legacy_slash.headers["Location"] == "../legacy"
    prod = asyncio.run(server.index(None))
    trial = asyncio.run(server.ui_trial(None))
    old = asyncio.run(server.legacy(None))
    assert prod._path == trial._path == TRIAL / "index.html"
    assert old._path == STATIC / "index.html"
    assert prod._path != old._path
    text = (APP / "server.py").read_text(encoding="utf-8")
    assert "middlewares=[ingress_only]" in text
    assert len(server.build_app().middlewares) == 1


def test_root_serves_the_brokerage_main_tab():
    """GET / must serve the page that loads the brokerage Main tab (0.4.1 fix for 0.4.0)."""
    assert server.index.__doc__ and "UI-4 production document" in server.index.__doc__
    resp = asyncio.run(server.index(None))
    assert resp._path == TRIAL / "index.html"
    html = _read(TRIAL / "index.html")
    main = _read(TRIAL / "main.js")
    css = _read(TRIAL / "trial.css")
    assert 'src="static/ui-trial/main.js"' in html and 'href="static/ui-trial/trial.css"' in html
    for needle in ('var PILLS = [["1D", "1D"], ["1W", "1W"], ["1M", "1M"], ["1A", "1Y"], ["5A", "ALL"]]',
                   "bk-hero", "bk-pill", "bk-chart", "Total portfolio", "createElementNS", "api/history?range="):
        assert needle in main, needle
    for needle in (".bk-hero", ".bk-pill", ".bk-chart", ".bk-stats", ".bk-row", "tabular-nums"):
        assert needle in css, needle
    assert "Gain or loss on what you hold now" not in main
    assert "mv-ranges" not in main
    assert 'static/main.js' not in html


def test_trial_keeps_controls_and_reads():
    html = _read(TRIAL / "index.html")
    main = _read(TRIAL / "main.js")
    app = _read(STATIC / "app.js")
    assets = _read(STATIC / "assets.js")
    for tab in ("main", "desk", "assets"):
        assert 'data-tab="%s"' % tab in html
    assert ">Main</button>" in html and ">Detail</button>" in html and ">Schwab</button>" in html
    for key, label in (("1D", "Day"), ("1W", "Week"), ("1M", "Month"), ("1A", "Year"), ("5A", "All")):
        assert '"%s": "%s"' % (key, label) in main
        assert 'setAttribute("data-r"' in main
    assert "disabled" in main and " na" in main and "limited" in main
    assert 'addEventListener("click"' in app and 'tr[data-s]' in app
    assert "api/state" in main and "1000" in main and "document.hidden" in main
    assert "15000" not in main
    assert "api/events" in app and "45000" in app
    assert "api/bars?symbol=" in app
    assert "api/history?range=" in main
    assert "api/assets" in assets and "60000" not in assets
    assert 'data-l="' in app
    assert "table.stack" in _read(TRIAL / "trial.css")
    assert ":has(td[data-l])" not in _read(TRIAL / "trial.css")
    assert "TDAssets" in main and "TDAssets" in assets
    assert "#detail" in main and "#assets" in main and '"desk"' in main
    assert "Read-only view. This add-on cannot place, change or cancel orders." in html
    assert "READ-ONLY" in html
    assert "tap a position" in html
    for needle in (
        "Total portfolio", "Accounts", "Top movers", "Positions",
        "Trezor Bitcoin", "basis n/a", "Total assets", "Whole portfolio", "Risk vs caps",
        "Day equity", "Long-term holdings (Schwab)", "VIEW-ONLY", "Desk bots",
        "Today's fills", "Rotation proposals", "Open orders", "Thresholds",
        "/share/trading_desk/assets.json",
    ):
        blob = html + main + app + assets
        assert needle in blob, needle


def test_ingress_root_for_relative_assets():
    """The page's <base> must keep the ingress prefix for / and for /ui-trial."""
    html = _read(TRIAL / "index.html")
    assert 'if (/\\/ui-trial$/.test(path)) root = path.slice(0, -"/ui-trial".length) + "/"' in html
    assert 'else if (path.charAt(path.length - 1) === "/") root = path;' in html
    assert "else root = path + \"/\";" in html
    assert 'src="static/main.js"' not in html
    assert 'href="static/style.css"' not in html
    assert "UI-4 trial" not in html

    def root_for(path):
        if path.endswith("/ui-trial"):
            return path[: -len("/ui-trial")] + "/"
        if path.endswith("/static/ui-trial/index.html"):
            return path[: -len("/static/ui-trial/index.html")] + "/"
        if path.endswith("/"):
            return path
        return path + "/"

    token = "/api/hassio_ingress/TOKEN"
    assert root_for(token + "/") == token + "/"
    assert root_for(token) == token + "/"
    assert root_for(token + "/ui-trial") == token + "/"
    assert root_for("/") == "/"


def test_no_orange_and_no_write_verbs():
    html = _read(TRIAL / "index.html")
    assert "style.css" not in html and "main.css" not in html and "assets.css" not in html
    assert "static/ui-trial/main.js" in html
    assert "static/ui-trial/bubbles.js" in html
    assert "static/app.js" in html and "static/assets.js" in html
    assert "body.slate #readonly" not in _read(TRIAL / "trial.css")
    assert "#readonly" not in _read(TRIAL / "trial.css")
    files = [TRIAL / "index.html", TRIAL / "trial.css", TRIAL / "main.js", TRIAL / "bubbles.js",
             TRIAL / "enhance.js", STATIC / "app.js", STATIC / "assets.js", STATIC / "vendor" / "uPlot.min.css"]
    bad = []
    for path in files:
        text = _read(path)
        assert not re.search(r"\b(orange|amber)\b", text, re.I), path.name
        for name, r, g, b in _colors(text):
            if _amber(r, g, b):
                bad.append("%s %s" % (path.name, name))
        assert "c9892b" not in text.lower()
        assert "f59e0b" not in text.lower()
        assert "d4a054" not in text.lower()
    assert bad == [], bad
    css = _read(TRIAL / "trial.css")
    assert "--acc: #3e6ae1" in css or "--acc:#3e6ae1" in css
    assert "--bitcoin:" in css and ".bitcoin" in css
    assert "Schwab" in _read(TRIAL / "main.js") and "Alpaca" in _read(TRIAL / "main.js")
    assert "Bitcoin" in _read(TRIAL / "main.js")


def test_shipped_source_still_clean():
    import selfcheck
    assert selfcheck.scan(APP) == [], selfcheck.scan(APP)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
