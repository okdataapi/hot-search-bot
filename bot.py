#!/usr/bin/env python3
"""热榜推送机器人：定时取微博、知乎、百度、头条、抖音、B站、小红书、快手的热榜，推到飞书 / 钉钉 / 企业微信群。

数据来自 okdata 社媒数据 API（https://okdata.online），一次取全部平台 $0.03。Python 3.9+，只用标准库。
配置全走环境变量：

    OKDATA_API_KEY   okdata 的 key（必填）
    WEBHOOK_URL      群机器人地址；多个用逗号或换行隔开（也认 WEBHOOK_URLS）
    WEBHOOK_SECRET   加签密钥（飞书、钉钉）；多个群时按顺序用逗号隔开，留空表示不加签
    PLATFORMS        weibo,zhihu,baidu,toutiao,douyin,bilibili,xiaohongshu,kuaishou 里选，默认 weibo,zhihu,douyin
    KEYWORDS         只推含这些词的条目，逗号隔开；没命中就不推
    TOP_N            每个平台推前几条，默认 10，最多 50

    python3 bot.py --dry-run     # 只打印消息，不推送

Push China hot-search boards to Feishu / DingTalk / WeCom (also Slack, Telegram) group webhooks.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.error import HTTPError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from urllib.request import Request, urlopen

VERSION = "0.1.0"
SOURCE = "gh-hot-search-bot"
SIGN_UP = f"https://okdata.online/zh/signup/?src={SOURCE}"
API = os.environ.get("OKDATA_BASE_URL", "https://api.okdata.online").rstrip("/")
BEIJING = timezone(timedelta(hours=8))
PLATFORMS = {
    "weibo": "微博", "zhihu": "知乎", "baidu": "百度", "toutiao": "头条",
    "douyin": "抖音", "bilibili": "B站", "xiaohongshu": "小红书", "kuaishou": "快手",
}
DEFAULT_PLATFORMS = "weibo,zhihu,douyin"
DEFAULT_TOP_N = 10
MAX_LIMIT = 50
WECOM_MAX_BYTES = 4000  # WeCom markdown content is capped at 4096 bytes
RETRY_STATUSES = {429, 500, 502, 503, 504}


class ApiError(Exception):
    def __init__(self, code: str, message: str, *, charged: Optional[bool] = False, retry: str = "no",
                 retry_after: Optional[float] = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.charged, self.retry, self.retry_after = code, charged, retry, retry_after


class PushError(Exception):
    pass


# ---------- okdata ----------

def fetch_trends(platforms: List[str], limit: int, key: str,
                 sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
    """One paid call for all platforms; retries reuse the Idempotency-Key, so a lost answer is not charged twice
    (a retry after a data-source failure may be)."""
    headers = {"Authorization": f"Bearer {key}", "Idempotency-Key": str(uuid.uuid4()), "Accept": "application/json",
               "User-Agent": f"{SOURCE}/{VERSION}"}
    url = f"{API}/v1/all/trends/list?" + urlencode({"platforms": ",".join(platforms), "limit": limit})
    return request_json(url, headers, sleep)


def _http_error(exc: HTTPError) -> ApiError:
    try:
        body = json.loads(exc.read().decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        body = None
    if isinstance(body, dict) and "code" in body:
        return ApiError(str(body["code"]), str(body.get("message")), charged=body.get("charged", False),
                        retry=str(body.get("retry", "no")), retry_after=body.get("retry_after_seconds"))
    return ApiError(f"http_{exc.code}", str(exc.reason), charged=None, retry="yes" if exc.code in RETRY_STATUSES else "no")


def request_json(url: str, headers: Dict[str, str], sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
    """GET with up to 2 retries on the same Idempotency-Key. After a lost answer the call may still be running on
    the server: wait for it, and if we give up, say the charge is unknown."""
    retries, waits, ambiguous = 0, 0, False
    while True:
        try:
            with urlopen(Request(url, headers=headers), timeout=90) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            if isinstance(body, dict) and body.get("code") == "ok":
                return body
            err = (ApiError(str(body.get("code")), str(body.get("message"))) if isinstance(body, dict)
                   else ApiError("bad_response", "unexpected answer", charged=None, retry="same_key"))
        except HTTPError as exc:
            err = _http_error(exc)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            err = ApiError("connection_error", str(exc), charged=None, retry="same_key")
        ambiguous = ambiguous or err.charged is None
        if ambiguous and err.code == "rate_limited" and waits < 5:
            waits += 1
            sleep(_wait(err.retry_after, 1.0))
            continue
        if err.retry not in ("yes", "same_key") or retries == 2:
            if ambiguous and err.charged is False:
                err.charged = None  # an earlier attempt may still finish and be billed
            raise err
        sleep(_wait(err.retry_after, 2.0 ** retries))
        retries += 1


def _wait(value: Any, default: float) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    return min(max(seconds, 0.0), 30.0)


# ---------- config & selection ----------

def split_list(value: Optional[str]) -> List[str]:
    return [p.strip() for p in re.split(r"[,，\n]", value or "") if p.strip()]


def parse_platforms(value: Optional[str]) -> List[str]:
    names = [p.lower() for p in split_list(value or DEFAULT_PLATFORMS)]
    unknown = [p for p in names if p not in PLATFORMS]
    if unknown:
        raise ValueError(f"不认识的平台：{', '.join(unknown)}。可选：{', '.join(PLATFORMS)}")
    return list(dict.fromkeys(names))


def parse_top_n(value: Optional[str]) -> int:
    if not (value or "").strip():
        return DEFAULT_TOP_N
    try:
        n = int(value)  # type: ignore[arg-type]
    except ValueError:
        raise ValueError(f"TOP_N 要是 1 到 {MAX_LIMIT} 的整数，现在是 {value!r}") from None
    if not 1 <= n <= MAX_LIMIT:
        raise ValueError(f"TOP_N 要是 1 到 {MAX_LIMIT} 的整数，现在是 {n}")
    return n


def select(items: List[Dict[str, Any]], platforms: List[str], top_n: int,
           keywords: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """Group by platform in the asked order; keep entries containing a keyword (if any), at most top_n each."""
    wanted = [k.lower() for k in keywords]
    groups: Dict[str, List[Dict[str, Any]]] = {p: [] for p in platforms}
    for item in sorted(items, key=lambda t: (t.get("rank") is None, t.get("rank") or 0)):
        group = groups.get(str(item.get("platform")))
        if group is None or len(group) >= top_n or not item.get("name"):
            continue
        if wanted and not any(k in str(item["name"]).lower() for k in wanted):
            continue
        group.append(item)
    return {p: g for p, g in groups.items() if g}


# ---------- message formats ----------

def format_heat(heat: Any) -> str:
    if not isinstance(heat, (int, float)) or heat <= 0:
        return ""
    return f"{heat / 10000:.0f}万" if heat >= 10000 else str(int(heat))


def title_of(keywords: List[str], now: datetime) -> str:
    when = now.astimezone(BEIJING).strftime("%m-%d %H:%M")
    return f"热榜关键词提醒（{'、'.join(keywords)}）{when}" if keywords else f"热榜 {when}"


def md_escape(text: str) -> str:
    return re.sub(r"([\[\]])", r"\\\1", text)


def markdown_lines(groups: Dict[str, List[Dict[str, Any]]]) -> List[str]:
    lines: List[str] = []
    for platform, items in groups.items():
        lines.append(f"**{PLATFORMS[platform]}**")
        for t in items:
            name = md_escape(str(t["name"]))
            heat = format_heat(t.get("heat"))
            entry = f"[{name}]({t['url']})" if t.get("url") else name
            lines.append(f"{t.get('rank')}. {entry}" + (f"  {heat}" if heat else ""))
        lines.append("")
    return lines


def feishu_body(title: str, groups: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    content: List[List[Dict[str, Any]]] = []
    for platform, items in groups.items():
        content.append([{"tag": "text", "text": f"【{PLATFORMS[platform]}】"}])
        for t in items:
            heat = format_heat(t.get("heat"))
            row: List[Dict[str, Any]] = [{"tag": "text", "text": f"{t.get('rank')}. "}]
            row.append({"tag": "a", "text": str(t["name"]), "href": t["url"]} if t.get("url")
                       else {"tag": "text", "text": str(t["name"])})
            if heat:
                row.append({"tag": "text", "text": f"  {heat}"})
            content.append(row)
    return {"msg_type": "post", "content": {"post": {"zh_cn": {"title": title, "content": content}}}}


def dingtalk_body(title: str, groups: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    text = "\n\n".join([f"#### {title}", *[l for l in markdown_lines(groups) if l]])
    return {"msgtype": "markdown", "markdown": {"title": title, "text": text}}


def wecom_body(title: str, groups: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    lines = [f"### {title}"]
    for line in markdown_lines(groups):
        if len("\n".join(lines + [line, "…"]).encode("utf-8")) > WECOM_MAX_BYTES:
            lines.append("…")
            break
        lines.append(line)
    return {"msgtype": "markdown", "markdown": {"content": "\n".join(lines).strip()}}


def slack_body(title: str, groups: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    lines = [f"*{title}*"]
    for platform, items in groups.items():
        lines.append(f"*{PLATFORMS[platform]}*")
        for t in items:
            name = str(t["name"]).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            lines.append(f"{t.get('rank')}. " + (f"<{t['url']}|{name}>" if t.get("url") else name))
    return {"text": "\n".join(lines)}


def telegram_body(title: str, groups: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    def esc(s: str) -> str:
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    lines = [f"<b>{esc(title)}</b>"]
    for platform, items in groups.items():
        lines.append(f"\n<b>{PLATFORMS[platform]}</b>")
        for t in items:
            name = esc(str(t["name"]))
            lines.append(f"{t.get('rank')}. " + (f'<a href="{esc(t["url"])}">{name}</a>' if t.get("url") else name))
    return {"text": "\n".join(lines), "parse_mode": "HTML", "disable_web_page_preview": True}


BUILDERS = {"feishu": feishu_body, "dingtalk": dingtalk_body, "wecom": wecom_body,
            "slack": slack_body, "telegram": telegram_body}


def kind_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith(("feishu.cn", "larksuite.com", "larkoffice.com")):
        return "feishu"
    if host.endswith("dingtalk.com"):
        return "dingtalk"
    if host == "qyapi.weixin.qq.com":
        return "wecom"
    if host == "hooks.slack.com":
        return "slack"
    if host == "api.telegram.org":
        return "telegram"
    raise ValueError(f"认不出这是哪家的机器人地址：{host or url}")


# ---------- signing & sending ----------

def feishu_sign(secret: str, ts: int) -> str:
    key = f"{ts}\n{secret}".encode("utf-8")
    return base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()


def dingtalk_sign(secret: str, ts_ms: int) -> str:
    digest = hmac.new(secret.encode("utf-8"), f"{ts_ms}\n{secret}".encode("utf-8"), hashlib.sha256).digest()
    return quote(base64.b64encode(digest).decode(), safe="")


def signed(kind: str, url: str, body: Dict[str, Any], secret: str, now: float) -> Tuple[str, Dict[str, Any]]:
    if kind == "telegram":  # https://api.telegram.org/bot<token>/sendMessage?chat_id=<id>
        chat = dict(parse_qsl(urlsplit(url).query)).get("chat_id")
        return url, ({**body, "chat_id": chat} if chat else body)
    if not secret:
        return url, body
    if kind == "feishu":
        ts = int(now)
        return url, {**body, "timestamp": str(ts), "sign": feishu_sign(secret, ts)}
    if kind == "dingtalk":
        ts_ms = int(now * 1000)
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}timestamp={ts_ms}&sign={dingtalk_sign(secret, ts_ms)}", body
    return url, body


def check_reply(kind: str, raw: str) -> None:
    if kind == "slack":
        if raw.strip() != "ok":
            raise PushError(raw[:200])
        return
    try:
        reply = json.loads(raw)
    except ValueError:
        raise PushError(f"回了看不懂的内容：{raw[:200]}") from None
    if kind == "telegram":
        ok = reply.get("ok") is True
    elif kind == "feishu":
        ok = reply.get("code", reply.get("StatusCode")) == 0
    else:
        ok = reply.get("errcode") == 0
    if not ok:
        raise PushError(raw[:200])


def post(kind: str, url: str, body: Dict[str, Any]) -> None:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=data, method="POST",
                  headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": f"{SOURCE}/{VERSION}"})
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except HTTPError as exc:
        raise PushError(f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:200]}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise PushError(f"连不上：{exc}") from None
    check_reply(kind, raw)


def safe_host(url: str) -> str:
    """Webhook URLs carry tokens: logs show only the host."""
    return urlsplit(url).hostname or "?"


# ---------- main ----------

def use_utf8() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace" if stream is sys.stderr else "strict")


def webhooks_from_env() -> List[Tuple[str, str]]:
    urls = split_list(os.environ.get("WEBHOOK_URLS") or os.environ.get("WEBHOOK_URL"))
    secrets = [s.strip() for s in (os.environ.get("WEBHOOK_SECRETS") or os.environ.get("WEBHOOK_SECRET") or "").split(",")]
    if len(secrets) == 1:
        secrets = secrets * len(urls)  # one secret (or none) for every group
    return [(u, secrets[i] if i < len(secrets) else "") for i, u in enumerate(urls)]


def main(argv: Optional[List[str]] = None) -> int:
    use_utf8()
    p = argparse.ArgumentParser(description="把各平台热榜推到飞书 / 钉钉 / 企业微信群（数据来自 okdata，每次 $0.03）。")
    p.add_argument("--dry-run", action="store_true", help="只打印要推的消息，不推送")
    p.add_argument("--format", choices=sorted(BUILDERS), help="--dry-run 时按哪家的格式打印，默认按第一个 webhook，没有就飞书")
    args = p.parse_args(argv)
    try:
        platforms = parse_platforms(os.environ.get("PLATFORMS"))
        top_n = parse_top_n(os.environ.get("TOP_N"))
        hooks = [(u, s, kind_of(u)) for u, s in webhooks_from_env()]
    except ValueError as err:
        print(f"配置有误：{err}", file=sys.stderr)
        return 2
    if not hooks and not args.dry_run:
        print("缺少 WEBHOOK_URL。先在群里加一个自定义机器人，把地址填进来；或者加 --dry-run 只看消息。", file=sys.stderr)
        return 2
    key = os.environ.get("OKDATA_API_KEY", "").strip()
    if not key:
        print(f"缺少 OKDATA_API_KEY。先在 {SIGN_UP} 注册拿 key。", file=sys.stderr)
        return 2
    keywords = split_list(os.environ.get("KEYWORDS"))
    # with keywords, scan the whole board (50 per platform; same price) and keep the first top_n matches
    try:
        body = fetch_trends(platforms, MAX_LIMIT if keywords else top_n, key)
    except ApiError as err:
        charged = "不扣费" if err.charged is False else "是否扣费未知"
        print(f"热榜没取到：{err}（{charged}）", file=sys.stderr)
        return 1
    cost = (body.get("meta") or {}).get("billing", {}).get("amount", "?")
    groups = select((body.get("data") or {}).get("items") or [], platforms, top_n, keywords)
    if not groups:
        print(f"没有{'命中关键词的' if keywords else ''}条目，这次不推送（花费 ${cost}）。", file=sys.stderr)
        return 0
    title = title_of(keywords, datetime.now(timezone.utc))
    if args.dry_run:
        kind = args.format or (hooks[0][2] if hooks else "feishu")
        print(json.dumps(BUILDERS[kind](title, groups), ensure_ascii=False, indent=2))
        print(f"（dry run，没有推送；花费 ${cost}）", file=sys.stderr)
        return 0
    failed = 0
    for url, secret, kind in hooks:
        target, payload = signed(kind, url, BUILDERS[kind](title, groups), secret, time.time())
        try:
            post(kind, target, payload)
            print(f"已推送到 {kind}（{safe_host(url)}）", file=sys.stderr)
        except PushError as err:
            failed += 1
            print(f"推送到 {kind}（{safe_host(url)}）失败：{err}", file=sys.stderr)
    total = sum(len(g) for g in groups.values())
    print(f"{len(groups)} 个平台 {total} 条，{len(hooks) - failed}/{len(hooks)} 个群成功（花费 ${cost}）", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
