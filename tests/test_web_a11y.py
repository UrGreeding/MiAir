"""网页按 web-design-guidelines / ui-ux-pro-max 两份规范查过一遍后的检查。

只看网页文件本身（不起服务），本机和 .10 上都能跑。
"""
import pathlib
import re

STATIC = pathlib.Path(__file__).resolve().parent.parent / "miair" / "web" / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
CSS = (STATIC / "app.css").read_text(encoding="utf-8")
APP_JS = (STATIC / "app.js").read_text(encoding="utf-8")
MON_JS = (STATIC / "monitor.js").read_text(encoding="utf-8")


def _lum(hexc):
    hexc = hexc.lstrip("#")
    rgb = [int(hexc[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _ratio(a, b):
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _tokens(block):
    return dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})", block))


def _themes():
    light = CSS[CSS.index(":root {"):CSS.index("@media (prefers-color-scheme: dark)")]
    dark_start = CSS.index("@media (prefers-color-scheme: dark)")
    dark = CSS[dark_start:CSS.index("}\n}", dark_start)]
    lt = _tokens(light)
    dk = dict(lt, **_tokens(dark))
    return lt, dk


def test_text_colors_meet_contrast():
    """小字（说明、灰字、链接、蓝按钮上的白字）在两种模式下都要 4.5:1 以上。"""
    lt, dk = _themes()
    bad = []
    for name, t in (("浅色", lt), ("深色", dk)):
        for fg in ("text", "text-secondary", "text-muted", "accent", "red"):
            for bg in ("surface-solid", "surface-2", "bg"):
                r = _ratio(t[fg], t[bg])
                if r < 4.5:
                    bad.append(f"{name} {fg} 在 {bg} 上只有 {r:.2f}")
        for fg in ("green", "mon-warn-text"):
            if fg not in t:
                bad.append(f"{name} 没有 --{fg}")
                continue
            r = _ratio(t[fg], t["surface-solid"])
            if r < 4.5:
                bad.append(f"{name} {fg} 只有 {r:.2f}")
    r = _ratio("#ffffff", lt["accent"])
    if r < 4.5:
        bad.append(f"蓝按钮上的白字只有 {r:.2f}")
    assert not bad, "\n".join(bad)


def test_focus_ring_and_motion_preferences():
    assert re.search(r"(^|\n):focus-visible\s*\{[^}]*outline:\s*2px", CSS), "要有全局的键盘焦点框"
    assert re.search(r"prefers-reduced-motion: reduce\)\s*\{\s*\*", CSS), "要全局照顾“减少动态效果”"
    assert "prefers-contrast: more" in CSS, "要照顾“增强对比度”"
    assert "forced-colors: active" in CSS, "Windows 高对比度下开关和勾要看得见"


def test_no_tiny_text():
    sizes = [float(x) for x in re.findall(r"font-size:\s*([0-9.]+)px", CSS)]
    small = [s for s in sizes if s < 12]
    assert not small, f"有小于 12px 的字：{small}"


def test_modals_are_dialogs():
    modals = re.findall(r'<div class="modal"[^>]*>', HTML)
    assert len(modals) == 4
    for m in modals:
        assert 'role="dialog"' in m and 'aria-modal="true"' in m and "aria-labelledby=" in m, m
        tid = re.search(r'aria-labelledby="([^"]+)"', m).group(1)
        assert f'id="{tid}"' in HTML, tid


def test_modal_focus_moves_in_and_back():
    """弹窗打开时焦点进去、Tab 不跑到后面、关了回到原来的按钮；后面的页面不滚。"""
    assert "MutationObserver" in APP_JS and "_opener" in APP_JS
    assert "e.key === 'Tab'" in APP_JS
    assert "modal-open" in APP_JS and "html.modal-open" in CSS


def test_inputs_have_labels():
    ids = re.findall(r'<(?:input|select)[^>]*\bid="([^"]+)"', HTML)
    missing = []
    for i in ids:
        tag = re.search(r'<(?:input|select)[^>]*\bid="' + re.escape(i) + r'"[^>]*>', HTML).group(0)
        if 'type="checkbox"' in tag and "switch" in HTML[max(0, HTML.index(tag) - 300):HTML.index(tag)]:
            label_ok = True   # 开关包在 <label class="row"> 里
        else:
            label_ok = f'for="{i}"' in HTML or "aria-label=" in tag
        if not label_ok:
            missing.append(i)
    assert not missing, f"这些输入框没有名字：{missing}"


def test_images_and_icons():
    for img in re.findall(r"<img[^>]*>", HTML):
        assert "alt=" in img and "width=" in img, img
    for svg in re.findall(r"<svg[^>]*>", HTML):
        assert 'aria-hidden="true"' in svg, svg
    assert re.search(r'class="device-img"[^>]*alt=""', APP_JS), "音箱图片要有 alt"


def test_device_pick_by_keyboard():
    assert 'role="checkbox"' in APP_JS and "aria-checked" in APP_JS
    assert re.search(r"<button[^>]*class=\"device-checkbox\"", APP_JS), "勾选要是真按钮，能用键盘点"


def test_live_regions_and_links():
    assert re.search(r'id="status-bar"[^>]*role="status"', HTML)
    for tid in ("tip-save", "tip-experimental", "tip-account", "tip-web-login"):
        assert re.search(r'<div[^>]*role="status"[^>]*id="' + tid + '"|id="' + tid + '"[^>]*role="status"', HTML), tid
    for a in re.findall(r'<a [^>]*target="_blank"[^>]*>', HTML):
        assert 'rel="noopener"' in a, a


def test_range_buttons_pressed_state():
    assert 'id="mon-range" role="group"' in HTML
    assert "aria-pressed" in MON_JS


if __name__ == "__main__":
    import sys
    fails = 0
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            try:
                f()
                print("ok", n)
            except Exception as e:
                fails += 1
                print("FAIL", n, str(e)[:300])
    sys.exit(1 if fails else 0)
