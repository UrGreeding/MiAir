"""不装 pytest 也能跑：依次执行 tests/test_*.py 里所有 test_ 开头的函数。

用法（镜像里）：python tests/run_all.py [文件名关键字]
"""

import importlib.util
import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))


def main() -> int:
    key = sys.argv[1] if len(sys.argv) > 1 else ""
    passed = failed = 0
    for fn in sorted(os.listdir(HERE)):
        if not (fn.startswith("test_") and fn.endswith(".py")) or key not in fn:
            continue
        spec = importlib.util.spec_from_file_location(fn[:-3], os.path.join(HERE, fn))
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception:
            failed += 1
            print(f"FAIL {fn}（导入失败）")
            traceback.print_exc()
            continue
        for name in sorted(n for n in vars(mod) if n.startswith("test_")):
            f = getattr(mod, name)
            if not callable(f):
                continue
            try:
                f()
                passed += 1
                print(f"PASS {fn}::{name}")
            except Exception:
                failed += 1
                print(f"FAIL {fn}::{name}")
                traceback.print_exc()
    print(f"\n通过 {passed}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
