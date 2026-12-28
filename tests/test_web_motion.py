"""按 apple-design 查过的手感：弹窗原路进出、手机能往下拉关、按下立刻有反馈、减少动态效果时只淡入淡出。

只看网页文件本身（不起服务）；拖动的真实手感在本机无界面浏览器里另测。
"""
import pathlib
import re

STATIC = pathlib.Path(__file__).resolve().parent.parent / "miair" / "web" / "static"
CSS = (STATIC / "app.css").read_text(encoding="utf-8")
APP_JS = (STATIC / "app.js").read_text(encoding="utf-8")


def _phone_css():
    i = CSS.index("@media (max-width: 480px) {")
    j = CSS.index("\n}\n", i)
    return CSS[i:j]


def test_phone_sheet_slides_from_bottom_and_back():
    """手机上弹窗从底下滑上来，关的时候原路滑下去（不是原地淡出）。"""
    ph = _phone_css()
    assert re.search(r"\.modal\s*\{[^}]*translateY\(100%\)", ph), "手机弹窗要从底下出来"
    assert re.search(r"\.modal-overlay\.active \.modal\s*\{[^}]*translateY\(0\)", ph)
    assert ".modal::before" in ph, "手机弹窗顶上要有一条能拉的把手"


def test_background_pushed_back_on_phone():
    """弹窗开着时后面的页面往后缩：93%、往下 10px、圆角 10。"""
    ph = _phone_css()
    m = re.search(r"html\.modal-open \.page\s*\{([^}]*)\}", ph)
    assert m and "scale(.93)" in m.group(1) and "translateY(10px)" in m.group(1) and "border-radius: 10px" in m.group(1)


def test_scrim_fades_separately_from_sheet():
    """黑底只淡入淡出，弹窗本身不跟着变透明（不然手机上是“边滑边淡”）。"""
    m = re.search(r"\.modal-overlay\s*\{([^}]*)\}", CSS)
    assert m and "opacity: 0" not in m.group(1), "黑底不要整体变透明"
    assert re.search(r"\.modal-overlay\.active\s*\{[^}]*background(-color)?:\s*rgba\(0, 0, 0, 0\.4\)", CSS)


def test_drag_to_dismiss_code():
    """手机上按住顶部往下拉：跟手、往上拉有阻力、按松手速度算会停在哪（甩一下就关）。"""
    assert "setPointerCapture" in APP_JS
    assert "function _rubberband(" in APP_JS
    assert "function _project(" in APP_JS and "0.998" in APP_JS
    assert "requestCloseModal(ov.id)" in APP_JS.split("function _rubberband(")[1], "拉下去关也要走“放弃修改？”"


def test_desktop_modal_grows_from_opener():
    """电脑上弹窗从打开它的按钮那里放大出来。"""
    assert "transformOrigin" in APP_JS


def test_press_feedback_instant():
    """按下去立刻变色（不等松手），能点的行都有。"""
    for sel in (".fold > summary:active", ".device-item:active", ".mon-finding:active", ".mon-tab:active", ".row-link:active"):
        assert sel in CSS, sel
    assert re.search(r"\.switch:active \.slider::before\s*\{[^}]*width", CSS), "开关按住时圆钮拉长"


def test_reduced_motion_crossfades():
    """“减少动态效果”时弹窗只淡入淡出，不滑、后面页面不缩。"""
    blocks = re.findall(r"@media \(prefers-reduced-motion: reduce\) \{(.*?)\n\}", CSS, re.S)
    joined = "\n".join(blocks)
    assert re.search(r"\.modal[^{]*\{[^}]*transform: none !important[^}]*opacity", joined), joined[:300]
    assert "html.modal-open .page" in joined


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
                print("FAIL", n, str(e)[:200])
    sys.exit(1 if fails else 0)
