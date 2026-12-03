"""provider 级本机设置：凭据路径、桥库路径等"机器相关"的配置项。

设计边界（2026-11-21 provider 设置收敛）：

- **模块内置默认值**保证开箱可用：不在 supply 上声明任何路径也能跑。
- **本机配置文件** `config/provider_settings.json` 用于换机器/换平台时改路径，
  不需要动 supply、不需要动主配置。文件缺失或某键缺失即回落默认值。
- **supply 上的同名字段仍是最高优先级覆盖**：同一路径若要按 supply 分叉
  （例如 IDE 与另一个账号并存），写在那一条 supply 上即可。

为什么不放 supply：6 条 IDE supply 的 `credential_file`/`bridge_lib` 值完全
相同，属于纯重复；且桥库路径按平台不同（`.dylib`/`.dll`/`.so`），写在配置里
等于把 mac 路径固化成配置事实。这与 catpaw-cli 的收敛方向一致。

读取策略：进程内按 (mtime, size) 缓存，文件改动后下一次调用自动生效
（与主配置的 reload 解耦：路径变更不需要重启服务）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# config/provider_settings.json：与 model_proxy_config.json 同目录
SETTINGS_BASENAME = "provider_settings.json"

_cache: dict[str, object] = {"key": None, "data": {}}


def settings_path() -> str:
    """本机设置文件路径。

    可用 MODEL_PROXY_PROVIDER_SETTINGS 覆盖（测试与多实例隔离用）。
    """
    override = os.environ.get("MODEL_PROXY_PROVIDER_SETTINGS")
    if override:
        return os.path.expanduser(override)
    return os.fspath(Path(__file__).resolve().parent.parent.parent
                     / "config" / SETTINGS_BASENAME)


def load() -> dict:
    """读取并缓存整份设置；文件缺失/损坏一律按空设置处理（fail-open 到默认值）。

    损坏时不抛异常：这是"可选覆盖层"，坏文件不应该让服务起不来；
    调用方拿到的仍是可用默认值。
    """
    path = settings_path()
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        _cache["key"], _cache["data"] = (path, None, None), {}
        return {}
    if _cache.get("key") == key:
        return _cache["data"]  # type: ignore[return-value]
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, json.JSONDecodeError):
        data = {}
    _cache["key"], _cache["data"] = key, data
    return data


def section(provider: str) -> dict:
    """取某个 provider 的设置段（非 dict 或缺失返回空 dict）。"""
    raw = load().get(provider)
    return raw if isinstance(raw, dict) else {}


def get(provider: str, key: str, default=None):
    val = section(provider).get(key)
    return default if val is None else val


def reset_cache() -> None:
    """测试用：清空缓存。"""
    _cache["key"], _cache["data"] = None, {}


# 平台相关的桥库默认目录与文件名后缀
_BRIDGE_SUFFIX = {"darwin": ".dylib", "win32": ".dll", "linux": ".so"}


def bridge_lib_candidates() -> list[str]:
    """按优先级列出桥库可能的位置（文件名按当前平台选后缀）。

    1. 仓库内构建产物 `core/providers/catpaw_ide/go/dist/`
       —— 本地 `go build` 或 CI artifact 解压到这里即可直接用；
    2. 用户级安装位置 `~/.local/lib/`
       —— 标准安装位置，换机器/换平台无需改配置。

    **不提供配置项**：文件名后缀由平台决定，路径只在上述两处按序探测。
    自定义位置的需求通过把文件放到标准位置满足。
    """
    suffix = _BRIDGE_SUFFIX.get(sys.platform, ".so")
    name = f"libcatpaw_bridge{suffix}"
    dist = Path(__file__).resolve().parent / "catpaw_ide" / "go" / "dist" / name
    return [os.fspath(dist), os.path.expanduser(f"~/.local/lib/{name}")]


def default_bridge_lib() -> str:
    """桥库路径：返回第一个存在的候选；都不存在时返回用户级标准位置。

    返回不存在的路径是刻意的——调用方加载时会给出明确错误，
    而错误信息指向的位置就是用户应该放置桥库的地方。
    """
    candidates = bridge_lib_candidates()
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[-1]
