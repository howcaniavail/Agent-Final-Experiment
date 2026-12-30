#!/usr/bin/env python3
"""M0/M1 规格文件严格 YAML 校验。

与普通 yaml.safe_load 的区别：同一映射中出现重复键即报错。
所有 spec/、rules/、samples/ 的 YAML 校验必须使用本脚本，
禁止只用普通 safe_load（重复键会被静默覆盖）。

用法：
    python3 tools/yaml_strict_check.py [目录或文件...]
默认校验 spec/、rules/、samples/ 下全部 *.yaml。
退出码：0 = 全部通过；1 = 存在解析错误或重复键。
"""
import glob
import sys
from pathlib import Path

import yaml


class DuplicateKeyError(ValueError):
    pass


class StrictLoader(yaml.SafeLoader):
    pass


def _construct_mapping_no_dup(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in mapping:
            mark = key_node.start_mark
            raise DuplicateKeyError(
                f"重复键 {key!r}（行 {mark.line + 1}）"
            )
        mapping[key] = loader.construct_object(value_node, deep=True)
    return mapping


StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_no_dup,
)


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    targets = sys.argv[1:]
    if not targets:
        files = sorted(
            glob.glob(str(root / "spec" / "*.yaml"))
            + glob.glob(str(root / "rules" / "**" / "*.yaml"), recursive=True)
            + glob.glob(str(root / "samples" / "**" / "*.yaml"), recursive=True)
        )
    else:
        files = targets

    errors = []
    for f in files:
        try:
            with open(f, encoding="utf-8") as fh:
                yaml.load(fh, Loader=StrictLoader)
        except Exception as e:  # noqa: BLE001 - 校验脚本需捕获全部解析错误
            errors.append((f, str(e)))

    if errors:
        print(f"STRICT YAML CHECK FAILED: {len(errors)}/{len(files)} 个文件出错")
        for f, e in errors:
            print(f"  FAIL {f}\n       {e}")
        return 1
    print(f"STRICT YAML CHECK OK: {len(files)}/{len(files)} 个文件通过（重复键即失败）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
