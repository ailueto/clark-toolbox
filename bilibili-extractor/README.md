# B站提取小助手

一个仅在本机运行的 B 站媒体保存工具，支持视频、M4A、MP3、批量后台队列和断点续传。

## 主要功能

- 一次粘贴多个 BV、`bilibili.com` 或 `b23.tv` 链接
- 第一条任务进行时仍可继续添加，按提交顺序依次完成
- 每批可更换保存文件夹；已排队任务保留提交时的目标目录
- 浏览器插件自动同步 B 站登录状态
- 视频清晰度/音频码率、进度、暂停与继续
- 可选复制到用户配置的 Gravity 专注媒体库

## 运行

需要 Windows 10/11、Python 3、系统 `curl` 和 [FFmpeg](https://ffmpeg.org/download.html)。

```powershell
python app.py
```

也可以双击 `start.bat`。页面会打开 `http://localhost:8766`。

## 浏览器插件

在 Chrome / Edge 扩展程序页面开启开发者模式，选择“加载已解压的扩展程序”，指向
`extension/`。登录 B 站后打开视频页面，点击插件即可把当前视频加入后台队列。

SESSDATA 只发送给本机 `127.0.0.1:8766`，并保存在：

```text
%LOCALAPPDATA%\B站提取小助手\sessdata.txt
```

它不会写进源码目录，也不应提交或粘贴到 issue。

## 文件夹规则

页面中的路径是“下一批任务”的保存位置。任务入队时会锁定当时的路径，因此可以在同一个
后台队列里把不同批次分别保存到不同文件夹。下载路径和可选 Gravity 路径保存在：

```text
%LOCALAPPDATA%\B站提取小助手\settings.json
```

## 构建免安装版

仓库不提交大型二进制。准备好 `ffmpeg.exe` 后可以运行：

```powershell
python -m PyInstaller --noconfirm --clean --onefile --noconsole `
  --name "B站提取小助手" `
  --add-binary "ffmpeg.exe;." app.py
```

分发包含 FFmpeg 的构建前，请确认该构建所适用的 LGPL/GPL 条款并履行相应义务。

## 说明

本项目不隶属于哔哩哔哩，也未获得其背书。请只保存你有权下载和使用的内容。
