"""将 Zotero 7 桥接插件打包为标准 .xpi 文件。"""

from __future__ import annotations

import zipfile
from pathlib import Path


def build_xpi() -> Path:
    plugin_dir = Path(__file__).resolve().parent
    out_xpi = plugin_dir / "paper-translator-zotero7.xpi"
    files = ["manifest.json", "bootstrap.js"]

    with zipfile.ZipFile(out_xpi, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in files:
            src = plugin_dir / name
            if not src.is_file():
                raise FileNotFoundError(f"缺少插件文件：{src}")
            zf.write(src, arcname=name)

    return out_xpi


if __name__ == "__main__":
    output = build_xpi()
    print(f"已生成 Zotero 7 插件包：{output}")
