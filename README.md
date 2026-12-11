# hot-search-bot：热榜推送机器人

每天早上 9 点、傍晚 6 点，把微博、知乎、抖音等平台的热榜推到你的飞书、钉钉或企业微信群。
也可以只盯几个关键词：榜上出现了才推，没出现就安静。

数据来自 [okdata 社媒数据 API](https://okdata.online/zh/?src=gh-hot-search-bot)。

- 一个 Python 文件，只用标准库；
- 用 GitHub Actions 定时跑，不用自己开服务器；
- 支持飞书、钉钉、企业微信群机器人（飞书、钉钉可加签），也能推 Slack 和 Telegram；
- 可选 8 个平台：微博、知乎、百度、头条、抖音、B站、小红书、快手；
- 一次取多少个平台都是 $0.03，一天两次一个月约 $1.8。

## 推到群里的样子

下面用的是 11 月 29 日傍晚读到的真实热榜（企业微信 / 钉钉的 Markdown 消息，`TOP_N=3`，`PLATFORMS=weibo,zhihu,douyin`）。
群里每条都能点开原链接，飞书里是富文本消息。

```
热榜 11-29 17:40

微博
1. 申论  235万
2. 公务员考试  102万
3. 我国成功发射一箭四星  78万

知乎
1. 成都 34 米人行横道绿灯仅 12 秒，4 级残疾男子加速通过被撞亡，法院判双方同责依据是什么？  953万
2. 如何看待长城汽车魏建军称销量排名下滑原因是内卷、资本裹挟、财务造假，排第九内心坦然，他们都睡不着觉？  395万
3. 肯德基为什么总想下架吮指原味鸡？  365万

抖音
1. 奏响和美乡村幸福曲
2. 杨瀚森确诊左脚踝高位扭伤  1189万
3. 火箭131:93大胜76人  1161万
```

设了关键词时，标题会变成「热榜关键词提醒（考试、火箭）」，只列命中的条目。

## 四步跑起来（GitHub Actions）

1. 点右上角 **Fork**，复制到自己账号下。
2. 在 [okdata](https://okdata.online/zh/signup/?src=gh-hot-search-bot) 注册（注册送试用额度），拿一个 key。
3. 在群里加一个机器人，复制它的 Webhook 地址：
   - 飞书：群设置 → 群机器人 → 添加机器人 → 自定义机器人。想加签就勾上「签名校验」，记下密钥。
   - 钉钉：群设置 → 机器人 → 添加机器人 → 自定义。安全设置选「加签」，记下 `SEC` 开头的密钥；
     或者选「自定义关键词」填 `热榜`。
   - 企业微信：群聊右上角 → 添加群机器人 → 新创建一个机器人。
4. 到你仓库的 **Settings → Secrets and variables → Actions**，在 **Secrets** 里新建：

   | 名字 | 填什么 |
   |---|---|
   | `OKDATA_API_KEY` | okdata 的 key |
   | `WEBHOOK_URL` | 机器人地址；推几个群就写几个，用逗号或换行隔开 |
   | `WEBHOOK_SECRET` | 加签密钥，没开加签就不建。多个群各有密钥时按地址的顺序用逗号隔开，没有密钥的位置留空 |

   然后到 **Actions** 页面启用工作流，点 **push → Run workflow** 手动跑一次，看看群里有没有收到。

想改推送内容，在同一页的 **Variables** 里新建（都可以不填）：

| 名字 | 说明 | 默认 |
|---|---|---|
| `PLATFORMS` | 推哪些平台，逗号隔开：`weibo,zhihu,baidu,toutiao,douyin,bilibili,xiaohongshu,kuaishou` | `weibo,zhihu,douyin` |
| `TOP_N` | 每个平台推前几条，1 到 50 | `10` |
| `KEYWORDS` | 只推含这些词的条目，逗号隔开，不分大小写；都没命中就不推 | 不过滤 |

推送时间在 `.github/workflows/push.yml` 的 `cron` 里改，用的是 UTC 时间（北京时间减 8 小时）。
GitHub 的定时任务高峰期可能晚几分钟到。

Slack 填 Incoming Webhook 地址；Telegram 填 `https://api.telegram.org/bot<token>/sendMessage?chat_id=<群 id>`。

## 在本地跑

```bash
git clone https://github.com/okdataapi/hot-search-bot
cd hot-search-bot
export OKDATA_API_KEY=okd_...      # 不要写进代码或提交到仓库
python3 bot.py --dry-run           # 只打印消息，不推送；--format wecom 换成企业微信格式
export WEBHOOK_URL='https://open.feishu.cn/open-apis/bot/v2/hook/...'
PLATFORMS=weibo,baidu KEYWORDS=新能源,电池 TOP_N=5 python3 bot.py
```

`--dry-run` 也会调一次接口，同样按次计费。

## 花多少钱

接口是 [`all.trends.list`](https://okdata.online/zh/apis/all/trends/list/?src=gh-hot-search-bot)，每次 $0.035，
不管选几个平台、每个平台取多少条，一次就把所有平台取回来。

| 推送频率 | 每月约 |
|---|---|
| 每天 2 次（默认） | $1.8 |
| 工作日每天 2 次 | $1.3 |
| 每小时 1 次（盯关键词） | $21.6 |

价格以 [prices.json](https://github.com/okdataapi/okdata/blob/main/docs/prices.json) 为准。

## 说明

- 这是 [okdata](https://okdata.online/zh/?src=gh-hot-search-bot) 的示例项目，不是任何平台的官方项目。脚本只调用 okdata 的接口，本身没有爬虫。
- 热榜数据有最多 10 分钟的缓存。
- 日志里只打印机器人地址的域名，不会把 Webhook 的 token 打出来。
- 只想看一眼现在的热搜：[okdata.online/zh/tools/hot-search](https://okdata.online/zh/tools/hot-search/?src=gh-hot-search-bot)。
- 测试：`python3 -m unittest discover -s tests`（本地模拟服务器，不联网、不花钱）。
- 问题和建议请提 issue。MIT 许可证。

---

## English

A hot-search bot: on a GitHub Actions schedule (09:00 and 18:00 Beijing time by default) it fetches the hot lists of
Weibo, Zhihu, Baidu, Toutiao, Douyin, Bilibili, Xiaohongshu and Kuaishou through the okdata API and pushes them to
Feishu/Lark, DingTalk or WeCom group robots (signed webhooks supported), plus Slack and Telegram. Optional keyword
alerts push only entries that contain your keywords; `TOP_N` caps entries per platform. One Python 3.9+ file,
standard library only. Each run is one call, $0.03 (about $1.8 a month at twice a day).

Fork the repo, add the `OKDATA_API_KEY` ([sign up](https://okdata.online/signup/?src=gh-hot-search-bot)) and
`WEBHOOK_URL` secrets (optional `WEBHOOK_SECRET`), set the `PLATFORMS`, `TOP_N`, `KEYWORDS` variables if you like,
and enable Actions. Try it locally with `python3 bot.py --dry-run`. Unofficial. MIT licence.
