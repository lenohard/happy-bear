# iOS Audiobook Player — Agent Guide
**Repo**: https://github.com/lenohard/happy-bear | **Build**: iPhone 17 Pro simulator | **Note**: `./local/` is tracked by git

## Project Overview
iOS audiobook player for Baidu Cloud Drive (百度云盘). Import, manage, and play audio files with AI-powered transcription and summaries.

**Tech Stack**: SwiftUI + ObservableObject · AVFoundation + MobileVLCKit · GRDB (SQLite) · CocoaPods · async/await

## Architecture & Key Patterns
- **MVVM**: Dedicated ViewModels for complex views (e.g. `CollectionDetailViewModel`). Call GRDB from `async` methods, never synchronous wrappers.
- **High-Frequency State**: Use `PlaybackClock` (dedicated ObservableObject) for timeline ticks — never publish from main `AudioPlayerViewModel`.
- **Scroll Performance**: Preload images to NSCache in `Task.detached`. View `onAppear` checks cache synchronously.
- **Background Tasks**: iOS suspends polling/sockets. Check job status on `scenePhase` foreground resume.
- **Data Model Names**: `AudiobookCollection.title` vs `AudiobookTrack.displayName` (no `title`). Use `localizedCaseInsensitiveContains` for search.
- **DB Sync**: Simple file-based — `library.sqlite` in iCloud-synced container. No CloudKit unless explicitly needed.

## Video & Audio Playback
- **Format Routing**: MP4/MOV → AVPlayer. MKV/WebM → VLC audio-only (`startVLCAudioPlayback()`). Use `PlayableMediaFormat.requiresVLC()`.
- **VLC Threading**: All `player.drawable` ops on main thread (`Thread.isMainThread` guard + `DispatchQueue.main.async`). Fixes OpenGL crashes.
- **VLC Drawable Rebinding**: `VLCHostView` rebinds drawable in `layoutSubviews()` and `updateUIView()` when reopening minimized session.
- **Scrubbing**: `seek(to:resumeAfterSeek:)` resumes inside seek completion handler. `isScrubbingActive` flag prevents `timeControlStatus` observer interference. Never call `play()` before async seek completes.
- **Background Audio Startup**: Activate session + background task before each play. `resumePlaybackIfStalled()` on foreground resume. Guard `.paused` observer with `lastPlayRequestDate == nil`.
- **Video Presentation**: `VideoPresentationMode` enum (hidden/fullscreen/mini). PiP restore delegates to sheet via `restoreUserInterfaceForPictureInPictureWithCompletionHandler`.

## SwiftUI & UI
- **Overlays vs Sheets**: `overlay()` doesn't render above sheets. Use separate `UIWindow` (level `.alert + 1`) for persistent UI (floating bubble).
- **Nested ScrollViews**: Avoid nesting if using `ScrollViewReader.scrollTo()`.
- **Swipe Actions**: Use `.labelStyle(.iconOnly)` for centering.
- **Type-Checker Timeout**: Split long modifier chains with `let` variables (≤10 modifiers each). Follow `viewWith*` naming convention. Extract large `.onChange`/`.onAppear` closures to methods.

## Baidu & Networking
- **WebSocket**: Wait for `didOpenWithProtocol`. Fresh `URLSession` per request.
- **SSML/XML**: Escape `&`, `<`, `>` before embedding. Malformed XML drops connection silently.
- **Collection Refresh**: Fixed folder paths — renaming source folder in Netdisk breaks refresh.
- **Streaming**: Baidu Netdisk does not natively support WebM streaming.

## Build & Xcode
- **Workspace**: No `.xcworkspace` — use `-project AudiobookPlayer.xcodeproj` (always `ls *.xcworkspace` first to verify).
- **CocoaPods**: Run `pod install` after Podfile changes. Use `pod deintegrate && pod install` to reset framework issues.
- **Database Locked**: `killall xcodebuild` and clear DerivedData.
- **Duplicate Body**: "Declaration only valid at file scope" usually means duplicate `var body: some View`.
- **Warnings**: Many warnings in project — filter with `2>&1 | grep -E "error:|BUILD"` by default.
- **tmux + grep**: grep filtering causes tmux stall false positives during long builds. Use `subscribe=false` or pipe to log file.
- **TestFlight Upload**: `asc builds upload` needs `.ipa` not `.xcarchive`. Create IPA: `mkdir Payload && cp -R xcarchive/Products/Applications/HappyBear.app Payload/ && zip -r HappyBear.ipa Payload/`.
- **Catalyst**: Enable Keychain Sharing for unsigned Mac DMGs.
- **DMG**: `scripts/package-maccatalyst-dmg.sh` with optional `SIGN=1 NOTARIZE=1`.

## Chapter Support
- Parent folder name = chapter. Files at root = nil chapter. `chapterGroups` computed in ViewModel. Optional — old data displays flat list.

