import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sys
from importlib import import_module
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from aiohttp import web


APP_NAME = "nas-live-recorder"
DIRECT_SUFFIXES = (".m3u8", ".flv", ".mp4", ".ts")
SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|#&\r\n\t]+')


@dataclass
class StreamConfig:
    name: str
    url: str
    enabled: bool = True
    provider: str = "auto"
    quality: str = "best"
    interval_seconds: int | None = None
    cookies_file: str | None = None
    proxy: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    extra_ffmpeg_args: list[str] = field(default_factory=list)


@dataclass
class AppConfig:
    output_dir: Path
    state_dir: Path
    log_dir: Path
    scan_interval_seconds: int = 300
    retry_after_record_seconds: int = 30
    max_parallel_recordings: int = 3
    min_free_space_gb: float = 2.0
    filename_time_format: str = "%Y%m%d-%H%M%S"
    container_timezone: str = "Asia/Shanghai"
    record_format: str = "ts"
    segment_seconds: int = 1800
    ffmpeg_loglevel: str = "warning"
    auto_convert_mp4: bool = True
    auto_delete_ts_after_convert: bool = False
    streams: list[StreamConfig] = field(default_factory=list)


class RecorderApp:
    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.config = load_config(config_path)
        self.config_mtime = get_mtime(config_path)
        self.stop_event = asyncio.Event()
        self.recording_sem = asyncio.Semaphore(self.config.max_parallel_recordings)
        self.active: dict[str, dict[str, Any]] = {}
        self.active_processes: dict[str, asyncio.subprocess.Process] = {}
        self.last_seen: dict[str, str] = {}
        self.background_tasks: list[asyncio.Task] = []
        self.monitor_tasks: dict[str, asyncio.Task] = {}
        self.status_path = self.config.state_dir / "status.json"
        self.web_runner: web.AppRunner | None = None
        self.start_time = datetime.now(timezone.utc)
        self.live_info: dict[str, dict[str, Any]] = {}
        self.manual_stopped: set[str] = set()

    async def run(self) -> None:
        setup_logging(self.config.log_dir)
        ensure_dirs(self.config)
        logging.info("%s starting with %s stream(s)", APP_NAME, len(self.config.streams))

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except NotImplementedError:
                signal.signal(sig, lambda *_: self.request_stop())

        await self.start_web()
        await self.reconcile_monitors()
        self.background_tasks = [
            asyncio.create_task(self.status_loop(), name="status"),
            asyncio.create_task(self.config_reload_loop(), name="config-reload"),
        ]

        await self.stop_event.wait()
        logging.info("stop requested, waiting for workers")
        for task in [*self.background_tasks, *self.monitor_tasks.values()]:
            task.cancel()
        await asyncio.gather(*self.background_tasks, *self.monitor_tasks.values(), return_exceptions=True)
        for process in self.active_processes.values():
            if process.returncode is None:
                process.terminate()
        if self.web_runner:
            await self.web_runner.cleanup()
        await self.write_status()

    def request_stop(self) -> None:
        self.stop_event.set()

    async def reconcile_monitors(self) -> None:
        enabled = {stream.name: stream for stream in self.config.streams if stream.enabled}
        for name, task in list(self.monitor_tasks.items()):
            if name not in enabled:
                task.cancel()
                self.monitor_tasks.pop(name, None)
                logging.info("monitor disabled for %s", name)
        for name, stream in enabled.items():
            if name not in self.monitor_tasks or self.monitor_tasks[name].done():
                self.monitor_tasks[name] = asyncio.create_task(self.monitor_stream(stream), name=f"monitor:{name}")
                logging.info("monitor enabled for %s", name)
        if not enabled:
            logging.info("no enabled streams configured")

    async def config_reload_loop(self) -> None:
        while not self.stop_event.is_set():
            await wait_or_stop(self.stop_event, 5)
            if self.stop_event.is_set():
                break
            mtime = get_mtime(self.config_path)
            if mtime and mtime != self.config_mtime:
                await self.reload_config()

    async def reload_config(self) -> None:
        try:
            new_config = load_config(self.config_path)
            self.config = new_config
            self.status_path = self.config.state_dir / "status.json"
            self.config_mtime = get_mtime(self.config_path)
            ensure_dirs(self.config)
            await self.reconcile_monitors()
            await self.write_status()
            logging.info("configuration reloaded")
        except Exception:
            logging.exception("configuration reload failed")

    async def monitor_stream(self, stream: StreamConfig) -> None:
        interval = stream.interval_seconds or self.config.scan_interval_seconds
        while not self.stop_event.is_set():
            try:
                if not has_free_space(self.config.output_dir, self.config.min_free_space_gb):
                    logging.error("free space below %.2f GB, skip %s", self.config.min_free_space_gb, stream.name)
                else:
                    resolved = await resolve_stream(stream)
                    if resolved:
                        self.last_seen[stream.name] = "online"
                        self.live_info[stream.name] = resolved
                        if stream.name not in self.active and stream.name not in self.manual_stopped:
                            await self.recording_sem.acquire()
                            asyncio.create_task(self.record_stream(stream, resolved), name=f"record:{stream.name}")
                    else:
                        self.last_seen[stream.name] = "offline"
                        self.live_info.pop(stream.name, None)
                        self.manual_stopped.discard(stream.name)
                await wait_or_stop(self.stop_event, interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("monitor failed for %s", stream.name)
                await wait_or_stop(self.stop_event, min(interval, 60))

    async def record_stream(self, stream: StreamConfig, resolved: dict[str, Any]) -> None:
        started_at = datetime.now().astimezone()
        safe_name = safe_filename(stream.name)
        out_dir = self.config.output_dir / safe_name / started_at.strftime("%Y-%m-%d")
        out_dir.mkdir(parents=True, exist_ok=True)

        pattern = build_output_pattern(self.config, out_dir, safe_name, started_at)
        command = build_ffmpeg_command(self.config, stream, resolved["url"], pattern)
        self.active[stream.name] = {
            "name": stream.name,
            "url": stream.url,
            "record_url": resolved["url"],
            "provider": resolved["provider"],
            "started_at": started_at.isoformat(),
            "output": str(pattern),
        }
        await self.write_status()

        logging.info("recording %s via %s", stream.name, resolved["provider"])
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self.active_processes[stream.name] = process
        self.active[stream.name]["pid"] = process.pid
        await self.write_status()

        try:
            assert process.stdout is not None
            async for raw in process.stdout:
                line = raw.decode(errors="replace").rstrip()
                if line:
                    logging.debug("[%s] %s", stream.name, line)
                if self.stop_event.is_set() and process.returncode is None:
                    process.terminate()
            return_code = await process.wait()
            logging.info("recording ended for %s, ffmpeg exit=%s", stream.name, return_code)
        except asyncio.CancelledError:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=15)
                except asyncio.TimeoutError:
                    process.kill()
            raise
        finally:
            self.active.pop(stream.name, None)
            self.active_processes.pop(stream.name, None)
            self.recording_sem.release()
            await self.write_status()
            if self.config.auto_convert_mp4:
                asyncio.create_task(self.auto_convert_stream_ts(out_dir))
            await wait_or_stop(self.stop_event, self.config.retry_after_record_seconds)

    async def auto_convert_stream_ts(self, out_dir: Path) -> None:
        try:
            if not out_dir.exists():
                return
            ts_files = [p for p in out_dir.glob("*.ts") if p.is_file()]
            if not ts_files:
                return
            logging.info("auto converting %d .ts file(s) in %s to mp4", len(ts_files), out_dir)
            for ts_file in ts_files:
                output_file = ts_file.with_suffix(".mp4")
                command = [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "warning",
                    "-y",
                    "-i",
                    str(ts_file),
                    "-c",
                    "copy",
                    str(output_file),
                ]
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await process.communicate()
                if process.returncode == 0:
                    logging.info("auto converted: %s -> %s", ts_file.name, output_file.name)
                    if self.config.auto_delete_ts_after_convert and ts_file.exists():
                        ts_file.unlink()
                else:
                    logging.warning("failed to auto convert %s", ts_file.name)
        except Exception:
            logging.exception("error during auto_convert_stream_ts in %s", out_dir)

    async def status_loop(self) -> None:
        while not self.stop_event.is_set():
            await self.write_status()
            await wait_or_stop(self.stop_event, 30)

    async def write_status(self) -> None:
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "app": APP_NAME,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "active_count": len(self.active),
            "active": list(self.active.values()),
            "last_seen": self.last_seen,
            "configured": [
                {
                    "name": stream.name,
                    "url": stream.url,
                    "enabled": stream.enabled,
                    "provider": stream.provider,
                    "quality": stream.quality,
                    "last_seen": self.last_seen.get(stream.name, "unknown"),
                    "is_live": self.last_seen.get(stream.name) == "online",
                    "is_recording": stream.name in self.active,
                    "record_url": self.live_info.get(stream.name, {}).get("url", ""),
                    "monitoring": stream.name in self.monitor_tasks and not self.monitor_tasks[stream.name].done(),
                }
                for stream in self.config.streams
            ],
        }
        tmp = self.status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.status_path)

    async def start_web(self) -> None:
        web_app = web.Application(middlewares=[self.auth_middleware])
        web_app.add_routes([
            web.get("/api/status", self.handle_status),
            web.get("/api/config", self.handle_get_config),
            web.put("/api/config", self.handle_put_config),
            web.post("/api/recordings/{name}/start", self.handle_start_recording),
            web.post("/api/recordings/{name}/stop", self.handle_stop_recording),
            web.get("/api/logs", self.handle_get_logs),
            web.get("/api/cookies", self.handle_get_cookies),
            web.post("/api/cookies", self.handle_post_cookies),
            web.delete("/api/cookies/{filename}", self.handle_delete_cookie),
            web.get("/api/files", self.handle_get_files),
            web.delete("/api/files", self.handle_delete_file),
            web.post("/api/convert_ts", self.handle_convert_ts),
            web.post("/api/convert_all_ts", self.handle_convert_all_ts),
            web.post("/api/upload_convert_ts", self.handle_upload_convert_ts),
            web.static("/stream_files", self.config.output_dir),
            web.get("/", self.handle_index),
            web.static("/", Path(__file__).parent / "static"),
        ])
        self.web_runner = web.AppRunner(web_app)
        await self.web_runner.setup()
        host = os.getenv("WEB_HOST", "0.0.0.0")
        port = int(os.getenv("WEB_PORT", "8080"))
        site = web.TCPSite(self.web_runner, host, port)
        await site.start()
        logging.info("web console listening on %s:%s", host, port)

    @web.middleware
    async def auth_middleware(self, request: web.Request, handler):
        user = os.getenv("WEB_USERNAME")
        password = os.getenv("WEB_PASSWORD")
        if not user and not password:
            return await handler(request)
        import base64

        header = request.headers.get("Authorization", "")
        expected = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        if header != expected:
            return web.Response(
                status=401,
                headers={"WWW-Authenticate": 'Basic realm="NAS Live Recorder"'},
                text="authentication required",
            )
        return await handler(request)

    async def handle_index(self, _request: web.Request) -> web.FileResponse:
        return web.FileResponse(Path(__file__).parent / "static" / "index.html")

    async def handle_status(self, _request: web.Request) -> web.Response:
        await self.write_status()
        usage = shutil.disk_usage(self.config.output_dir)
        payload = json.loads(self.status_path.read_text(encoding="utf-8"))
        
        # Calculate recordings statistics
        total_files = 0
        total_bytes = 0
        if self.config.output_dir.exists():
            for p in self.config.output_dir.glob("**/*"):
                if p.is_file():
                    total_files += 1
                    try:
                        total_bytes += p.stat().st_size
                    except OSError:
                        pass

        uptime_seconds = int((datetime.now(timezone.utc) - self.start_time).total_seconds()) if hasattr(self, "start_time") else 0

        payload["disk"] = {
            "total_gb": round(usage.total / (1024 ** 3), 2),
            "free_gb": round(usage.free / (1024 ** 3), 2),
            "used_gb": round(usage.used / (1024 ** 3), 2),
            "used_percent": round((usage.used / usage.total) * 100, 1) if usage.total > 0 else 0,
        }
        payload["stats"] = {
            "total_files": total_files,
            "total_size_gb": round(total_bytes / (1024 ** 3), 2),
            "total_size_mb": round(total_bytes / (1024 ** 2), 1),
            "uptime_seconds": uptime_seconds,
            "server_time": datetime.now().astimezone().isoformat(),
        }
        return web.json_response(payload)

    async def handle_get_config(self, _request: web.Request) -> web.Response:
        raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        return web.json_response(raw)

    async def handle_put_config(self, request: web.Request) -> web.Response:
        payload = await request.json()
        validate_config_payload(payload)
        backup_path = self.config_path.with_suffix(f".{datetime.now().strftime('%Y%m%d%H%M%S')}.bak")
        if self.config_path.exists():
            backup_path.write_text(self.config_path.read_text(encoding="utf-8"), encoding="utf-8")
        self.config_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
        await self.reload_config()
        return web.json_response({"ok": True})

    async def handle_start_recording(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        self.manual_stopped.discard(name)
        stream = next((s for s in self.config.streams if s.name == name), None)
        if not stream:
            return web.json_response({"ok": False, "message": "stream not found"}, status=404)
        if name in self.active:
            return web.json_response({"ok": True, "message": "already recording"})

        resolved = await resolve_stream(stream)
        if not resolved:
            return web.json_response({"ok": False, "message": "主播未开播或无法解析直播流"}, status=400)

        self.last_seen[stream.name] = "online"
        self.live_info[stream.name] = resolved
        await self.recording_sem.acquire()
        asyncio.create_task(self.record_stream(stream, resolved), name=f"record:{stream.name}")
        await self.write_status()
        return web.json_response({"ok": True, "message": "recording started"})

    async def handle_stop_recording(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        self.manual_stopped.add(name)
        process = self.active_processes.get(name)
        if process and process.returncode is None:
            process.terminate()
        await self.write_status()
        return web.json_response({"ok": True})

    async def handle_get_logs(self, _request: web.Request) -> web.Response:
        log_file = self.config.log_dir / "recorder.log"
        if not log_file.exists():
            return web.json_response({"logs": "暂无日志"})
        try:
            lines = log_file.read_text(encoding="utf-8", errors="ignore").splitlines()
            return web.json_response({"logs": "\n".join(lines[-250:])})
        except Exception as exc:
            return web.json_response({"logs": f"无法读取日志: {exc}"})

    async def handle_get_cookies(self, _request: web.Request) -> web.Response:
        cookies_dir = self.config_path.parent / "cookies"
        cookies_dir.mkdir(parents=True, exist_ok=True)
        items = []
        for file in cookies_dir.glob("*.txt"):
            items.append({
                "filename": file.name,
                "path": f"/config/cookies/{file.name}",
                "content": file.read_text(encoding="utf-8", errors="ignore"),
                "size": file.stat().st_size,
            })
        return web.json_response({"cookies": items})

    async def handle_post_cookies(self, request: web.Request) -> web.Response:
        payload = await request.json()
        filename = safe_filename(payload.get("filename", "cookie.txt"))
        if not filename.endswith(".txt"):
            filename += ".txt"
        cookies_dir = self.config_path.parent / "cookies"
        cookies_dir.mkdir(parents=True, exist_ok=True)
        target = cookies_dir / filename
        target.write_text(payload.get("content", ""), encoding="utf-8")
        return web.json_response({"ok": True, "path": f"/config/cookies/{filename}"})

    async def handle_delete_cookie(self, request: web.Request) -> web.Response:
        filename = safe_filename(request.match_info["filename"])
        if not filename.endswith(".txt"):
            filename += ".txt"
        target = self.config_path.parent / "cookies" / filename
        if target.exists():
            target.unlink()
        return web.json_response({"ok": True})

    async def handle_get_files(self, _request: web.Request) -> web.Response:
        out_dir = self.config.output_dir
        if not out_dir.exists():
            return web.json_response({"files": []})
        files = []
        for path in sorted(out_dir.glob("**/*"), key=lambda p: p.stat().st_mtime if p.is_file() else 0, reverse=True):
            if path.is_file():
                stat = path.stat()
                rel = path.relative_to(out_dir)
                files.append({
                    "name": path.name,
                    "rel_path": str(rel).replace("\\", "/"),
                    "size_mb": round(stat.st_size / (1024 * 1024), 2),
                    "mtime": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                })
            if len(files) >= 100:
                break
        return web.json_response({"files": files})

    async def handle_delete_file(self, request: web.Request) -> web.Response:
        rel_path = request.query.get("path", "")
        if not rel_path:
            return web.json_response({"ok": False, "message": "missing path"}, status=400)
        target = (self.config.output_dir / rel_path).resolve()
        if not str(target).startswith(str(self.config.output_dir.resolve())):
            return web.json_response({"ok": False, "message": "invalid path"}, status=403)
        if target.exists() and target.is_file():
            target.unlink()
            return web.json_response({"ok": True})
        return web.json_response({"ok": False, "message": "file not found"}, status=404)

    async def handle_convert_ts(self, request: web.Request) -> web.Response:
        payload = await request.json()
        rel_path = payload.get("path", "")
        delete_original = payload.get("delete_original", False)

        if not rel_path or not rel_path.lower().endswith(".ts"):
            return web.json_response({"ok": False, "message": "只能转换 .ts 格式切片文件"}, status=400)

        input_file = (self.config.output_dir / rel_path).resolve()
        if not str(input_file).startswith(str(self.config.output_dir.resolve())):
            return web.json_response({"ok": False, "message": "非法路径"}, status=403)

        if not input_file.exists() or not input_file.is_file():
            return web.json_response({"ok": False, "message": "源文件不存在"}, status=404)

        output_file = input_file.with_suffix(".mp4")
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y",
            "-i",
            str(input_file),
            "-c",
            "copy",
            str(output_file),
        ]

        try:
            logging.info("converting %s -> %s", input_file.name, output_file.name)
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate()
            if process.returncode == 0:
                if delete_original and input_file.exists():
                    input_file.unlink()
                rel_output = str(output_file.relative_to(self.config.output_dir)).replace("\\", "/")
                return web.json_response({"ok": True, "message": "已成功无损转换成 MP4", "output_path": rel_output})
            else:
                err_text = stderr.decode(errors="ignore")
                return web.json_response({"ok": False, "message": f"转换失败: {err_text[-200:]}"}, status=500)
        except Exception as exc:
            return web.json_response({"ok": False, "message": f"转换异常: {exc}"}, status=500)

    async def handle_convert_all_ts(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        delete_original = payload.get("delete_original", False)

        out_dir = self.config.output_dir
        if not out_dir.exists():
            return web.json_response({"ok": True, "message": "录制目录为空", "total": 0, "converted": 0})

        ts_files = [p for p in out_dir.glob("**/*.ts") if p.is_file()]
        total = len(ts_files)
        if total == 0:
            return web.json_response({"ok": True, "message": "未找到任何 .ts 切片文件", "total": 0, "converted": 0})

        converted = 0
        failed = 0
        for ts_file in ts_files:
            output_file = ts_file.with_suffix(".mp4")
            command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "warning",
                "-y",
                "-i",
                str(ts_file),
                "-c",
                "copy",
                str(output_file),
            ]
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await process.communicate()
                if process.returncode == 0:
                    converted += 1
                    if delete_original and ts_file.exists():
                        ts_file.unlink()
                else:
                    failed += 1
            except Exception:
                failed += 1

        msg = f"全量转换完成！共找到 {total} 个文件，成功转换 {converted} 个"
        if failed > 0:
            msg += f"，失败 {failed} 个"
        return web.json_response({
            "ok": True,
            "message": msg,
            "total": total,
            "converted": converted,
            "failed": failed,
        })

    async def handle_upload_convert_ts(self, request: web.Request) -> web.Response:
        if not request.content_type.startswith("multipart/"):
            return web.json_response({"ok": False, "message": "请求格式必须为 multipart/form-data"}, status=400)

        reader = await request.multipart()
        field = await reader.next()
        if not field or field.name != "file":
            return web.json_response({"ok": False, "message": "未找到上传的文件"}, status=400)

        filename = safe_filename(field.filename or "upload.ts")
        if not filename.lower().endswith(".ts"):
            filename += ".ts"

        upload_dir = self.config.output_dir / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        ts_path = upload_dir / filename

        with open(ts_path, "wb") as f:
            while True:
                chunk = await field.read_chunk()
                if not chunk:
                    break
                f.write(chunk)

        output_file = ts_path.with_suffix(".mp4")
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y",
            "-i",
            str(ts_path),
            "-c",
            "copy",
            str(output_file),
        ]
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate()
            if process.returncode == 0:
                if ts_path.exists():
                    ts_path.unlink()
                rel_output = str(output_file.relative_to(self.config.output_dir)).replace("\\", "/")
                return web.json_response({
                    "ok": True,
                    "message": "文件上传并无损转换完成",
                    "output_path": rel_output,
                    "filename": output_file.name,
                })
            else:
                err_text = stderr.decode(errors="ignore")
                return web.json_response({"ok": False, "message": f"转码失败: {err_text[-200:]}"}, status=500)
        except Exception as exc:
            return web.json_response({"ok": False, "message": f"转码异常: {exc}"}, status=500)


