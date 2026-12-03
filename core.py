"""不访问 QQ 或模型的解析、图片检查、去重逻辑。"""
import base64
import hashlib
import io
import json
import sqlite3
import time
import warnings

from PIL import Image, ImageOps


def decode_image(encoded: str, limit: int) -> tuple[bytes, bool, str]:
    if not isinstance(encoded, str):
        raise ValueError("图片没有 Base64 数据")
    if encoded.startswith("data:"):
        encoded = encoded.split(",", 1)[1]
    if len(encoded) > (limit + 2) // 3 * 4 + 4:
        raise ValueError("图片超过大小限制")
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > limit:
        raise ValueError("图片超过大小限制")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(raw)) as im:
            # GIF、WebP、APNG 等依据帧数判定，不把静态表情一律当动图。
            animated = bool(getattr(im, "is_animated", False))
            mime = Image.MIME.get(im.format, "")
            if mime not in {"image/jpeg", "image/png", "image/gif", "image/webp"}:
                raise ValueError("仅支持 JPEG、PNG/APNG、GIF、WebP 图片")
            im.verify()
    return raw, animated, mime


def decision(text: str) -> bool:
    return decision_details(text)[0]


def decision_details(text: str) -> tuple[bool, str]:
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    value = json.loads(text)
    if not isinstance(value, dict) or type(value.get("forward")) is not bool:
        raise ValueError('模型必须返回 {"forward": true/false}，本次不发送')
    reason = value.get("reason", "")
    if not isinstance(reason, str):
        raise ValueError("模型理由必须是文本")
    # 防止模型返回换行/终端控制字符伪造额外日志。
    reason = " ".join("".join(c if c.isprintable() else " " for c in reason).split())[:400]
    return value["forward"], reason or "模型未提供判断理由"


def pixel_digest(raw: bytes) -> str:
    """精确解码画面指纹；不做模糊匹配，动图包含所有帧、时长和循环。"""
    digest = hashlib.sha256(b"auto-banshi-pixels-v1")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(raw)) as im:
            count = getattr(im, "n_frames", 1)
            digest.update(json.dumps([count, im.info.get("loop") if count > 1 else None]).encode())
            for index in range(count):
                im.seek(index)
                frame = ImageOps.exif_transpose(im).convert("RGBA")
                digest.update(json.dumps([frame.size, im.info.get("duration", 0) if count > 1 else 0]).encode())
                digest.update(frame.tobytes())
    return "pixels-v1:" + digest.hexdigest()


def vision_images(raw: bytes, animated: bool, mime: str) -> list[dict]:
    """静态图使用原图；动图最多均匀采样六帧，不改变发送原文件。"""
    if not animated:
        frames = [(mime, raw)]
    else:
        frames = []
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as im:
                count = im.n_frames
                indices = sorted({round(i * (count - 1) / 5) for i in range(6)})
                for index in indices:
                    im.seek(index)
                    frame = im.convert("RGB")
                    frame.thumbnail((1024, 1024))
                    buf = io.BytesIO()
                    frame.save(buf, format="JPEG", quality=85)
                    frames.append(("image/jpeg", buf.getvalue()))
    return [{"type": "image_url", "image_url": {"url": f"data:{kind};base64," + base64.b64encode(data).decode("ascii")}} for kind, data in frames]


def resolve_stream(streams: list[dict], selector: str) -> dict:
    selector = selector.strip()
    matches = [s for s in streams if selector in (str(s.get("stream_id", "")), str(s.get("group_id", "")))]
    if not matches:
        matches = [s for s in streams if s.get("group_name") == selector]
    if len(matches) != 1:
        raise ValueError("群不存在或存在同名/多账号会话，请点“查看可用群”并填写唯一会话 ID")
    return matches[0]


def image_parts(message: dict) -> list[dict]:
    # 不展开引用或合并转发，避免把历史图片当作新图片转发。
    parts = message.get("raw_message", [])
    if not isinstance(parts, list):
        return []
    return [p for p in parts if isinstance(p, dict) and p.get("type") in {"image", "emoji"}]


class SentStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS sent (target TEXT, digest TEXT, sent_at REAL, PRIMARY KEY(target,digest))")
        self.db.execute("CREATE TABLE IF NOT EXISTS muted (stream_id TEXT PRIMARY KEY, route TEXT NOT NULL, name TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS forwarding_routes (platform TEXT PRIMARY KEY, sources TEXT NOT NULL, targets TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS forwarding_settings (platform TEXT PRIMARY KEY, settings TEXT NOT NULL)")
        self.db.commit()

    @staticmethod
    def digest(raw: bytes) -> str:
        return hashlib.sha256(raw).hexdigest()

    def contains(self, target: str, digest: str) -> bool:
        return self.db.execute("SELECT 1 FROM sent WHERE target=? AND digest=?", (target, digest)).fetchone() is not None

    def add(self, target: str, digest: str, pixels: str | None = None):
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO sent VALUES (?,?,?)",
                                [(target, key, time.time()) for key in (digest, pixels) if key])

    def close(self):
        self.db.close()

    def get_routes(self, platform):
        row = self.db.execute("SELECT sources, targets FROM forwarding_routes WHERE platform=?", (platform,)).fetchone()
        return (json.loads(row[0]), json.loads(row[1])) if row else None

    def save_routes(self, platform, sources, targets):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO forwarding_routes VALUES (?,?,?)",
                            (platform, json.dumps(sources), json.dumps(targets)))

    def get_settings(self, platform):
        row = self.db.execute("SELECT settings FROM forwarding_settings WHERE platform=?", (platform,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_dashboard(self, platform, sources, targets, settings):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO forwarding_routes VALUES (?,?,?)",
                            (platform, json.dumps(sources), json.dumps(targets)))
            self.db.execute("INSERT OR REPLACE INTO forwarding_settings VALUES (?,?)",
                            (platform, json.dumps(settings)))

    def muted_groups(self):
        return {row[0]: {"route": row[1], "name": row[2]} for row in self.db.execute("SELECT stream_id, route, name FROM muted")}

    def set_muted(self, stream_id, route, name, muted):
        if muted:
            self.db.execute("INSERT OR REPLACE INTO muted VALUES (?,?,?)", (stream_id, route, name))
        else:
            self.db.execute("DELETE FROM muted WHERE stream_id=?", (stream_id,))
        self.db.commit()


def group_route(platform, group_id, account_id="", scope=""):
    return json.dumps([str(platform or ""), str(group_id or ""), str(account_id or ""), str(scope or "")], ensure_ascii=False)
