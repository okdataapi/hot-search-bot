"""Runs bot.py against a local mock of the okdata API and local fake group webhooks. No network, no real key."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock
from urllib.parse import parse_qsl, unquote, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
os.environ["NO_PROXY"] = "*"

import bot  # noqa: E402
from mock_okdata import TEST_KEY, MockOkdata, error, ok  # noqa: E402

ITEMS = [
    {"rank": 2, "name": "公务员考试", "heat": 1022269, "url": "https://s.weibo.com/weibo?q=2", "platform": "weibo"},
    {"rank": 1, "name": "申论[热]", "heat": 2354197, "url": "https://s.weibo.com/weibo?q=1", "platform": "weibo"},
    {"rank": 1, "name": "肯德基为什么总想下架吮指原味鸡？", "heat": 3650000, "url": "https://www.zhihu.com/question/1",
     "platform": "zhihu"},
    {"rank": 1, "name": "奏响和美乡村幸福曲", "heat": None, "url": "https://www.douyin.com/search/1", "platform": "douyin"},
    {"rank": 2, "name": "杨瀚森确诊左脚踝高位扭伤", "heat": 11889734, "url": None, "platform": "douyin"},
]
ENV_KEYS = ["OKDATA_API_KEY", "WEBHOOK_URL", "WEBHOOK_URLS", "WEBHOOK_SECRET", "WEBHOOK_SECRETS", "PLATFORMS",
            "KEYWORDS", "TOP_N"]


class FakeHooks:
    """Answers like each vendor's robot, by path: /feishu, /dingtalk, /wecom, /slack, /telegram, /broken."""
    REPLIES = {"feishu": '{"code":0,"msg":"success"}', "dingtalk": '{"errcode":0,"errmsg":"ok"}',
               "wecom": '{"errcode":0,"errmsg":"ok"}', "slack": "ok", "telegram": '{"ok":true}',
               "broken": '{"errcode":310000,"errmsg":"sign not match"}'}

    def __init__(self) -> None:
        self.posts: List[Dict[str, Any]] = []
        hooks = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                parts = urlsplit(self.path)
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                hooks.posts.append({"path": parts.path, "query": dict(parse_qsl(parts.query)),
                                    "body": json.loads(raw.decode("utf-8"))})
                payload = self.REPLIES_FOR(parts.path.strip("/")).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            @staticmethod
            def REPLIES_FOR(name: str) -> str:
                return FakeHooks.REPLIES.get(name, "{}")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def url(self, name: str) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/{name}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def fake_kind(url: str) -> str:
    name = urlsplit(url).path.strip("/")
    return "dingtalk" if name == "broken" else name


class BotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = MockOkdata({
            "/v1/all/trends/list": lambda q: (200, ok("all.trends.list", items=ITEMS, amount="0.03")),
        })
        bot.API = self.api.url
        self.hooks = FakeHooks()
        self.env = mock.patch.dict(os.environ, {k: "" for k in ENV_KEYS})
        self.env.start()
        os.environ["OKDATA_API_KEY"] = TEST_KEY
        self.kind = mock.patch.object(bot, "kind_of", fake_kind)
        self.kind.start()

    def tearDown(self) -> None:
        self.kind.stop()
        self.env.stop()
        self.api.close()
        self.hooks.close()

    def run_bot(self, *argv: str, **env: str) -> tuple:
        os.environ.update(env)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = bot.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    # okdata call

    def test_one_call_with_platforms_limit_and_idempotency_key(self) -> None:
        self.run_bot(WEBHOOK_URL=self.hooks.url("feishu"), PLATFORMS="weibo, zhihu", TOP_N="3")
        self.assertEqual(len(self.api.requests), 1)
        req = self.api.requests[0]
        self.assertEqual(req["query"], {"platforms": "weibo,zhihu", "limit": "3"})
        self.assertEqual(req["headers"]["authorization"], f"Bearer {TEST_KEY}")
        self.assertEqual(len(req["headers"]["idempotency-key"]), 36)

    def test_keywords_scan_the_full_board(self) -> None:
        self.run_bot("--dry-run", KEYWORDS="考试")
        self.assertEqual(self.api.requests[0]["query"]["limit"], "50")

    def test_missing_key_points_to_sign_up(self) -> None:
        code, _, log = self.run_bot(WEBHOOK_URL=self.hooks.url("feishu"), OKDATA_API_KEY="")
        self.assertEqual(code, 2)
        self.assertIn("src=gh-hot-search-bot", log)
        self.assertEqual(self.api.requests, [])

    def test_missing_webhook_stops_before_paying(self) -> None:
        code, _, log = self.run_bot()
        self.assertEqual(code, 2)
        self.assertIn("WEBHOOK_URL", log)
        self.assertEqual(self.api.requests, [])

    def test_bad_config_stops_before_paying(self) -> None:
        for env in ({"PLATFORMS": "weibo,tieba"}, {"TOP_N": "0"}, {"TOP_N": "abc"}, {"TOP_N": "51"}):
            code, _, log = self.run_bot("--dry-run", **env)
            self.assertEqual(code, 2, env)
            self.assertIn("配置有误", log)
        self.assertEqual(self.api.requests, [])

    def test_api_error_is_reported_and_nothing_is_pushed(self) -> None:
        self.api.routes["/v1/all/trends/list"] = lambda q: (402, error("insufficient_balance"))
        code, _, log = self.run_bot(WEBHOOK_URL=self.hooks.url("feishu"))
        self.assertEqual(code, 1)
        self.assertIn("insufficient_balance", log)
        self.assertIn("未计费", log)
        self.assertEqual(self.hooks.posts, [])

    def test_retries_reuse_the_idempotency_key(self) -> None:
        answers = [(503, error("upstream_busy", retry="same_key")), (200, ok("all.trends.list", items=ITEMS))]
        self.api.routes["/v1/all/trends/list"] = lambda q: answers.pop(0)
        with mock.patch.object(bot.time, "sleep"):
            code, _, _ = self.run_bot("--dry-run")
        self.assertEqual(code, 0)
        keys = {r["headers"]["idempotency-key"] for r in self.api.requests}
        self.assertEqual(len(self.api.requests), 2)
        self.assertEqual(len(keys), 1)

    # selection

    def test_select_orders_by_rank_caps_top_n_and_keeps_platform_order(self) -> None:
        groups = bot.select(ITEMS, ["douyin", "weibo"], 1, [])
        self.assertEqual(list(groups), ["douyin", "weibo"])
        self.assertEqual([t["name"] for t in groups["weibo"]], ["申论[热]"])

    def test_keywords_are_case_insensitive_and_drop_empty_platforms(self) -> None:
        items = ITEMS + [{"rank": 3, "name": "NBA 火箭", "platform": "douyin", "url": None}]
        groups = bot.select(items, ["weibo", "zhihu", "douyin"], 10, ["nba", "肯德基"])
        self.assertEqual({p: [t["name"] for t in g] for p, g in groups.items()},
                         {"zhihu": ["肯德基为什么总想下架吮指原味鸡？"], "douyin": ["NBA 火箭"]})

    def test_no_keyword_hit_means_no_push(self) -> None:
        code, _, log = self.run_bot(WEBHOOK_URL=self.hooks.url("feishu"), KEYWORDS="不存在的词")
        self.assertEqual(code, 0)
        self.assertIn("不推送", log)
        self.assertEqual(self.hooks.posts, [])

    def test_parse_helpers(self) -> None:
        self.assertEqual(bot.parse_platforms(""), ["weibo", "zhihu", "douyin"])
        self.assertEqual(bot.parse_platforms("Weibo，weibo,baidu"), ["weibo", "baidu"])
        self.assertEqual(bot.parse_top_n(None), 10)
        self.assertEqual(bot.format_heat(11889734), "1189万")
        self.assertEqual(bot.format_heat(None), "")
        self.assertEqual(bot.format_heat(980), "980")

    # pushing

    def test_pushes_to_every_vendor_in_its_format(self) -> None:
        urls = ",".join(self.hooks.url(n) for n in ("feishu", "dingtalk", "wecom", "slack")) + "," + self.hooks.url("telegram") + "?chat_id=42"
        code, _, log = self.run_bot(WEBHOOK_URLS=urls, PLATFORMS="weibo,douyin")
        self.assertEqual(code, 0, log)
        bodies = {p["path"].strip("/"): p["body"] for p in self.hooks.posts}
        self.assertEqual(set(bodies), {"feishu", "dingtalk", "wecom", "slack", "telegram"})
        feishu = bodies["feishu"]
        self.assertEqual(feishu["msg_type"], "post")
        rows = feishu["content"]["post"]["zh_cn"]["content"]
        self.assertIn({"tag": "a", "text": "申论[热]", "href": "https://s.weibo.com/weibo?q=1"}, rows[1])
        self.assertNotIn("timestamp", feishu)
        self.assertEqual(bodies["dingtalk"]["msgtype"], "markdown")
        self.assertIn("[申论\\[热\\]](https://s.weibo.com/weibo?q=1)  235万", bodies["dingtalk"]["markdown"]["text"])
        self.assertIn("2. 杨瀚森确诊左脚踝高位扭伤  1189万", bodies["wecom"]["markdown"]["content"])
        self.assertIn("<https://s.weibo.com/weibo?q=1|申论[热]>", bodies["slack"]["text"])
        self.assertEqual(bodies["telegram"]["parse_mode"], "HTML")
        self.assertEqual(bodies["telegram"]["chat_id"], "42")
        self.assertNotIn("/feishu", log)  # webhook paths carry tokens: only hosts are logged

    def test_feishu_signature(self) -> None:
        self.run_bot(WEBHOOK_URL=self.hooks.url("feishu"), WEBHOOK_SECRET="s3cret")
        body = self.hooks.posts[0]["body"]
        key = f"{body['timestamp']}\ns3cret".encode()
        self.assertEqual(body["sign"], base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode())

    def test_dingtalk_signature_in_query(self) -> None:
        self.run_bot(WEBHOOK_URL=self.hooks.url("dingtalk") + "?access_token=t", WEBHOOK_SECRET="SECabc")
        q = self.hooks.posts[0]["query"]
        self.assertEqual(q["access_token"], "t")
        expect = hmac.new(b"SECabc", f"{q['timestamp']}\nSECabc".encode(), hashlib.sha256).digest()
        self.assertEqual(unquote(q["sign"]), base64.b64encode(expect).decode())

    def test_secrets_line_up_with_urls(self) -> None:
        urls = f"{self.hooks.url('feishu')}\n{self.hooks.url('dingtalk')}"
        self.run_bot(WEBHOOK_URLS=urls, WEBHOOK_SECRETS=",ding")
        by = {p["path"].strip("/"): p for p in self.hooks.posts}
        self.assertNotIn("sign", by["feishu"]["body"])
        self.assertIn("sign", by["dingtalk"]["query"])

    def test_one_failed_group_does_not_stop_the_others(self) -> None:
        urls = f"{self.hooks.url('broken')},{self.hooks.url('wecom')}"
        code, _, log = self.run_bot(WEBHOOK_URLS=urls)
        self.assertEqual(code, 1)
        self.assertIn("sign not match", log)
        self.assertIn("1/2 个群成功", log)
        self.assertEqual(len(self.hooks.posts), 2)

    def test_dry_run_prints_and_does_not_push(self) -> None:
        code, out, log = self.run_bot("--dry-run", "--format", "wecom", WEBHOOK_URL=self.hooks.url("feishu"))
        self.assertEqual(code, 0)
        self.assertIn('"msgtype": "markdown"', out)
        self.assertIn("dry run", log)
        self.assertEqual(self.hooks.posts, [])

    def test_wecom_message_stays_under_the_size_cap(self) -> None:
        many = [{"rank": i, "name": "很长的热搜标题" * 8, "heat": 1, "url": f"https://x.cn/{i}", "platform": "weibo"}
                for i in range(1, 51)]
        body = bot.wecom_body("热榜", bot.select(many, ["weibo"], 50, []))
        self.assertLessEqual(len(body["markdown"]["content"].encode()), 4096)
        self.assertTrue(body["markdown"]["content"].endswith("…"))

    def test_kind_of_real_hosts(self) -> None:
        self.kind.stop()
        try:
            self.assertEqual(bot.kind_of("https://open.feishu.cn/open-apis/bot/v2/hook/x"), "feishu")
            self.assertEqual(bot.kind_of("https://open.larksuite.com/open-apis/bot/v2/hook/x"), "feishu")
            self.assertEqual(bot.kind_of("https://oapi.dingtalk.com/robot/send?access_token=x"), "dingtalk")
            self.assertEqual(bot.kind_of("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x"), "wecom")
            self.assertEqual(bot.kind_of("https://hooks.slack.com/services/x"), "slack")
            self.assertEqual(bot.kind_of("https://api.telegram.org/botX/sendMessage?chat_id=1"), "telegram")
            with self.assertRaises(ValueError):
                bot.kind_of("https://example.com/hook")
        finally:
            self.kind.start()


if __name__ == "__main__":
    unittest.main()