async def resolve_stream(stream: StreamConfig) -> dict[str, str] | None:
    providers = [stream.provider] if stream.provider != "auto" else [
        "direct",
        "douyinliverecorder",
        "yt-dlp",
        "streamlink",
    ]
    for provider in providers:
        try:
            if provider == "direct":
                url = await resolve_direct(stream.url)
            elif provider == "douyinliverecorder":
                url = await resolve_with_douyin_live_recorder(stream)
            elif provider == "yt-dlp":
                url = await resolve_with_command(build_ytdlp_command(stream))
            elif provider == "streamlink":
                url = await resolve_with_command(build_streamlink_command(stream))
            else:
                logging.error("unknown provider %s for %s", provider, stream.name)
                continue
            if url:
                return {"provider": provider, "url": url}
        except Exception as exc:
            logging.info("%s resolver did not find live stream for %s: %s", provider, stream.name, exc)
    return None


async def resolve_with_douyin_live_recorder(stream: StreamConfig) -> str | None:
    spider = import_module("src.spider")
    stream_mod = import_module("src.stream")
    url = stream.url.lower()
    cookie = read_cookie_text(stream.cookies_file)
    quality = normalize_dlr_quality(stream.quality)

    if "douyin.com" in url:
        data = await spider.get_douyin_stream_data(stream.url, proxy_addr=stream.proxy, cookies=cookie)
        info = await stream_mod.get_douyin_stream_url(data, quality, stream.proxy)
    elif "tiktok.com" in url:
        data = await spider.get_tiktok_stream_data(stream.url, proxy_addr=stream.proxy, cookies=cookie)
        info = await stream_mod.get_tiktok_stream_url(data, quality, stream.proxy)
    elif "kuaishou.com" in url:
        data = await spider.get_kuaishou_stream_data(stream.url, proxy_addr=stream.proxy, cookies=cookie)
        info = await stream_mod.get_kuaishou_stream_url(data, quality)
    elif "huya.com" in url:
        data = await spider.get_huya_stream_data(stream.url, proxy_addr=stream.proxy, cookies=cookie)
        info = await stream_mod.get_huya_stream_url(data, quality)
    elif "douyu.com" in url:
        data = await spider.get_douyu_info_data(stream.url, proxy_addr=stream.proxy, cookies=cookie)
        info = await stream_mod.get_douyu_stream_url(data, quality, cookie, stream.proxy)
    elif "bilibili.com" in url or "live.bilibili.com" in url:
        data = await spider.get_bilibili_room_info(stream.url, proxy_addr=stream.proxy, cookies=cookie)
        info = await stream_mod.get_bilibili_stream_url(data, quality, stream.proxy, cookie)
    else:
        return None

    if info and info.get("is_live"):
        return info.get("record_url") or info.get("m3u8_url") or info.get("flv_url")
    return None


