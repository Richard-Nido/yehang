"""Custom provider configuration. Credentials remain in the OS credential store."""

import base64
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import threading
from urllib.parse import quote, urlsplit

import httpx
import keyring
from keyring.errors import KeyringError
from PIL import Image, ImageOps
import pypdfium2 as pdfium

PROTOCOLS = {"chat", "responses", "anthropic", "gemini"}
pdf_lock = threading.Lock()  # PDFium is not thread-safe even for separate documents.


def config_path(scope="text"):
    if scope not in {"text", "vision"}:
        raise ValueError("未知模型用途。")
    return Path(os.environ["YEHANG_DB_PATH"]).parent / (
        "vision-provider.json" if scope == "vision" else "provider.json"
    )


def clean(raw):
    url = str(raw.get("base", "")).strip().rstrip("/")
    p = urlsplit(url)
    if (
        not p.hostname
        or p.query
        or p.fragment
        or p.username
        or p.password
        or not (
            p.scheme == "https"
            or p.scheme == "http"
            and p.hostname in {"localhost", "127.0.0.1", "::1"}
        )
    ):
        raise ValueError("请输入 HTTPS Base URL。本机服务也支持 HTTP。")
    protocol = raw.get("protocol")
    if protocol not in PROTOCOLS:
        raise ValueError("请选择接口协议。")
    return dict(base=url, protocol=protocol, model=str(raw.get("model", "")).strip())


def saved(scope="text"):
    path = config_path(scope)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ValueError("本地模型配置文件已损坏，请重新保存模型设置。") from None
        if not isinstance(data, dict):
            raise ValueError("本地模型配置文件格式无效，请重新保存模型设置。")
        return data
    if scope == "vision":
        return saved("text")
    return dict(
        base=os.getenv("YEHANG_API_BASE_URL", ""),
        model=os.getenv("YEHANG_API_MODEL", ""),
        protocol=os.getenv("YEHANG_API_PROTOCOL", "chat"),
    )


def identity(cfg):
    return sha256((cfg["protocol"] + "|" + cfg["base"]).encode()).hexdigest()


def secret(cfg, scope="text"):
    # The vision service inherits the text credential only while it inherits that service.
    if scope == "vision" and not config_path("vision").exists():
        scope = "text"
    try:
        key = keyring.get_password("yehang-beta", scope + "-" + identity(cfg))
    except KeyringError:
        key = None
    if key:
        return key
    if cfg["base"] == os.getenv("YEHANG_API_BASE_URL", "").rstrip("/") and cfg[
        "protocol"
    ] == os.getenv("YEHANG_API_PROTOCOL", "chat"):
        return os.getenv("YEHANG_API_KEY")
    return None


def save(raw):
    cfg = clean(raw)
    scope = raw.get("scope", "text")
    path = config_path(scope)
    if not cfg["model"]:
        raise ValueError("请填写或选择模型名称。")
    key = str(raw.get("key", "")).strip() or secret(cfg, scope)
    if not key:
        raise ValueError("请填写该供应商的 API Key。")
    try:
        keyring.set_password("yehang-beta", scope + "-" + identity(cfg), key)
    except KeyringError:
        raise ValueError("无法访问系统凭据库，请检查本机密钥环状态或使用环境变量配置 API Key。") from None
    path.parent.mkdir(parents=True, exist_ok=True)
    from tempfile import NamedTemporaryFile

    with NamedTemporaryFile(
        mode="w", encoding="utf8", dir=path.parent, delete=False
    ) as f:
        json.dump(cfg, f)
    Path(f.name).replace(path)
    return cfg


def request(cfg, key, path, payload=None):
    if not key:
        raise ValueError("请先在模型设置中保存 API Key。")
    proto = cfg["protocol"]
    headers = (
        {"x-api-key": key, "anthropic-version": "2023-06-01"}
        if proto == "anthropic"
        else {"x-goog-api-key": key}
        if proto == "gemini"
        else {"Authorization": "Bearer " + key}
    )
    base = cfg["base"]
    if not urlsplit(base).path.strip("/"):
        base += "/v1beta" if proto == "gemini" else "/v1"
    host = (urlsplit(base).hostname or "").lower()
    trust_env = host not in {"localhost", "127.0.0.1", "::1"}
    try:
        with httpx.Client(
            timeout=httpx.Timeout(90, connect=12),
            follow_redirects=False,
            trust_env=trust_env,
        ) as client:
            r = client.request(
                "POST" if payload is not None else "GET",
                base + path,
                headers=headers,
                json=payload,
            )
            if not r.is_success:
                raise ValueError(
                    f"供应商返回 HTTP {r.status_code}，请检查协议、密钥、模型和文件支持。"
                )
            try:
                return r.json()
            except ValueError:
                raise ValueError("供应商返回了非 JSON 响应，请检查接口地址和协议。") from None
    except httpx.HTTPError:
        raise ValueError("无法连接模型服务，请检查地址和网络。") from None


