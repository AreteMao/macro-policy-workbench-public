"""阿里云百炼向量模型客户端（OpenAI 兼容接口）。当前使用 qwen3.7-text-embedding。

配置从环境变量读，没有就读仓库根目录的 .env（.env 不进 git）：
  DASHSCOPE_API_KEY      必填；北京、新加坡等地域的 Key 不通用
  DASHSCOPE_BASE_URL     默认 https://dashscope.aliyuncs.com/compatible-mode/v1（北京）
  EMBEDDING_MODEL        默认 qwen3.7-text-embedding
  EMBEDDING_DIMENSIONS   默认 1024

接口要点（2026-11 核对官方文档）：
  qwen3.7-text-embedding：每次最多 20 条、每条最多 12.8 万 token，维度 2560/2048/1536/1024/768/512/256（默认 1024），
    新加坡限流约每分钟 24000 次请求、100 万 token；
  text-embedding-v4：每次最多 10 条、每条最多 8192 token，维度 2048…64（默认 1024），限流约每分钟 1800 次。
官方新接口地址带工作空间 ID：https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1（新加坡）、
  https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1（北京）；Key 分地域，不通用。
文档未说明返回向量是否归一化，这里统一做 L2 归一化。
text_type（query / document）只有 DashScope 原生接口支持，兼容接口按默认的 document 处理——
给入库文本向量化正合适；以后给检索查询向量化要改走原生接口。
"""

from __future__ import annotations

import math
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from fetcher.common import REPO_ROOT

MAX_BATCH = {"qwen3.7-text-embedding": 20, "qwen3.7-text-embedding-flash": 20, "text-embedding-v4": 10}
DEFAULT_MODEL = "qwen3.7-text-embedding"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def load_dotenv(path: Path = REPO_ROOT / ".env") -> None:
    """极简 .env 读取：KEY=VALUE，忽略空行和 # 注释；已存在的环境变量不覆盖。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


@dataclass
class Settings:
    api_key: str
    base_url: str
    model: str
    dimensions: int

    @property
    def batch(self) -> int:
        """该模型每次请求最多几条文本（未知模型按保守的 10 条）。"""
        return MAX_BATCH.get(self.model, 10)

    @property
    def key(self) -> str:
        """写进数据库 model 列的名字：模型@维度（维度不同的向量不能混用）。"""
        return f"{self.model}@{self.dimensions}"


def settings() -> Settings:
    load_dotenv()
    key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if not key:
        raise SystemExit("没有找到 DASHSCOPE_API_KEY：请在仓库根目录的 .env 里填写（模板见 .env.example）")
    return Settings(api_key=key,
                    base_url=os.environ.get("DASHSCOPE_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
                    model=os.environ.get("EMBEDDING_MODEL", DEFAULT_MODEL),
                    dimensions=int(os.environ.get("EMBEDDING_DIMENSIONS", "1024")))


class RateLimiter:
    """每秒最多 rate 次请求（多线程共享）。"""

    def __init__(self, rate: float) -> None:
        self.interval = 1.0 / rate
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next_at)
            self.next_at = at + self.interval
        if at > now:
            time.sleep(at - now)


class EmbeddingError(RuntimeError):
    pass


class Embedder:
    def __init__(self, cfg: Settings, requests_per_second: float = 20.0) -> None:
        self.cfg = cfg
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {cfg.api_key}",
                                     "Content-Type": "application/json"})
        self.limiter = RateLimiter(requests_per_second)
        self.tokens = 0
        self._lock = threading.Lock()

    def embed_batch(self, texts: list[str], attempts: int = 6) -> list[list[float]]:
        """一次请求（≤ 模型上限条数），返回 L2 归一化后的向量，顺序与输入一致。"""
        if not 0 < len(texts) <= self.cfg.batch:
            raise ValueError(f"每次 1–{self.cfg.batch} 条，收到 {len(texts)} 条")
        body = {"model": self.cfg.model, "input": texts, "dimensions": self.cfg.dimensions,
                "encoding_format": "float"}
        delay = 2.0
        for i in range(attempts):
            self.limiter.wait()
            try:
                r = self.session.post(f"{self.cfg.base_url}/embeddings", json=body, timeout=60)
            except requests.RequestException as e:
                err = f"网络错误：{type(e).__name__}"
            else:
                if r.status_code == 200:
                    data = r.json()
                    rows = sorted(data["data"], key=lambda d: d["index"])
                    if len(rows) != len(texts):
                        raise EmbeddingError(f"返回 {len(rows)} 条向量，期望 {len(texts)} 条")
                    with self._lock:
                        self.tokens += int((data.get("usage") or {}).get("total_tokens", 0))
                    return [normalize(d["embedding"]) for d in rows]
                err = f"HTTP {r.status_code}：{r.text[:300]}"
                if r.status_code not in (429, 500, 502, 503, 504):
                    raise EmbeddingError(err)          # 4xx（Key 错、参数错）重试也没用
            if i < attempts - 1:
                time.sleep(delay)
                delay = min(delay * 2, 60)
        raise EmbeddingError(f"重试 {attempts} 次仍失败，最后一次：{err}")


def normalize(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def to_pg(v: list[float]) -> str:
    """向量 → pgvector 文本格式。"""
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