async def resolve_direct(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.scheme in {"http", "https"} and parsed.path.lower().endswith(DIRECT_SUFFIXES):
        return url
    return None


async def resolve_with_command(command: list[str]) -> str | None:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=90)
    text = stdout.decode(errors="replace").strip()
    err = stderr.decode(errors="replace").strip()
    if process.returncode != 0:
        raise RuntimeError(err[-300:] or f"exit {process.returncode}")
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(("http://", "https://")):
            return line
    return None


def build_ytdlp_command(stream: StreamConfig) -> list[str]:
    command = ["yt-dlp", "-g", "--no-playlist", "-f", stream.quality or "best", stream.url]
    if stream.cookies_file:
        command[1:1] = ["--cookies", stream.cookies_file]
    if stream.proxy:
        command[1:1] = ["--proxy", stream.proxy]
    for key, value in stream.headers.items():
        command[1:1] = ["--add-header", f"{key}: {value}"]
    return command


def build_streamlink_command(stream: StreamConfig) -> list[str]:
    command = ["streamlink", "--stream-url", stream.url, stream.quality or "best"]
    if stream.proxy:
        command[1:1] = ["--http-proxy", stream.proxy, "--https-proxy", stream.proxy]
    for key, value in stream.headers.items():
        command[1:1] = ["--http-header", f"{key}={value}"]
    return command


