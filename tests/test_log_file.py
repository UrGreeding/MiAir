"""日志文件超过上限要换掉，不能一直变大"""
import logging
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def test_log_file_does_not_grow_forever():
    from miair.app import make_log_file_handler
    d = tempfile.mkdtemp()
    path = os.path.join(d, "miair.log")
    h = make_log_file_handler(path, max_bytes=2000)
    lg = logging.getLogger("test_log_file")
    lg.propagate = False
    lg.addHandler(h)
    try:
        for i in range(500):
            lg.warning("第 %d 行 %s", i, "x" * 40)
    finally:
        lg.removeHandler(h)
        h.close()
    size = os.path.getsize(path)
    assert size <= 2000 + 200, f"日志文件超过上限还在变大: {size} 字节"


if __name__ == "__main__":
    test_log_file_does_not_grow_forever()
    print("通过")
