# 第三方来源与改动

本项目以 GNU GPL v3 或更新版本提供，许可标识为 `GPL-3.0-or-later`。请保留 [LICENSE](LICENSE) 及相关源文件中的署名和声明。下列项目的名称及商标属于相应权利人。

| 来源 | 使用方式 |
| --- | --- |
| chenbong / [mijia-cloud-skill](https://github.com/chenbong/mijia-cloud-skill/tree/db7e2b989731ac2be20f3503b97766c404ab0f3d) · GPL-3.0-or-later | [server/mijia-cloud](server/mijia-cloud) 按原样保留固定提交中的四份脚本、README 和许可证。用于登录和访问米家设备、场景 |
| ZZX-Cui / [zzx-mijia-app-cli 0.1.5](https://github.com/ZZX-Cui/zzx-mijia-app-cli/tree/24505578d95e37932af42296ef8344cfb38a7346) · GPL-3.0-or-later | [native_mijia.mjs](server/native_mijia.mjs) 和 [automation_catalog.mjs](server/automation_catalog.mjs) 参考并改编上游 `src/scenes.js`、`src/scene-review.js` 的联动卡查询、编码与核对逻辑 |
| [mi-home-cli 0.1.3](https://pypi.org/project/mi-home-cli/0.1.3/) | 首次安装时通过 pip 获取。用于设备注册表、MIoT 规格与旧版设备授权兼容 |
| [FastMCP](https://pypi.org/project/fastmcp/)、[HTTPX](https://pypi.org/project/httpx/)、[Uvicorn](https://pypi.org/project/uvicorn/) | 首次安装时通过 pip 获取。用于工具注册、客户端通信和可选的私人服务 |

2026-12-28，一语联动 0.3.0 增加了独立数据目录、桌面安装与本地 MCP 入口。适配层复用已授权的会话，限定到同一家庭的设备，增加了单条件单动作校验、冲突检查、停用创建后回读、可选服务器配对与防重复执行。

安装依赖及版本范围见 [server/portable-requirements.txt](server/portable-requirements.txt)。各依赖保留自己的许可证。内置上游 README 描述独立项目的用法，本项目的安装和支持范围以[根目录 README](README.md) 为准。

0.3.1 预览版使用「一语联动」作为产品名，更新了桌面插件标识、公开文档和安装入口。既有登录位置、私人服务器的通信协议和规则数据格式保持兼容。

0.4.0 预览版新增通用的自动化场景推理技能、随包安装校验和离线测试。保留既有连接方式和设备控制范围。

0.5.1 预览版扩充原生复合条件、动作顺序、同房间证据和托管删除校验。组合条件的编码参考上表 zzx-mijia-app-cli 版本的 `src/conditions.js`。内置米家客户端保持原样。