def build_ffmpeg_command(config: AppConfig, stream: StreamConfig, input_url: str, output: Path) -> list[str]:
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        config.ffmpeg_loglevel,
        "-y",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "30",
    ]
    if stream.proxy:
        command.extend(["-http_proxy", stream.proxy])
    if stream.headers:
        headers = "".join(f"{key}: {value}\r\n" for key, value in stream.headers.items())
        command.extend(["-headers", headers])
    command.extend(["-i", input_url, "-c", "copy", "-map", "0"])
    command.extend(stream.extra_ffmpeg_args)
    if config.segment_seconds > 0:
        command.extend([
            "-f",
            "segment",
            "-segment_time",
            str(config.segment_seconds),
            "-reset_timestamps",
            "1",
            str(output),
        ])
    else:
        command.append(str(output))
    return command


def build_output_pattern(config: AppConfig, out_dir: Path, safe_name: str, started_at: datetime) -> Path:
    ext = config.record_format.lstrip(".")
    if config.segment_seconds > 0:
        return out_dir / f"{safe_name}-{started_at.strftime(config.filename_time_format)}-%03d.{ext}"
    return out_dir / f"{safe_name}-{started_at.strftime(config.filename_time_format)}.{ext}"


def load_config(path: Path) -> AppConfig:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        example_path = path.parent / "config.example.yaml"
        if example_path.exists():
            path.write_text(example_path.read_text(encoding="utf-8"), encoding="utf-8")
            logging.info("config file not found, auto-initialized from %s", example_path)
        else:
            default_content = (
                "global:\n"
                "  scan_interval_seconds: 300\n"
                "  max_parallel_recordings: 3\n"
                "  min_free_space_gb: 2\n"
                "  record_format: ts\n"
                "  segment_seconds: 1800\n"
                "  auto_convert_mp4: true\n"
                "  auto_delete_ts_after_convert: false\n"
                "streams: []\n"
            )
            path.write_text(default_content, encoding="utf-8")
            logging.info("config file not found, created default %s", path)

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    global_cfg = raw.get("global", {})
    streams = [StreamConfig(**item) for item in raw.get("streams", [])]
    return AppConfig(
        output_dir=Path(global_cfg.get("output_dir", "/recordings")),
        state_dir=Path(global_cfg.get("state_dir", "/state")),
        log_dir=Path(global_cfg.get("log_dir", "/logs")),
        scan_interval_seconds=int(global_cfg.get("scan_interval_seconds", 300)),
        retry_after_record_seconds=int(global_cfg.get("retry_after_record_seconds", 30)),
        max_parallel_recordings=int(global_cfg.get("max_parallel_recordings", 3)),
        min_free_space_gb=float(global_cfg.get("min_free_space_gb", 2.0)),
        filename_time_format=str(global_cfg.get("filename_time_format", "%Y%m%d-%H%M%S")),
        container_timezone=str(global_cfg.get("container_timezone", "Asia/Shanghai")),
        record_format=str(global_cfg.get("record_format", "ts")),
        segment_seconds=int(global_cfg.get("segment_seconds", 1800)),
        ffmpeg_loglevel=str(global_cfg.get("ffmpeg_loglevel", "warning")),
        auto_convert_mp4=bool(global_cfg.get("auto_convert_mp4", True)),
        auto_delete_ts_after_convert=bool(global_cfg.get("auto_delete_ts_after_convert", False)),
        streams=streams,
    )