## Key Files
| Category | Files |
|----------|-------|
| **Main Views** | `ContentView.swift`, `LibraryView.swift`, `SmartView.swift`, `PersonalView.swift` |
| **Playback** | `AudioPlayerViewModel.swift`, `FloatingPlaybackBubbleView.swift`, `VLCVideoPlayerView.swift` |
| **Collection** | `CollectionDetailView.swift` + `CollectionDetailViewModel.swift` |
| **Import** | `CreateCollectionView.swift`, `CollectionBuilderViewModel.swift`, `BaiduNetdiskBrowserView.swift` |
| **AI/STT** | `TranscriptionManager.swift`, `AIGatewayViewModel.swift`, `AIGenerationManager.swift` |
| **Data** | `LibraryStore.swift`, `GRDBDatabaseManager.swift`, `AudioCacheManager.swift` |
| **Auth** | `BaiduAuthViewModel.swift`, `BaiduNetdiskClient.swift`, `AliyunAuthViewModel.swift` |
| **Format** | `PlayableMediaFormat.swift` |

## Workflow
- **Docs**: Use `local/feat/*.md` for feature reference. Update related docs after confirmed changes.
- **Icons**: `./scripts/generate-app-icons.sh <source-image-path>`
- **pbxproj**: Never edit manually — use Xcode UI to add files.

## Recent Progress
- **Jul 2026**: Background audio startup protection, scrub resume fix (seek-completion resume), build 26.
- **May 2026**: Global search across collections/tracks. v0.3.2 build 19.
- **Apr 2026**: Remote STT server fix (Tailscale Serve misconfiguration).
- **Feb 2026**: Chapter support for collections with subfolders.
- **Dec 2025**: VLC audio-only, MVVM refactor, RSS support, floating bubble, playback features.

## Local Ops (本机运维，不随仓库分发)

> 本机运行环境专用说明（原 `AGENTS.override.md` 内容并入）。路径、launchd 标签、端口均针对这台 Mac mini；换机器时按实际环境调整。

### Remote Jobs Server (local service)

- **FastAPI server**: running on `http://0.0.0.0:8081` (uvicorn from `server/.venv`)
- **Auth token**: 环境变量 `REMOTE_JOBS_TOKEN`（值只存在 launchd plist `~/Library/LaunchAgents/com.happybear.remote-jobs.plist` 里，**不要写进仓库文件**）
- **Tailscale HTTPS URL**: `https://mathemac-mini.tailb0587a.ts.net/` (tailnet only, proxies to port 8081)
- **Tailscale Serve config**: `tailscale serve --bg --https=443 http://127.0.0.1:8081`
  - To verify: `tailscale serve status`
  - To reset & reconfigure: `tailscale serve reset && tailscale serve --bg --https=443 http://127.0.0.1:8081`
- **Server logs**: `~/Library/Logs/happy-bear/remote-jobs.log` and `remote-jobs-error.log` (launchd-captured stdout/stderr); app rotating logs in `/Volumes/Mote/happy-bear-data/logs/`

#### Launch Management (launchd)

The service runs as a user LaunchAgent — **do not start it manually**, launchd auto-starts at login and auto-respawns on crash.

- **Label**: `com.happybear.remote-jobs`
- **Plist**: `~/Library/LaunchAgents/com.happybear.remote-jobs.plist`
- **Config**: `RunAtLoad=true`, `KeepAlive.SuccessfulExit=false` (respawns on non-zero exit)
- **Working dir**: `/Users/mathe/projects/happy-bear/server`
- **Env vars set in plist**: `HAPPYBEAR_DATA_ROOT` (`/Volumes/Mote/happy-bear-data`), `REMOTE_JOBS_TOKEN`, `REMOTE_JOBS_STORAGE`, `REMOTE_JOBS_DATABASE_URL` (`postgresql://audiobook:audiobook@127.0.0.1:5432/audiobook_jobs`), `SONIOX_API_KEY`, `VERCEL_AI_GATEWAY_API_KEY`
- **ProgramArguments**: `server/scripts/start-remote-jobs.sh`（先等外置卷就绪，再 exec uvicorn）

Common operations:
```bash
# Status / PID
launchctl list | grep com.happybear.remote-jobs

# Restart (clean kill + relaunch)
launchctl kickstart -k gui/$(id -u)/com.happybear.remote-jobs

# Stop (will auto-respawn unless unloaded)
launchctl kill TERM gui/$(id -u)/com.happybear.remote-jobs

# Disable / enable (survives reboot)
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.happybear.remote-jobs.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.happybear.remote-jobs.plist

# Reload after editing the plist
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.happybear.remote-jobs.plist && \
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.happybear.remote-jobs.plist
```

#### Manual Start (only if launchd is unloaded, e.g. for debugging with `--reload`)
```bash
cd /Users/mathe/projects/happy-bear/server
REMOTE_JOBS_TOKEN=<见 plist> HAPPYBEAR_DATA_ROOT=/Volumes/Mote/happy-bear-data REMOTE_JOBS_DATABASE_URL=postgresql://... \
  uvicorn app.main:app --host 0.0.0.0 --port 8081 --reload
```

- **Quick health check**: `curl -s http://localhost:8081/v1/jobs?limit=1 -H "Authorization: Bearer $REMOTE_JOBS_TOKEN"`

#### Library Server (PolarBear 书库 API + 网页客户端)

