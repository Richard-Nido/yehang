"""只向手机开放最小 Puls 接口；本机管理 API 仍在 loopback。"""
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
from threading import Lock, Thread
from uuid import UUID

from beta.sync_progress import SyncProgress
from beta.lan import addresses

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn

from adapters.puls_protocol import parse_batch, gunzip, BadRequest, UnsupportedVersion, TooLarge, MAX_DECODED
from storage import health_sync, workspace as ws

DEFAULT_USER = '5ea4d000-0000-4000-8000-000000000001'
MAX_BODY = 32 << 20


def create_receiver(token, progress=None):
    progress = progress or SyncProgress()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def authorize(request, call_next):
        if request.url.path == '/healthz' and request.method == 'GET':
            return JSONResponse({'ok': True})
        if not hmac.compare_digest(request.headers.get('authorization', ''), 'Bearer ' + token):
            return JSONResponse({'error': 'unauthorized'}, status_code=401)
        version = request.headers.get('x-puls-protocol', '1')
        if version != '1':
            return JSONResponse({'error': 'unsupported protocol version', 'supportedVersions': [1]}, status_code=400)
        return await call_next(request)

    @app.get('/v1/capabilities')
    def capabilities():
        return {'protocolVersions': [1], 'features': ['batches'], 'server': 'yehang', 'version': 'puls-preview-1'}

    @app.post('/v1/batches')
    async def ingest(request: Request):
        length = request.headers.get("content-length","")
        ticket = progress.start(int(length) if length.isdigit() else None)
        result = None
        try:
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_BODY:
                    raise TooLarge("body too large")
                raw.extend(chunk)
                progress.update(ticket, "receiving", len(raw), int(length) if length.isdigit() else None)
            encoding = request.headers.get("content-encoding", "identity").lower()
            user = str(UUID(request.headers.get("x-user-id") or DEFAULT_USER))
            from starlette.concurrency import run_in_threadpool

            def save():
                progress.update(ticket, "decoding")
                if encoding == "gzip":
                    body = gunzip(bytes(raw))
                elif encoding in ("identity", ""):
                    body = raw
                else:
                    raise BadRequest("unsupported content encoding")
                if len(body) > MAX_DECODED:
                    raise TooLarge("body too large")
                batch = parse_batch(body.decode("utf-8"))
                def report(stage, done, total):
                    progress.update(ticket, stage, done, total)
                with ws.open_workspace() as db:
                    return health_sync.apply_batch(db, batch, user, progress=report)
            result = await run_in_threadpool(save)
            return result
        except UnsupportedVersion:
            return JSONResponse({'error': 'unsupported protocol version', 'supportedVersions': [1]}, status_code=400)
        except TooLarge:
            return JSONResponse({'error': 'body too large'}, status_code=413)
        except PermissionError as e:
            return JSONResponse({'error': str(e)}, status_code=403)
        except (BadRequest, ValueError, TypeError, KeyError, OverflowError, OSError):
            return JSONResponse({'error': '批次字段、时间、单位或记录身份无效，整批未导入'}, status_code=400)
        except Exception:
            return JSONResponse({'error': '暂时无法保存，请稍后重试'}, status_code=503)
        finally:
            progress.finish(ticket, result)
    return app


class Controller:
    def __init__(self):
        self.server = None
        self.worker = None
        self.sock = None
        self.lock = Lock()
        self.token = None
        self.port = None
        self.progress = SyncProgress()

    def credential(self):
        path = Path(os.environ['YEHANG_DB_PATH']).parent / 'health-sync-token.json'
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('x', encoding='utf8') as f:
                json.dump({'token': secrets.token_urlsafe(32)}, f)
            if os.name != 'nt':
                path.chmod(0o600)
        try:
            data = json.loads(path.read_text(encoding='utf8'))
            token = data['token']
        except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError):
            raise ValueError('本地健康同步凭据文件已损坏，请删除或重置后重试。') from None
        if not isinstance(token, str) or not token:
            raise ValueError('本地健康同步凭据文件格式无效，请删除或重置后重试。')
        return token

    def start(self, port=8520):
        with self.lock:
            if self.worker and self.worker.is_alive():
                return self.info()
            token = self.credential()
            sock = socket.socket()
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(('0.0.0.0', int(port)))
                sock.listen()
            except OSError:
                sock.close()
                raise ValueError('同步端口被占用，请换一个端口') from None
            self.token, self.port = token, sock.getsockname()[1]
            self.sock = sock
            self.progress = SyncProgress()
            self.server = uvicorn.Server(uvicorn.Config(create_receiver(self.token, self.progress), access_log=False,
                log_config=None, ws='none', loop='asyncio', http='h11'))
            self.worker = Thread(target=self.server.run, kwargs={'sockets': [sock]}, daemon=True)
            self.worker.start()
            return self.info()

    def stop(self):
        with self.lock:
            if self.server:
                self.server.should_exit = True
            if self.worker:
                self.worker.join(timeout=10)
            if self.sock:
                self.sock.close()
            return self.info()

    def info(self):
        return {'running': bool(self.worker and self.worker.is_alive()), 'port': self.port,
                'addresses': addresses() if self.worker and self.worker.is_alive() else [],
                'token': self.token if self.worker and self.worker.is_alive() else None}


controller = Controller()
