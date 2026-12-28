#!/bin/zsh -f
umask 077
if [[ ! -t 0 || ! -t 1 ]]; then
  print -u2 '请在 Mac 上双击「安装与设置.command」，或在交互式终端运行。'
  exit 1
fi
export PATH="/opt/homebrew/bin:/usr/local/bin:/Library/Frameworks/Python.framework/Versions/3.12/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
if command -v python3.12 >/dev/null 2>&1; then
  python3.12 -IB "${0:A:h}/wizard.py"
  result=$?
else
  print -u2 '请先安装 Python 3.12，再双击运行。直连米家还需要 Node.js 22 或更新版本。'
  result=1
fi
read -r '?按回车关闭窗口。'
exit "$result"
