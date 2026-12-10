#!/bin/sh
# 入口包装：真实逻辑在 guard.py（launchd 必须用 python3 启动，见 guard.py 顶部说明）。
# 交互式终端里 shell 也能跑，但两种入口行为一致。
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
for py in /opt/homebrew/bin/python3 /opt/homebrew/anaconda3/bin/python3 /usr/local/bin/python3 python3; do
    command -v "$py" >/dev/null 2>&1 && exec "$py" "$script_dir/guard.py" "$@"
done
echo "guard: no python3 found" >&2
exit 1
