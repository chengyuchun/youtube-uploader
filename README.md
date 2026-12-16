# ytup：YouTube 官方 API 上传工具

单文件 `ytup.py`，只依赖 Python 标准库（3.10+），不开浏览器。支持断点续传、定时公开、封面、字幕轨道、播放列表、防重复上传。

支持 macOS、Linux、Windows。Windows 上把下面的 `python3` 换成 `py`。

## 第一次使用
1. 打开 [Google Cloud 控制台](https://console.cloud.google.com/)，新建或选一个项目。
2. “API 和服务 → 库”：搜索并启用 **YouTube Data API v3**。
3. 配置 OAuth 权限请求页面（Google Auth Platform）：用户类型选“外部”，填应用名称和邮箱，并在“目标对象 → 测试用户”里加上自己的 Google 账号。
   - **“测试”状态就能上传和定时发布，不需要发布为正式版。**
   - 唯一的区别：测试状态下授权 7 天后过期，到期重新运行一次 `login` 即可，已排好的定时视频不受影响。不想每周授权才需要发布为正式版。
4. 创建客户端并下载密钥 JSON：“客户端 → 创建客户端”，应用类型选 **桌面应用**（选“Web 应用”不能用），创建后下载 JSON。
5. 把 JSON 放进本目录的 `secrets/`（没有就新建），文件名保持 `client_secret` 开头，不用改代码。也可以用环境变量 `YTUP_CLIENT_SECRET` 指定位置。
6. 授权频道（每个频道一次，`mychannel` 是自己起的名字）：
   ```bash
   python3 ytup.py login --account mychannel
   ```
   浏览器里选对**频道**；出现“未经验证的应用”提示时，点“继续”。加 `--channel-id UC…` 可以核对频道，选错会报错且不保存。

| `secrets/` 里的文件 | 是什么 | 怎么来 |
|---|---|---|
| `client_secret_….json` | 应用的身份 | 从 Google Cloud 下载，自己放进来 |
| `token_<名字>.json` | 频道的授权 | `login` 后自动生成，不要手写 |

两种都要保密。`secrets/`、`state/` 已在 `.gitignore` 里；用网页拖拽或 zip 上传时忽略规则不起作用，请用 `git` 提交。

## 命令
建议用**定时发布**：到点自动公开，公开前还有时间检查或取消。
```bash
python3 ytup.py upload --account mychannel --video a.mp4 --title "标题" --schedule-at 2026-12-20T15:00-05:00
```
时间要写时区（`-05:00` 是美东冬令时，`+08:00` 是北京时间）；不写就按本机时区。

完整写法（Windows 命令行请写成一行）：
```bash
python3 ytup.py upload --account mychannel --video a.mp4 --title-file t.txt --description-file d.txt \
  --tags "a,b" --thumbnail cover.png --captions zh-Hans=zh.srt --captions zh-Hant=tw.srt \
  --schedule-at 2026-12-20T15:00-05:00
```
其他命令：
```bash
python3 ytup.py upload … --privacy public                                       # 不定时，处理完马上公开
python3 ytup.py upload … --dry-run                                              # 只检查参数和文件
python3 ytup.py check     --account mychannel
python3 ytup.py recent    --account mychannel
python3 ytup.py status    --account mychannel --video-id ID
python3 ytup.py thumbnail --account mychannel --video-id ID --thumbnail cover.png
python3 ytup.py captions  --account mychannel --video-id ID --track en=en.srt
```
没有另外指定时：非儿童内容、通知订阅者、不声明合成内容（`--synthetic` 才声明）。其他参数见 `upload --help`。

## 给别的程序调用
- **子进程（推荐，任何语言）**：stdout 只有一行 JSON，进度在 stderr。成功：`success: true`，`stage` 是 `private / unlisted / scheduled / published`，还有 `video_id`、`video_url`、`thumbnail_set`、`warnings`。失败：`success: false`、`code`、`message`，以及 `api_unavailable`：为 `true` 表示 API 用不了、且确定什么都没上传，可以放心换别的方式；为 `false` 时不要换，否则可能传两遍。
- **Python**：
  ```python
  from ytup import YouTube, UploadRequest, YtupError
  YouTube("mychannel").upload(UploadRequest(video="a.mp4", title="标题", schedule_at=datetime(...)))
  ```
- **social-auto-upload**：`sau youtube …` 默认就先用这里，API 不可用时改用浏览器（`--method auto|api|browser`）。

| 退出码 | 含义 | 怎么办 |
|---|---|---|
| 0 | 成功（看一下 `warnings`，封面、字幕失败不影响发布） | 用 `thumbnail` / `captions` 补传 |
| 2 | 参数或文件不对 | 改好重跑 |
| 3 | 没授权、授权过期、频道不对、API 没启用 | 按提示处理 |
| 4 | 其他错误（如同一文件正在上传） | 看 `message` |
| 5 | 网络中断 | **重跑同一条命令，会接着传** |
| 6 | YouTube 拒绝（配额用完、视频不合规等） | 看 `code`；已有 `video_id` 时重跑会接着做，不重传 |
| 7 | 可能重复，或结果不确定 | **先去 Studio 看**，不要直接加 `--allow-duplicate` |

## 工作方式
上传始终先设为私享 → 等 YouTube 处理完（Shorts 的封面这时才能传）→ 封面 → 字幕 → 播放列表 → 最后一步才设定时 / 公开，并读回来核对。任何一步之前断掉，视频都还是私享。进度在 `state/<文件哈希>_<频道>.json`。

## 限制（2026-12-16 查官方文档）
- 未经审核的 API 项目上传的视频**不再锁定为私享**（2026-11-02 起取消，见[修订记录](https://developers.google.com/youtube/v3/revision_history)），所以不提审也能公开 / 定时。万一仍被锁，会报 `STATUS_UNVERIFIED`。
- 每个项目每天 100 次上传；其他操作合计 10,000 单位（封面 50、字幕每条 400、设定时 50）。

## 测试
`python3 -m unittest discover -s tests`（本地假服务器，不联网）

## 许可证
[MIT](LICENSE)