def validate_config_payload(payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="config must be an object")
    streams = payload.get("streams", [])
    if not isinstance(streams, list):
        raise web.HTTPBadRequest(text="streams must be a list")
    names: set[str] = set()
    for index, stream in enumerate(streams):
        if not isinstance(stream, dict):
            raise web.HTTPBadRequest(text=f"stream {index + 1} must be an object")
        name = str(stream.get("name", "")).strip()
        url = str(stream.get("url", "")).strip()
        if not name:
            raise web.HTTPBadRequest(text=f"stream {index + 1} is missing name")
        if name in names:
            raise web.HTTPBadRequest(text=f"duplicated stream name: {name}")
        if not url:
            raise web.HTTPBadRequest(text=f"{name} is missing url")
        names.add(name)


def get_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return 0.0


def setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    file_handler = logging.FileHandler(log_dir / "recorder.log", encoding="utf-8")
    file_handler.setFormatter(formatter)
    root.handlers = [console, file_handler]


def ensure_dirs(config: AppConfig) -> None:
    for path in (config.output_dir, config.state_dir, config.log_dir):
        path.mkdir(parents=True, exist_ok=True)


def has_free_space(path: Path, min_gb: float) -> bool:
    path.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(path)
    return usage.free / (1024 ** 3) >= min_gb


def safe_filename(name: str) -> str:
    cleaned = SAFE_NAME_RE.sub("_", name).strip(" ._")
    return cleaned or "live"


def read_cookie_text(path: str | None) -> str:
    if not path:
        return ""
    cookie_path = Path(path)
    if not cookie_path.exists():
        logging.warning("cookie file not found: %s", path)
        return ""
    return cookie_path.read_text(encoding="utf-8", errors="ignore").strip()


def normalize_dlr_quality(quality: str) -> str:
    mapping = {
        "best": "OD",
        "origin": "OD",
        "original": "OD",
        "od": "OD",
        "bd": "BD",
        "uhd": "UHD",
        "hd": "HD",
        "sd": "SD",
        "ld": "LD",
    }
    return mapping.get(str(quality).lower(), str(quality).upper())


async def wait_or_stop(stop_event: asyncio.Event, seconds: int) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return


async def main() -> None:
    config_path = Path(os.getenv("CONFIG_FILE", "/config/config.yaml"))
    app = RecorderApp(config_path)
    await app.run()


if __name__ == "__main__":
    asyncio.run(main())