- **FastAPI app**: `app.library_app:app` in `server/`，监听 `http://127.0.0.1:8082`
- **无鉴权**: 不校验 token（用户决定）。仅靠 Tailscale tailnet 保护，**必须**只绑 `127.0.0.1`，绝不能绑 `0.0.0.0`
- **Tailnet HTTPS URL**: `https://mathemac-mini.tailb0587a.ts.net:8444/`（tailnet only，代理到 8082）
  - 配置命令：`tailscale serve --bg --https=8444 http://127.0.0.1:8082`
  - 注意：本机 shell 有 `HTTPS_PROXY`，curl 访问 tailnet 域名需加 `--noproxy '*'`
- **数据库源**: iCloud `library.sqlite`（只读快照到 `/Volumes/Mote/happy-bear-data/data/library/`）
- **网页客户端**: 同一进程在 `/` 提供 `server/web`（手机/桌面响应式，无需安装，无登录页）
- **LaunchAgent**: `com.happybear.library-server`（`~/Library/LaunchAgents/`）
  - 重启：`launchctl kickstart -k gui/$(id -u)/com.happybear.library-server`
  - 状态：`launchctl list | grep com.happybear.library-server`
  - 日志：`~/Library/Logs/happy-bear/library-server.log`、`library-server-error.log`
- **冒烟测试**: `server/.venv/bin/python server/scripts/smoke_library_api.py`

#### iOS App Config (Settings → Remote Jobs)
- Base URL: `https://mathemac-mini.tailb0587a.ts.net`
- Auth Token: 与 `REMOTE_JOBS_TOKEN` 相同的值（见 plist）

### 数据根目录（外置卷 `/Volumes/Mote/happy-bear-data`，2026-12-06 迁移）

运行时数据不再放在仓库目录（`server/storage`、`server/data`、`server/logs` 已迁走，**仓库内不留软链接**）：

| 目录 | 用途 |
|---|---|
| `storage/` | Remote Jobs 任务产物（79 个 job 目录，约 3.1 GB） |
| `data/library/` | PolarBear 书库快照 + `ai-config.json` / `ai-jobs.sqlite`（含 `recovery/`） |
| `data/covers/` | 封面缓存 |
| `data/media/` | media manifest（`manifest.sqlite`）+ 少量历史音频 |
| `logs/` | 应用滚动日志（worker / access） |

- 代码统一从 `HAPPYBEAR_DATA_ROOT`（默认 `/Volumes/Mote/happy-bear-data`）派生：`app/config.py` 的 `data_root()` / `require_data_root()`；`app/main.py` 日志目录、`app/library.py` 快照与封面、`app/media_mirror.py` 默认根目录都走它。
- `POLARBEAR_MEDIA_ROOT` 仍是 `/Volumes/Mote/PolarBearMedia`（1.5 GB 音频镜像，本次未搬动）。
- PostgreSQL `jobs.input_path` / `jobs.result_path` 存的是绝对路径，迁移时已批量 rebase 到新前缀（78 + 38 行）。
- launchd 捕获日志在 `~/Library/Logs/happy-bear/`：**launchd 不允许 StandardOut/ErrorPath 指到外置卷**（xpcproxy `deny file-read-data`，job 直接 exit 78 "spawn failed"）。
- **launchd job 里的外置卷限制**：`/bin/sh`、`/bin/mkdir`、`/bin/ls`、`/usr/bin/touch` 访问 `/Volumes/Mote` 全部 `Operation not permitted`，而 `server/.venv/bin/python` 可正常读写。所以启动脚本的存在性/可写性检查用 venv python（`ready()`），不要在启动脚本里用 shell 文件操作碰外置卷。
- 卷没挂载时：启动脚本最多等 120 秒，然后写 `/tmp/happybear-*.log` 并以 exit 1 退出；不会回落到仓库目录写数据。

#### 回滚（把数据搬回仓库目录）
```bash
launchctl bootout gui/$(id -u)/com.happybear.library-server
launchctl bootout gui/$(id -u)/com.happybear.remote-jobs
rsync -a /Volumes/Mote/happy-bear-data/storage /Volumes/Mote/happy-bear-data/data /Volumes/Mote/happy-bear-data/logs \
  /Users/mathe/projects/happy-bear/server/
# 代码/plist 改回：设 HAPPYBEAR_DATA_ROOT=/Users/mathe/projects/happy-bear/server（目录布局等同 storage/data/logs），
# 或撤销 app/*.py 的 data_root() 派生并恢复 plist 里的旧路径（迁移前备份：~/Library/Application Support/happy-bear/plist-backups/）。
docker exec -i postgresql psql -U audiobook -d audiobook_jobs -c \
  "update jobs set result_path=replace(result_path,'/Volumes/Mote/happy-bear-data/storage/','/Users/mathe/projects/happy-bear/server/storage/'), input_path=replace(input_path,'/Volumes/Mote/happy-bear-data/storage/','/Users/mathe/projects/happy-bear/server/storage/') where result_path like '/Volumes/Mote/happy-bear-data/%' or input_path like '/Volumes/Mote/happy-bear-data/%';"
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.happybear.library-server.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.happybear.remote-jobs.plist
```