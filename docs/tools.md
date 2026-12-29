# MCP 工具速查

通常只需要说出想要的效果。下面这份表用于调试客户端或检查授权范围。实际参数以客户端获得的工具清单为准。

| 工具 | 请求示例 | 影响 |
| --- | --- | --- |
| `mijia_home_overview` | 帮我看一下家里的设备 | 列出房间与候选传感器，不查规则和历史 |
| `mijia_automation_audit` | 检查家里的自动化是否冲突或闲置 | 每次交互确认。默认只读检查，另选同意才汇总最新一页记录 |
| `mijia_home_memory` | 书房多冷算冷 | 查当前账号、家庭和房间的偏好及有效性 |
| `mijia_home_memory_update` | 以后书房 18℃ 以下算冷 | 保存或删除已确认的偏好、设备用途或场景信号，不动原规则 |
| `mijia_automation_diagnose` | 这条规则昨晚有执行吗 | 按托管短码查询米家最近一页中近 24 小时的执行记录 |
| `mijia_devices` | 列出书房的设备 | 查询清单 |
| `mijia_state` | 挂灯现在亮着吗 | 读取常用状态 |
| `mijia_capabilities` | 卧室空调能调哪些参数 | 读取属性、动作、事件和可选联动 |
| `mijia_property_read` | 读一下空调的设定温度 | 读取一个属性 |
| `mijia_control_preview` | 看看设为 24℃ 行不行，别执行 | 检查单次控制 |
| `mijia_control` | 把刚才那台空调设为 24℃ | 立即写入设备 |
| `mijia_automation_preview` | 预览书桌有人时开挂灯 | 只检查联动，不创建 |
| `mijia_automation_create` | 保存这条规则，先停用 | 创建规则，按请求决定是否启用 |
| `mijia_automations` | 看看经这个插件创建了哪些自动化 | 查询此连接的托管记录和授权状态 |
| `mijia_automation_manage` | 核对、暂停、恢复或删除指定规则 | 仅处理当前连接的短码，核对会更新本地记录 |

## 全屋检查

`home` 只指定一个当前可用家庭，留空须能唯一确定。`include_usage=true` 只会增加一个允许汇总近 30 天执行次数的选项，不能代替主人同意。没有可用的客户端确认界面就停止。规则和按需统计来自相同账号与家庭，切换或不一致不返回报告。

`rules` 包含报告序号、名称、摘要、启停、引用及线索。只有 `usage=ok` 才返回 `records`。历史最多一页 1000 条，零次和未查询不同。`findings` 中的相反动作、重复定义、循环、不可同时成立的条件、标题疑点、长延时和测试名称都要结合实际用途复核。摘要只展示部分卡片，不能替代完整规则。超过体积或结构限制时可能停止或报告不完整。报告编号不能用于管理动作，修改旧规则必须另行授权。

## 提交前的核对

创建时把成功预览的 `preview_id` 和原参数一起传回同一个连接。有效期 10 分钟，每次提交消耗一个编号。预览时仅在该连接的规则库中缓存随机编号、摘要和到期时间，最多 32 条，下次预览清过期项。编号不会代替用户授权。若收到 `preview_required`，先核实是否已有规则，不能重复提交。使用服务器时，桌面和服务端都应更新到 0.6.1。

`conflict_level=warning` 提示可能同向执行，`block` 阻止提交。已知回环、相反设定或无法安全解析的重叠必须先查明。`either_order=true` 表示两种先后顺序都需要触发，`respect_manual_off=true` 表示同一轮尊重手动关闭。当前工具收到任一严格要求会停止，不自动退化成一条更宽松的规则。

## 书桌示例

调用 `mijia_automation_preview` 预览一条计划保存在米家、初始停用的规则。预览本身不会创建规则或切换灯光。

```json
{
  "name": "书桌亮灯",
  "sensor": "书桌",
  "property": "event.motion",
  "presence": "movement",
  "query": "挂灯",
  "action": "on",
  "mode": "native_disabled"
}
```

`sensor` 和 `property` 描述触发来源，`query` 和 `action` 指定目标和动作。只有读到合适的设备与事件卡，才有可能创建。灯和传感器的名称会按家庭、房间和设备能力消歧，多个匹配时需补充信息。传感器上报移动时可能再次开灯，手动关灯不等于暂停自动化。

| 创建模式 | 行为 |
| --- | --- |
| `native_disabled` | 只在米家保存，回读确认停用 |
| `native_only` | 只在米家创建并尝试启用 |
| `auto` | 兼容旧参数，新建规则时等同 `native_only`，不会自动转轮询 |

## 组合条件和多动作

例如“允许任何人到书桌。书桌有移动时，如果书房温度低于 18℃，打开空调并设到 24℃”。用实际清单中的名字和联动卡替换下面的示例。只传给预览工具，不会保存。

```json
{
  "name": "书房低温时开空调",
  "presence": "movement",
  "logic": "all",
  "conditions": [
    {"sensor": "书桌人体传感器", "property": "event.motion"},
    {"sensor": "书房温湿度计", "property": "temperature-humidity-sensor.temperature", "operator": "lt", "threshold": 18}
  ],
  "query": "书房空调",
  "action": "property",
  "operation": "air-conditioner.on",
  "value": true,
  "actions": [
    {"query": "书房空调", "action": "property", "operation": "air-conditioner.target-temperature", "value": 24}
  ],
  "mode": "native_disabled"
}
```

- `all` 首项触发时，检查后续状态。人先到后来才冷，不会在温度变化时重算。用 `at` 定时触发时，所有条件都要在该时刻成立。`any` 表示各项独立触发，不能用来要求两件事同时成立。
- 用户说“只有我”要传 `presence=self`。没有可用的本人身份依据时停止。持续有人要传 `occupied` 并核对在场状态。一条移动事件、家人进门或房间变冷都不能证明本人在场。
- 顶层为首动作，`actions` 只列追加的步骤。只要求开机就不要自行加设定温度。每一步都须有批准使用的米家卡。
- 只做某一天必须用 `once_date`。本版不能保证原生单次执行时返回不支持，不会改成每周任务。

## 怎样判断结果

- `native` 表示米家执行，`local` 表示配对的私人服务器执行。工具只能管理当前连接登记的规则，换连接不会转移原短码。
- `active` 表示已启用，`paused` 表示已停用。`pending` 或超时时应先用原短码核对，不能重发、拆成多条或转到其他连接。
- 即时操作中 `accepted` 只表示请求被受理，`verified` 为真才表示已回读目标值。查询到设备在线不能证明它已打开。
- 先用 `check` 核对短码。仅获授权后用 `delete` 删除同一连接托管、定义和状态匹配的米家规则。只有 `deleted` 表示已确认删除，`delete_pending` 须先核对，不重发。原规则在手机端被删时会返回 `missing`，不会自动重建。

返回[安装说明](../README.md)。
