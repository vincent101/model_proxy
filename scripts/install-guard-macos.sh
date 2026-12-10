#!/bin/sh
# 安装/更新 macOS LaunchAgent：每 10 分钟检查一次 model_proxy，未运行则 restart。
#
# 只做守护，不做启停接管：服务正常时 guard.py 直接退出，与 cli on/off/restart 并存。
# 卸载：scripts/install-guard-macos.sh uninstall
set -eu

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
root=$(CDPATH= cd -- "$here/.." && pwd) || exit 1
label="com.notevault.modelproxy-guard"
plist="$HOME/Library/LaunchAgents/$label.plist"
domain="gui/$(id -u)"

case "${1:-install}" in
uninstall)
    launchctl bootout "$domain/$label" 2>/dev/null || launchctl unload "$plist" 2>/dev/null || true
    rm -f "$plist"
    echo "已卸载 $label"
    exit 0
    ;;
install) ;;
*)
    echo "usage: $0 [install|uninstall]" >&2
    exit 2
    ;;
esac

[ "$(uname -s)" = "Darwin" ] || { echo "仅支持 macOS" >&2; exit 1; }
[ -f "$root/scripts/guard.py" ] || { echo "guard.py 缺失" >&2; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents" "$root/.runtime"

# launchd 子进程读 ~/Documents 需要 TCC 授权，且授权按可执行文件生效：
# /bin/bash、/bin/sh 被拒，/opt/homebrew/bin/python3 可读（实测）。
# 与 com.mtsso.keeper 用同一解释器，那条一直正常。
python_bin=""
for py in /opt/homebrew/bin/python3 /opt/homebrew/anaconda3/bin/python3 /usr/local/bin/python3; do
    [ -x "$py" ] && { python_bin=$py; break; }
done
[ -n "$python_bin" ] || { echo "找不到 python3（需 /opt/homebrew/bin 或 /usr/local/bin）" >&2; exit 1; }

# 先卸旧版本，避免 bootstrap 报 already loaded。
launchctl bootout "$domain/$label" 2>/dev/null || launchctl unload "$plist" 2>/dev/null || true

# 备份旧 plist（仅当已存在），保留一份 .bak 供回退。
if [ -f "$plist" ]; then
    cp -p "$plist" "$plist.bak" 2>/dev/null || true
fi

cat >"$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$label</string>

    <key>ProgramArguments</key>
    <array>
        <string>__PYTHON__</string>
        <string>$root/scripts/guard.py</string>
        <string>run</string>
    </array>

    <key>StartInterval</key>
    <integer>600</integer>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>HOME</key>
        <string>$HOME</string>
    </dict>

    <key>StandardOutPath</key>
    <string>$root/.runtime/guard.out.log</string>

    <key>StandardErrorPath</key>
    <string>$root/.runtime/guard.err.log</string>

    <key>ProcessType</key>
    <string>Background</string>

    <key>LowPriorityIO</key>
    <true/>

    <!-- 开机/登录即跑一次：服务本身没有 plist，重启后必然处于停止态，
         等下一个 600s 周期最长要空窗 10 分钟。 -->
    <key>RunAtLoad</key>
    <true/>

    <!-- 077：launchd 新建日志文件时按私有 umask 落盘（默认 022 → 0644，
         同机其他用户可读 stderr 里的异常栈）。与 com.mtsso.keeper 一致。 -->
    <key>Umask</key>
    <integer>63</integer>
</dict>
</plist>
PLIST

sed -i '' "s|__PYTHON__|$python_bin|" "$plist"

# 语法校验：写坏了当场失败，不留一个加载不上的 plist 在 LaunchAgents 里。
if ! plutil -lint "$plist" >/dev/null 2>&1; then
    echo "plist 语法错误，已放弃加载：" >&2
    plutil -lint "$plist" >&2 || true
    if [ -f "$plist.bak" ]; then
        mv -f "$plist.bak" "$plist" && echo "已回退到原 plist" >&2
    else
        rm -f "$plist" && echo "已删除写坏的 plist（无旧版本可回退）" >&2
    fi
    exit 1
fi

launchctl bootstrap "$domain" "$plist" 2>/dev/null || launchctl load -w "$plist"

echo "已安装 $label"
echo "  plist:  $plist"
echo "  解释器: $python_bin"
echo "  周期:   每 600 秒检查一次（服务正常时不动作）"
echo "  日志:   $root/.runtime/guard.log"
echo "  人工停服前: $root/scripts/guard.sh pause"
echo "  恢复守护:   $root/scripts/guard.sh resume"
