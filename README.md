# NAS Live Recorder

[![Python](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2088FF.svg)](https://www.docker.com/)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-Enabled-green.svg)](https://ffmpeg.org/)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

面向 NAS 和私有云常驻运行的直播自动化录制与 Web 管理控制台。本项目底层桥接了 `ihmily/DouyinLiveRecorder` 核心解析逻辑，同时集成了 `yt-dlp`、`streamlink` 和直链解析，支持在 Web 端完成所有配置、巡检调度、画面预览及文件管理。

无论是在飞牛 FNOS、群晖 Synology、威联通 QNAP，还是各种 Linux/Docker 环境中，均可通过 Docker Compose 一键部署并常驻运行。

---

## 核心功能

### Web 可视化管理
- **纯网页交互**：无须进入 SSH 终端，直接在浏览器完成配置修改、状态查看和文件管理。
- **配置向导**：初次启动无配置文件时，自动引导完成巡检周期、磁盘预留和首个直播间的配置。
- **系统仪表盘**：实时展示服务器运行时间、存储空间占用比例、录制切片文件总数及总体积。

### 直播巡检与画面预览
- **开播状态与录制解耦**：只要主播处于开播状态，即可在 Web 端实时预览画面；无论录制是否开启，预览列表均保留卡片。
- **预览页控制**：在预览卡片上可以直接启动或停止针对该直播间的录制，停止录制后不影响在线画面的继续播放。
- **按需播放省资源**：从“实时预览”模块切换到其他页面（如仪表盘或配置页）时，播放器会自动暂停并停止 HLS 拉流，避免后台静默占用 CPU/GPU 和带宽。
- **极简播放器界面**：隐藏浏览器原生进度条，鼠标悬浮时展示半透明的静音与全屏控制按钮。
- **画质选择**：支持切换预览目标画质（原画 OD、蓝光 BD、超清 1080P、高清 720P、标清、流畅）。

### 文件管理与 TS 转 MP4
- **切片在线预览**：已录制的 `.ts` 或 `.mp4` 文件可以在网页端直接弹窗播放，无需下载到本地。
- **极速无损转 MP4**：基于 FFmpeg 流复制（`-c copy`）实现秒级封装转换，不重新编码，保持原始音画质，并支持转换后自动清理原 `.ts` 文件。

### 运维与防爆盘保护
- **Cookie 管理**：支持在 Web 端在线新建、修改或删除各平台的 Cookie 文本文件。
- **防爆盘机制**：可设置最小剩余磁盘空间（`min_free_space_gb`），当存储空间不足时自动跳过录制并记录日志。

---

## 架构与解析引擎

- **后端**：Python 3.12 + `aiohttp`（异步 HTTP 框架 & REST API） + `FFmpeg`
- **前端**：HTML5 + Vanilla CSS + JavaScript (ES6+) + HLS.js
- **支持 Provider**：
  - `douyinliverecorder`：抖音、TikTok、快手、虎牙、斗鱼、B站 等
  - `yt-dlp`：YouTube 等海外平台
  - `streamlink`：Twitch 等标准流
  - `direct`：`.m3u8` / `.flv` 直播流直链
  - `auto`：按顺序自动尝试解析

---

## 测试与验证说明

本项目已在以下场景完成实测验证：

- **部署环境**：飞牛 NAS (FNOS) 环境下通过 Docker SSH 远程编译部署运行。
- **路径兼容**：验证了 Linux 绝对路径挂载（如 `/vol3/1000/Docker-App/DouyinLive/Recordings`）。
- **推流录制**：实测抖音、B站及 M3U8 直播流的自动切片落盘。
- **调度控制**：实测中途手动停止/恢复录制、主播下播后自动恢复巡检。
- **格式转换**：实测数十 MB 至数 GB 的 `.ts` 切片文件 1 秒内无损转换 MP4。

---

## 快速部署

### 1. 获取代码
```bash
git clone https://github.com/Candyu5120/nas-live-recorder.git
cd nas-live-recorder
```

### 2. 配置 docker-compose.yml
编写 `docker-compose.yml` 示例：

```yaml
version: '3.8'

services:
  nas-live-recorder:
    build: .
    container_name: nas-live-recorder
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      - WEB_HOST=0.0.0.0
      - WEB_PORT=8080
      # - WEB_USERNAME=admin       # 可选：开启 Web 登录鉴权
      # - WEB_PASSWORD=yourpassword
    volumes:
      - ./config:/config
      - ./recordings:/recordings
      - ./logs:/logs
      - ./state:/state
```

> **注意**：建议将容器内的 `/recordings` 挂载到 NAS 上空间较大的阵列共享目录。

### 3. 启动服务
```bash
docker compose up -d --build
```

启动后在浏览器访问 `http://<NAS_IP>:8080` 即可进入控制台。

---

## 项目目录结构

```text
nas-live-recorder/
├── app/
│   ├── recorder.py          # 后端服务逻辑、REST API 与监控调度
│   ├── healthcheck.py       # Docker 健康检查
│   └── static/              # Web 控制台静态资源
│       ├── index.html       # 控制台 HTML 结构
│       ├── styles.css       # 样式设计
│       └── app.js           # 前端交互与 HLS 播放逻辑
├── config/                  # 配置文件及 Cookie 目录
├── recordings/              # 录制视频切片输出目录
├── logs/                    # 运行日志目录
├── state/                   # 运行状态持久化 (status.json)
├── Dockerfile               # 镜像构建文件
├── docker-compose.yml       # Docker 编排文件
├── requirements.txt         # Python 依赖
├── LICENSE                  # 开源协议文件
└── README.md
```

---

## 开源协议

本项目采用 [MIT License](LICENSE) 开源。

核心解析逻辑借鉴并参考了 [ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder) 的相关实现，感谢原作者及相关开源项目的贡献。
