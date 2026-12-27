"""本地 HTTP 桥接服务（仅监听 127.0.0.1），供 Zotero 7 插件提交和查询翻译任务。"""

from __future__ import annotations

import json
import re
import threading
import uuid
from dataclasses import asdict, dataclass, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable


_LOCAL_HOST = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?", re.I | re.ASCII)
_ACTIVE = {"queued", "running"}
_MAX_HISTORY = 500


@dataclass
class BridgeJob:
    """桥接任务状态记录。"""

    job_id: str
    pdf_path: str
    title: str
    source: str = "zotero"
    status: str = "queued"  # queued | running | done | failed | cancelled
    message: str = "已进入队列"
    dual_pdf: str = ""
    mono_pdf: str = ""
    attach_mono: bool = False
    error: str = ""


class BridgeJobStore:
    """线程安全的任务状态表。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, BridgeJob] = {}

    def create(self, pdf_path: str, title: str, source: str = "zotero") -> BridgeJob:
        with self._lock:
            return self._insert(pdf_path, title, source)

    def create_if_capacity(
        self, pdf_path: str, title: str, source: str = "zotero", max_active: int = 200
    ) -> BridgeJob | None:
        with self._lock:
            if self._active_count() >= max_active:
                return None
            return self._insert(pdf_path, title, source)

    def _insert(self, pdf_path: str, title: str, source: str) -> BridgeJob:
        job = BridgeJob(
            job_id=uuid.uuid4().hex,
            pdf_path=pdf_path,
            title=title or Path(pdf_path).stem,
            source=source,
        )
        self._jobs[job.job_id] = job
        return replace(job)

    def get(self, job_id: str) -> BridgeJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return replace(job) if job else None

    def update(self, job_id: str, **kwargs) -> BridgeJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            for key, value in kwargs.items():
                if hasattr(job, key):
                    setattr(job, key, value)
            if job.status not in _ACTIVE and len(self._jobs) > _MAX_HISTORY:
                finished = [jid for jid, item in self._jobs.items() if item.status not in _ACTIVE]
                for jid in finished[:-_MAX_HISTORY]:
                    del self._jobs[jid]
            return replace(job)

    def list_recent(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return [asdict(job) for job in reversed(list(self._jobs.values())[-limit:])]

    def _active_count(self) -> int:
        return sum(job.status in _ACTIVE for job in self._jobs.values())

    def active_count(self) -> int:
        with self._lock:
            return self._active_count()


class LocalBridgeServer:
    """面向 Zotero 插件的本地 HTTP 服务。"""

    def __init__(
        self,
        port: int,
        store: BridgeJobStore,
        on_new_job: Callable[[BridgeJob], None] | None = None,
    ) -> None:
        self.port = port
        self.store = store
        self.on_new_job = on_new_job
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running:
            return

        store = self.store
        on_new_job = self.on_new_job

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A003
                # 避免刷屏 stderr
                return

            def _send_json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def parse_request(self) -> bool:
                if not super().parse_request():
                    return False
                browser = any(h in self.headers for h in ("Origin", "Sec-Fetch-Site", "Sec-Fetch-Mode"))
                hosts = self.headers.get_all("Host", [])
                match = _LOCAL_HOST.fullmatch(hosts[0].strip()) if hosts else None
                if browser or len(hosts) > 1 or (hosts and (
                    not match or (match[1] and not 1 <= int(match[1]) <= 65535)
                )):
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "拒绝非本地客户端请求"})
                    return False
                return True

            def do_OPTIONS(self) -> None:
                self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
                self.end_headers()

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0].rstrip("/")
                if path == "/api/health":
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "queue_size": store.active_count(),
                        },
                    )
                    return

                if path.startswith("/api/jobs/"):
                    job_id = path[len("/api/jobs/") :]
                    job = store.get(job_id)
                    if not job:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"ok": False, "error": f"未找到任务：{job_id}"},
                        )
                        return
                    self._send_json(HTTPStatus.OK, asdict(job))
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "未知接口"})

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0].rstrip("/")
                if path != "/api/jobs":
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "未知接口"})
                    return

                types = self.headers.get_all("Content-Type", [])
                if len(types) != 1 or types[0].partition(";")[0].strip().lower() != "application/json":
                    self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"ok": False, "error": "仅支持 application/json"})
                    return

                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length < 0 or length > 64 * 1024:
                        self._send_json(
                            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                            {"ok": False, "error": "请求体超过大小限制（64 KB）"},
                        )
                        return
                    body = self.rfile.read(length).decode("utf-8")
                    data = json.loads(body) if body else {}
                    if not isinstance(data, dict):
                        raise ValueError("请求体必须是 JSON 对象")
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": f"请求体 JSON 无效：{exc}"},
                    )
                    return

                pdf_path_str = str(data.get("pdf_path", "")).strip()
                title = str(data.get("title", "")).strip()
                source = str(data.get("source", "zotero")).strip() or "zotero"

                if not pdf_path_str:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "缺少 pdf_path 字段"},
                    )
                    return

                # 拒绝 UNC 远程共享路径（\\server\share），防止 NTLM 凭据泄露或网络阻塞
                if pdf_path_str.startswith(("\\\\", "//")):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "不支持 UNC 网络共享路径，请先将 PDF 保存到本地磁盘"},
                    )
                    return

                pdf_file = Path(pdf_path_str)
                if not pdf_file.is_file() or pdf_file.suffix.lower() != ".pdf":
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": f"PDF 文件不存在或格式无效：{pdf_path_str}"},
                    )
                    return

                job = store.create_if_capacity(
                    pdf_path=str(pdf_file.resolve()),
                    title=title or pdf_file.stem,
                    source=source,
                )
                if job is None:
                    self._send_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {"ok": False, "error": "当前队列任务数已达上限（200），请等待完成后再提交"},
                    )
                    return
                if on_new_job is not None:
                    on_new_job(job)

                self._send_json(
                    HTTPStatus.ACCEPTED,
                    {
                        "ok": True,
                        "job_id": job.job_id,
                        "status": job.status,
                    },
                )

        self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.port = int(self._httpd.server_address[1])
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="LocalBridgeServer",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            finally:
                self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
