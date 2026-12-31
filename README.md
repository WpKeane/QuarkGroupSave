# 夸克快存 · QuarkGroupSave

> 飞牛 fnOS 原生应用：把你在**本人夸克群聊**里收到的分享链接，按规则自动转存到**自己的夸克网盘**，并完成去重、统一命名与记录。

零第三方依赖（Python 3 标准库 + SQLite + Unix Socket），前端为原生静态页面，无构建步骤。

![概览](docs/screenshots/01-概览.jpg)
![任务](docs/screenshots/02-任务.jpg)
![资源](docs/screenshots/03-资源.jpg)
![设置](docs/screenshots/04-设置.jpg)

## 功能

- **读取群聊分享**：从已勾选的本人群聊中拉取最新消息，识别夸克网盘分享链接与标题，多群统一管理。
- **按任务自动转存**：每个任务独立配置匹配关键字（支持正则）、转存主目录、文件类型、重命名方案、递归子目录等；命中后保存到「主目录 / 任务名称」。
- **不重复保存**：目标目录已有同名文件自动跳过；同一链接只处理一次，资源页清晰显示 已转存 / 已跳过 / 转存失败。
- **只存最新 / 只留 N 个**：按文件名编号比较，只保存更新的；可只保留最近 N 个，多余的移入网盘回收站。
- **统一命名**：内置命名预设与自定义模板（`{YEAR}`、`{SXX}`、`{E}`、`{EXT}` 等），支持对已有文件批量重命名并预览。
- **定时计划**：按星期与时间点自动请求群聊并检查新链接；手动刷新不受限制。
- **记录与备份**：转存与请求记录可筛选、清理；配置与数据可一键导出备份。
- **界面**：移动端 / 桌面端自适应，支持白天、黑夜与自动主题。

界面内的「使用帮助」页面提供完整图文步骤。

## 安装（飞牛 fnOS）

1. 在 Releases 页面下载 `quarkgroupsave-<版本>-fnos-all.fpk`。
2. 飞牛「应用中心 → 手动安装」选择该文件。
3. 安装后从桌面或应用中心打开即可（网关路径 `/app/com-quarkgroupsave-app`）。

环境要求：fnOS ≥ 1.2.1202，应用会自动安装 `python312` 依赖，无需 Docker、无需额外端口。

## 首次使用

1. 设置页顶部账号行填入本人夸克网页版 Cookie（浏览器登录 `pan.quark.cn` 后从开发者工具复制请求头中的 `Cookie`）。
2. 确认「转存主目录」（默认预置 `/来自：分享`，可增删或点选）。
3. 「群聊」里获取账号群聊并勾选要读取的群。
4. 「任务」新建转存任务：任务名称、主目录、关键字、重命名方案、文件类型等。
5. 「资源」刷新拉取链接 →「任务」立即执行检查 →「概览」看统计与执行记录。

详细说明见应用内「设置 → 数据维护与说明 → 使用帮助」。

## 隐私与数据

- 所有数据（配置、消息、记录）只保存在本机应用数据目录的 SQLite 中，**不上传任何服务器**，无遥测。
- 网络请求仅发往夸克官方域名（`pan.quark.cn`、`drive-social-api.quark.cn`），使用你自己的 Cookie。
- Cookie 不会写入日志；但**导出的备份文件包含 Cookie**，请妥善保管。
- 详见 [docs/PRIVACY.md](docs/PRIVACY.md)。

## 项目结构

```
server/            后端（Python 标准库）
  quarkgroupsave.py  主服务：HTTP 服务、路由、调度、SQLite、API
  quark_save.py      夸克接口：转存、重命名模板、目录与去重逻辑
  extract.py         群消息解析：提取分享链接与资源名
  index.html         前端单页（原生 HTML/CSS/JS）
  ui/                共享 UI 框架（tokens / base / components / skins / ui.js）
fnos-app/          fnOS 打包壳
  manifest           应用清单（appname=com.quarkgroupsave.app）
  build.sh           打包脚本（fnpack，支持签名与版本自增）
  app/ui/config      网关入口（gatewayPrefix / gatewaySocket）
  wizard/ cmd/ config/  安装向导、生命周期回调、权限
tests/             离线回归测试
  test_tasks.py      链接解析、重命名、去重、过滤等 15 组断言
tools/make_icon.py 图标生成器（Pillow，仅生成图标时需要）
assets/icon.svg    图标矢量源文件
docs/              截图、隐私说明
```

## 开发与测试

后端只依赖 Python 3 标准库（3.10+ 建议）：

```bash
python3 tests/test_tasks.py     # 离线回归，全部通过输出 ALL PASS
```

## 打包（需 fnOS 环境与 `fnpack`）

```bash
cd fnos-app
./build.sh              # 未签名包，产物在 ../dist/packages/
./build.sh --sign       # 签名包，证书放 ../.private/fnos/developer.{key,crt}
./build.sh --no-bump    # 固定版本（不自动把 VERSION 末位 +1）
```

说明：`build.sh` 打包成功后会把根目录 `VERSION` 的末位 +1（开发迭代用），发版前用 `--no-bump` 或手动改 `VERSION`。
也可用环境变量 `QUARKGROUPSAVE_OUTPUT_DIR`、`QUARKGROUPSAVE_SIGN_KEY`、`QUARKGROUPSAVE_SIGN_CRT` 覆盖默认路径。

> 网关路径由 fnOS 按 `appname` 派生（点号换连字符），本应用 `appname=com.quarkgroupsave.app`，因此入口固定为 `/app/com-quarkgroupsave-app`，无法自定义为更短路径。

## 免责声明

- 本工具仅用于备份**你本人有权访问与保存**的个人内容，请遵守夸克网盘服务条款及当地法律法规。
- 本项目与夸克官方无任何关联，未内置任何账号、Cookie、群 ID 或第三方服务。
- 使用本软件产生的一切后果由使用者自行承担；软件按「现状」提供，不附带任何担保（见 LICENSE）。

## 许可证

[AGPL-3.0](LICENSE) © 2026 Keane

- 你可以自由使用、修改、分发本软件，包括商用；但**任何形式的分发或对外提供网络服务，都必须以 AGPL-3.0 开放完整修改后的源码**。
- 纯内部使用（不分发、不对外提供访问）无需公开源码。
- 不希望闭源商用或以云服务形式白嫖的，这正是本协议的作用；介意传染性开源的公司通常不会选用，属预期行为。

---

**English (short)**: QuarkGroupSave is a native app for fnOS (Feiniu NAS) that pulls Quark share links from the user's own Quark group chats and saves them into the user's own Quark Drive with dedupe, filtering and unified renaming. Python standard library only; all data stays local. Licensed under AGPL-3.0: any distribution or network service must release the full modified source under the same license.