def models(raw):
    cfg = clean(raw)
    data = request(
        cfg, raw.get("key") or secret(cfg, raw.get("scope", "text")), "/models"
    )
    if not isinstance(data, dict):
        raise ValueError("供应商返回的模型列表格式无效，请检查接口地址和协议。")
    items = data.get("data") if "data" in data else data.get("models", [])
    if not isinstance(items, list):
        raise ValueError("供应商返回的模型列表格式无效，请检查接口地址和协议。")
    out = []
    for m in items:
        if not isinstance(m, dict):
            raise ValueError("供应商返回的模型列表格式无效，请检查接口地址和协议。")
        name = m.get("id") or str(m.get("name") or "").removeprefix("models/")
        if name:
            out.append(name)
    return out


def complete(prompt, images=()):
    scope = "vision" if images else "text"
    raw = saved(scope)
    if not str(raw.get("base", "")).strip():
        raise ValueError(
            "请先在模型设置中配置模型接口地址与模型名称。"
            if scope == "text"
            else "请先在模型设置中配置或继承多模态模型（接口地址与模型名称）。"
        )
    if not str(raw.get("model", "")).strip():
        raise ValueError("请在模型设置中选择模型。")
    cfg = clean(raw)
    key, model, proto = secret(cfg, scope), cfg["model"], cfg["protocol"]
    if proto == "gemini":
        parts = [{"text": prompt}] + [
            {"inlineData": {"mimeType": "image/jpeg", "data": i}} for i in images
        ]
        result = request(
            cfg,
            key,
            "/models/"
            + quote(model.removeprefix("models/"), safe="")
            + ":generateContent",
            {"contents": [{"role": "user", "parts": parts}]},
        )
    elif proto == "anthropic":
        parts = [{"type": "text", "text": prompt}] + [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/jpeg", "data": i},
            }
            for i in images
        ]
        result = request(
            cfg,
            key,
            "/messages",
            {
                "model": model,
                "max_tokens": 4096,
                "messages": [{"role": "user", "content": parts}],
            },
        )
    elif proto == "responses":
        parts = [{"type": "input_text", "text": prompt}] + [
            {"type": "input_image", "image_url": "data:image/jpeg;base64," + i}
            for i in images
        ]
        result = request(
            cfg,
            key,
            "/responses",
            {"model": model, "input": [{"role": "user", "content": parts}]},
        )
    else:
        parts = [{"type": "text", "text": prompt}] + [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + i}}
            for i in images
        ]
        result = request(
            cfg,
            key,
            "/chat/completions",
            {
                "model": model,
                "messages": [{"role": "user", "content": parts if images else prompt}],
            },
        )
    try:
        if not isinstance(result, dict):
            raise TypeError("expected dict")
        if proto == "gemini":
            parts = result["candidates"][0]["content"]["parts"]
            texts = [
                p["text"]
                for p in parts
                if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
            ]
        elif proto == "anthropic":
            texts = [
                p["text"]
                for p in result["content"]
                if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
            ]
        elif proto == "responses":
            texts = [
                p["text"]
                for item in result["output"]
                if isinstance(item, dict)
                for p in (item.get("content") or [])
                if isinstance(p, dict) and p.get("type") == "output_text" and isinstance(p.get("text"), str)
            ]
        else:
            content = result["choices"][0]["message"].get("content")
            if content is None:
                texts = []
            elif isinstance(content, str):
                texts = [content]
            else:
                raise TypeError("unexpected content type")
    except (KeyError, IndexError, TypeError, AttributeError):
        raise ValueError("模型返回格式异常或为空，请检查模型与协议设置。") from None
    text = "\n".join(texts).strip()
    if not text:
        raise ValueError("模型没有返回可读取的内容。")
    return text


def encoded(image):
    img = ImageOps.exif_transpose(image)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        rgb = Image.alpha_composite(bg, rgba).convert("RGB")
    else:
        rgb = img.convert("RGB")
    rgb.thumbnail((2100, 2100))
    buf = io.BytesIO()
    rgb.save(buf, "JPEG", quality=88)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def image_batches(path):
    if path.suffix == ".pdf":
        with pdf_lock, pdfium.PdfDocument(path) as doc:
            pages = len(doc)
        for first in range(0, pages, 3):
            with pdf_lock, pdfium.PdfDocument(path) as doc:
                images = []
                for index in range(first, min(first + 3, pages)):
                    page = doc[index]
                    try:
                        bitmap = page.render(
                            scale=min(2.5, 2100 / max(page.get_size()))
                        )
                        try:
                            images.append(encoded(bitmap.to_pil()))
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
            yield images
    else:
        with Image.open(path) as image:
            yield [encoded(image)]
