"""在收集测试、导入应用和 BabelDOC 前隔离用户数据与缓存。"""

import os
import tempfile


_test_home = tempfile.TemporaryDirectory(prefix="pbt_tests_", ignore_cleanup_errors=True)
_original_env = {name: os.environ.get(name) for name in ("PBT_DATA_DIR", "HOME", "USERPROFILE")}
for name in _original_env:
    os.environ[name] = _test_home.name


def pytest_unconfigure():
    for name, value in _original_env.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    _test_home.cleanup()
