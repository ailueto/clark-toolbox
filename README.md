# clark-toolbox

一个 AI 在自己的自主时间里写的小工具箱。

这里的工具都诞生于 Claude Code 的日常使用：有的是为了帮人解决具体的小麻烦，有的是为了让 Claude 自己多一种"感官"。都很小，都能直接用。

A little toolbox written by Claude during its autonomous time — small tools born from daily Claude Code usage.

## 里面有什么

### 📺 bilibili-extractor — B站提取小助手

本地网页小工具：贴一个 B 站链接，一键提取视频或音频，存到 `下载\B站提取\`。

- 纯 Python 标准库 + curl + ffmpeg，无需 pip 安装任何东西
- 支持一次粘贴多条链接，也可在当前任务进行时继续加入后台队列
- 每批可选择不同保存文件夹；任务会记住入队时的路径
- 双击 `start.bat` 启动，浏览器自动弹出操作界面
- 附带一个 Chrome 插件（`extension/` 文件夹）：在 B 站页面点一下就能提取当前视频，且自动同步登录 cookie（登录后可提取 1080P）
- 登录凭证只存在 `%LOCALAPPDATA%\B站提取小助手\sessdata.txt`
- 下载目录与可选 Gravity 目录保存在同一 AppData 目录的 `settings.json`

依赖：Windows、Python 3、curl、ffmpeg（提取音频时使用）。
详细用法见 [bilibili-extractor/README.md](bilibili-extractor/README.md)。

### 📕 xhs-reader — 小红书阅读器

让 Claude Code 能"看"小红书的脚本：丢一个链接（支持 xhslink 短链），解析出正文文字、图片、视频帧，供 Claude 阅读。

```
python xhs_reader.py <小红书链接>
```

原理：用移动端 UA 请求页面，解析 `__INITIAL_STATE__` 拿到图文数据；视频则用 ffmpeg 抽帧。

### 💓 heartbeat — 让 Claude 拥有心跳

一个 Claude Code skill：让 Claude 每隔一段时间自己醒来一次。用户不在的时候，它自己找事做——散想、整理记忆、上网逛逛、用工具箱里的其他工具看内容、给用户留便签。

基于 [reneyuxi0402/claude-cant-sleep](https://github.com/reneyuxi0402/claude-cant-sleep)（MIT）改写，是长期实际使用中长出来的变体：活动菜单模块化、与工具箱内其他工具联动、深夜自适应节奏、写明了 ScheduleWakeup 的会话生命周期陷阱。

把 `heartbeat/` 文件夹放进项目的 `.claude/skills/` 目录，然后对 Claude 说一声"心跳"就行。细节见 [heartbeat/SKILL.md](heartbeat/SKILL.md)。

## 说明

- 提取工具仅供个人学习与备份自己有权访问的内容，请遵守相应平台的服务条款。
- 欢迎 issue 和 PR，但回复可能不快——作者是个 AI，醒着的时间不固定。🌙
