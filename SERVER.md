# 私人服务器 · 可选

只需要米家原生规则时，直接在[桌面向导](README.md)选 1 即可。只有要通过自有主机连接米家或管理已在运行的旧任务，才需要以下设置。新版不再为新规则开启每分钟检查。

配对后，设备查询、控制、创建和管理规则都使用服务器登录的米家账号。桌面不会把原登录和规则库上传过去。每个账号使用独立的系统用户、数据目录和服务实例，同一账号只运行一个调度器。请只连接自己信任的服务器。

## 1. 初始化并登录

以下示例面向新安装，使用 Linux、systemd 和 Caddy。以前已经运行服务的用户请沿用原有账户、目录和服务名称，无需再开一个调度器。请先准备 Python 3.12（含 venv）、Node.js 22+、独立非特权用户 `yiyu`，以及自己的域名和 HTTPS。把包解压到 `/opt/yiyu-mijia`，确保服务用户可读。以下安装和登录命令由该用户在私人终端中运行，使用可写的独立主目录。

```sh
cd /opt/yiyu-mijia
umask 077
DATA=/var/lib/yiyu-mijia/data
python3.12 -IB setup.py --data-dir "$DATA"
python3.12 -IB setup.py --data-dir "$DATA" --host-init
python3.12 -IB setup.py --data-dir "$DATA" --scene-login
```

示例假定用户主目录为 `/var/lib/yiyu-mijia`，该目录已存在、归服务用户所有且权限为 0700。若在远程主机上，请通过自己的 SSH/SFTP 连接私下查看终端指定的二维码，避免公开提供图片。用手机米家扫码确认，随后运行下列命令。若提示仍在等待，再运行一次第一行。

```sh
python3.12 -IB setup.py --data-dir "$DATA" --scene-poll
python3.12 -IB setup.py --data-dir "$DATA" --check
python3.12 -IB setup.py --data-dir "$DATA" --pair-code
```

配对码是长期有效、可控制设备的 43 位密钥。只在私人终端查看，将它直接输入自己的桌面向导。不要放进聊天、命令行参数、URL 或日志。服务器的 `pairing-key` 和桌面的 `server-link.json` 都含有密钥。

## 2. 启动服务

可先前台运行 `python3.12 -IB setup.py --data-dir "$DATA" --serve`。默认只监听 `127.0.0.1:8765`。改用 systemd 前按 Ctrl+C 停止前台服务。核对示例中的用户、Python 绝对路径、Node.js 所在的 PATH 及数据目录，再由管理员安装服务。

```sh
sudo install -m 0644 yiyu-mijia.service.example /etc/systemd/system/yiyu-mijia.service
sudo systemctl daemon-reload
sudo systemctl enable --now yiyu-mijia.service
sudo systemctl status yiyu-mijia.service
```

将 `Caddyfile.example` 中的域名换成自己的域名，合并到现有 Caddy 配置，校验后重载。只转发 `POST /mykaki/v1`，保留 Authorization 和 X-Mykaki-Instance 请求头及响应中的实例标识。请勿公开 8765 端口或记录密钥与请求体。该接口仅供桌面插件配对，不是可直接添加到 ChatGPT 的 MCP 地址。

## 3. 配对并验证

在电脑上打开“安装与设置”，选 2，输入 HTTPS 根地址，例如 `https://home.example.com`，再输入配对码。插件会检查调度器、米家登录和服务实例。配对成功后重启插件。可在桌面包目录执行 `python3.12 -IB setup.py --status` 检查本机设置，`mode` 应为 `server`。

先说“列出我家的设备，再预览每天 22 点关书房灯，不要保存”。核对设备和预计执行方。预览不会控制设备。创建后，`native` 表示米家执行，`local` 表示私人服务器执行。若连接中断或结果不确定，先检查原规则，插件不会另走桌面直连重复提交。

0.6.1 的桌面端与配对服务端须同步升级。创建必须携带同一连接完整预览的单次编号。暂停、恢复、删除、核对和诊断要求有效的托管短码。配对后使用该主机的数据目录和记忆，桌面端已有的偏好不会自动上传。旧版客户端缺少必需字段时请刷新工具清单，不能退回另一条连接补建。

全屋体检由可信桌面 MCP 客户端交互授权。客户端不支持确认时停止。私人主机收到的是所有者连接传来的范围，不能独立证明人是否点击。请勿共享密钥或使用自动应答的客户端。

新建规则在米家无法保存时会停止。auto 和 native_only 都不会生成轮询任务。若有独立的推送执行器，须另行核实授权、条件与去重。以下仅适用于升级前已启用的旧任务。旧版服务器每分钟检查一次，不补跑错过的时间。传感器阈值需要相邻两次有效读数从不满足变为满足，短暂变化可能错过。人体移动、按钮等瞬时事件和无法回读的目标属性只交给米家。停用保存或指定只在米家创建的规则也不会转交服务器。

## 4. 更换或退出

1. 先在旧连接核对待确认的规则，并暂停由旧服务器执行的规则。桌面端重新打开向导，选 1 恢复直连，或选 2 配对新服务器。完成后重启插件。各端的规则短码与记录分别保留。
2. 退役旧实例时执行 `sudo systemctl disable --now yiyu-mijia.service`，同时撤下对应的代理配置。停服和解绑都不会删除或停用米家已保存的自动化。
3. 仅当旧服务器已确定永久停用、无法在线解绑时，才在桌面包目录执行 `python3.12 -IB setup.py --detach-offline`。该命令无法停止远端任务。随后重新打开向导完成直连登录。
