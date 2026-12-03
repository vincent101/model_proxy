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
import platform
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


# 平台 → vendor 目录名。桥库是平台+架构相关的二进制，不能混用。
# 目前 CI 产出 darwin/arm64 与 windows/amd64 两种；Linux 与 mac Intel 需自行构建。
_VENDOR_DIR = {
    ("darwin", "arm64"): "darwin-arm64",
    ("win32", "amd64"): "windows-amd64",
    ("win32", "x86_64"): "windows-amd64",
}


def _platform_key() -> tuple[str, str]:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        machine = "amd64"
    return sys.platform, machine


def vendor_bridge_lib() -> str | None:
    """仓库内自带的桥库路径（`vendor/<platform>-<arch>/`），不存在返回 None。

    随 git 分发，**clone 即用、无需构建**——这是新用户的默认来源。
    """
    suffix = _BRIDGE_SUFFIX.get(sys.platform, ".so")
    key = _platform_key()
    dirname = _VENDOR_DIR.get(key)
    if dirname is None:
        return None
    path = (Path(__file__).resolve().parent / "catpaw_ide" / "vendor"
            / dirname / f"libcatpaw_bridge{suffix}")
    return os.fspath(path) if os.path.isfile(path) else None


def bridge_lib_candidates() -> list[str]:
    """按优先级列出桥库位置（文件名按平台选后缀）。

    1. `vendor/<platform>-<arch>/`  仓库自带，clone 即用（新用户默认来源）
    2. `~/.local/lib/`              用户级安装位置（覆盖 vendor 用）
    3. `go/dist/`                   本地 `go build` 输出目录（开发时放最后，
                                    避免残留的旧构建盖掉正式产物）

    **不提供配置项**：文件名后缀与目录都由平台+架构决定。要换版本就替换
    对应位置的文件；要覆盖仓库自带版本，放到 `~/.local/lib/` 之前的位置
    不存在（vendor 优先），因此换版本请直接替换 vendor 内文件或在
    `go/dist/` 构建（仅供本地调试）。
    """
    suffix = _BRIDGE_SUFFIX.get(sys.platform, ".so")
    name = f"libcatpaw_bridge{suffix}"
    base = Path(__file__).resolve().parent / "catpaw_ide"
    out: list[str] = []
    vendored = vendor_bridge_lib()
    if vendored:
        out.append(vendored)
    out.append(os.path.expanduser(f"~/.local/lib/{name}"))
    out.append(os.fspath(base / "go" / "dist" / name))
    return out


def default_bridge_lib() -> str:
    """桥库路径：返回第一个存在的候选；都不存在时返回 vendor 期望位置。

    返回不存在的路径是刻意的——调用方加载时会给出明确错误，而错误信息
    指向的位置就是用户应该放置（或重新构建）桥库的地方。
    """
    candidates = bridge_lib_candidates()
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[0]
