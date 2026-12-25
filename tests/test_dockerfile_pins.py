"""shairport-sync 和 nqptp 要固定到测过的版本：以前拉 master/main 开发分支，
每周自动编译都可能拿到两边对时接口不配套的代码，编出来 AirPlay 2 连不上"""

import os
import re

DOCKERFILE = os.path.join(os.path.dirname(__file__), "..", "Dockerfile")


def test_shairport_and_nqptp_pinned():
    src = open(DOCKERFILE, encoding="utf-8").read()
    for name in ("SHAIRPORT_REF", "NQPTP_REF"):
        m = re.search(rf"^ARG {name}=(\S+)", src, re.M)
        assert m, f"{name} 没给默认值"
        assert m.group(1) not in ("master", "main", "development"), f"{name} 还在跟开发分支：{m.group(1)}"
