"""
NodeSeek 每日签到
name: NodeSeek 每日签到
定时规则
cron: 10 8 * * *
version: v1.0.0
updated: 2026-11-17
"""

"""
NodeSeek 每日签到脚本

签到接口（HAR 实测）:
    POST https://www.nodeseek.com/api/attendance?random=true
    Header: Content-Length: 0 / Origin / Referer 指向 /board

青龙环境变量:
1. 推荐: nodeseek
   JSON 格式:
   {
     "accounts": [
       {
         "account_name": "账号1",
         "cookie": "session=xxx; cf_clearance=xxx",
         "proxy": ""
       }
     ]
   }

2. 兼容: NODESEEK_COOKIE / nodeseek_cookie
   多账号用换行或 & 分隔，每行一个完整 cookie。

3. 代理:
   NODESEEK_PROXY=http://host:port
   账号级 proxy 字段优先于全局变量。

4. UA:
   NODESEEK_UA="Mozilla/5.0 ..."
   cf_clearance 与浏览器 UA 强绑定，cookie 来自哪个浏览器就填哪个 UA。
   默认值对齐抓包里的 Edge 157 / Windows。

5. 调试:
   NODESEEK_DEBUG=1  打印接口返回原文（排查风控 / 已经在别处签到过）

6. 补充请求头（可选）:
   NODESEEK_EXTRA_HEADERS='{"refract-key":"...","refract-sign":"...","refract-version":"0.3.34"}'
   站点前端的 Service Worker 会给 /api/* 追加 refract-* 签名头。
   目前服务端只对匿名请求风控（无 UA / 无 cookie 返回 high risk action），
   带真实 cookie 直接请求即可。若日后强校验签名，可把抓到的头塞进这个变量，
   注意签名一般带时间戳，会过期。

7. 跳过证书校验（可选）:
   NODESEEK_INSECURE=1  使用自签证书的抓包代理时需要。

签到请求形态（实测，勿随意改）:
  保持 `POST /api/attendance?random=true` + 空 body（与浏览器 HAR 一致）。
  实测带表单 body（random=true 放 body，社区油猴脚本的写法）会让 Cloudflare
  直接回 303 挑战页；同一 IP 下空 body 则直达应用层（返回 JSON）。
  浏览器脚本能成立是因为它带着同源会话和 cf_clearance，服务端没必要冒险。

判定原则:
  只有接口明确返回 success=true 才算「签到成功」；
  「今天已经签到过」单独标记为已签到（达成每日目标，但不谎报本次签到）；
  high risk action / USER NOT FOUND / Cloudflare 挑战页都按失败上报。
"""

VERSION = "1.0.0"
BUILD = "2026-11-17.1"

import json
import os
import random
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests

CURRENT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = CURRENT_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT))

try:
    from notify import send
except Exception:  # notify.py 不存在时降级为控制台输出
    def send(title: str, content: str) -> None:
        print(f"\n{title}\n{content}")


BASE_URL = "https://www.nodeseek.com"
ATTENDANCE_URL = f"{BASE_URL}/api/attendance?random=true"
BOARD_URL = f"{BASE_URL}/board"
ENV_NAMES = ("nodeseek", "NODESEEK_COOKIE", "nodeseek_cookie")

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/157.0.0.0 Safari/537.36 Edg/157.0.0.0"
)

DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_UA,
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh-TW;q=0.9,zh-HK;q=0.8,zh;q=0.7,zh-Hans;q=0.6",
    # 只声明 gzip/deflate，避免容器缺 br/zstd 解码库
    "Accept-Encoding": "gzip, deflate",
    "sec-ch-ua": '"Not-A.Brand";v="99", "Microsoft Edge";v="157", "Chromium";v="157"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}

# 签到接口的专属头，与 HAR 里的 fetch 保持一致
ATTENDANCE_HEADERS = {
    "Accept": "*/*",
    "Content-Length": "0",
    "Origin": BASE_URL,
    "Referer": BOARD_URL,
}

ALREADY_MARKERS = (
    "已经签到",
    "已签到",
    "重复签到",
    "已经打过卡",
    "签到已完成",
    "已完成签到",
    "already",
)
INVALID_COOKIE_MARKERS = (
    "user not found",
    "未登录",
    "请先登录",
    "unauthorized",
    "login required",
)
RISK_MARKERS = (
    "high risk action",
    "risk control",
    "forbidden",
)
CF_MARKERS = ("just a moment", "cf-chl", "__cf$cv$params", "challenge-platform")


def env_flag(name: str) -> bool:
    """解析开关，字符串 "0"/"false"/"no" 视为关闭。"""
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


DEBUG = env_flag("NODESEEK_DEBUG")
VERIFY = not env_flag("NODESEEK_INSECURE")


@dataclass
class Account:
    account_name: str
    cookie: str
    proxy: str = ""


@dataclass
class AccountResult:
    account_name: str
    state: str  # signed / already / failed
    message: str
    gain: str = ""
    current: str = ""


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_text(text: str) -> str:
    return " ".join(str(text or "").split())


def excerpt(text: str, limit: int = 300) -> str:
    return normalize_text(text)[:limit]


def parse_cookie(cookie_text: str) -> dict:
    """手工按 ; 拆分 cookie。

    不用 SimpleCookie：它会改写 / 丢弃含非法字符的值，而 session、
    cf_clearance 的值里可能带 = % + 等字符。解析错位的表现就是「登录态丢失」。
    """
    text = cookie_text.strip()
    if text.lower().startswith("cookie:"):
        text = text[len("cookie:"):].strip()

    cookies = {}
    for chunk in text.replace("\r", "\n").replace("\n", ";").split(";"):
        name, separator, value = chunk.strip().partition("=")
        name = name.strip()
        if not separator or not name:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        cookies[name] = value
    return cookies


def split_cookie_accounts(cookie_text: str) -> list:
    if "\n" in cookie_text.strip():
        parts = cookie_text.splitlines()
    else:
        parts = cookie_text.split("&")
    return [part.strip() for part in parts if part.strip()]


def load_accounts() -> list:
    env_name = next((name for name in ENV_NAMES if os.getenv(name)), "")
    if not env_name:
        print(f"未获取到环境变量，请配置 {', '.join(ENV_NAMES)} 之一")
        return []

    raw_value = os.getenv(env_name, "").strip()
    default_proxy = os.getenv("NODESEEK_PROXY", "").strip()
    accounts = []

    if env_name == "nodeseek":
        try:
            config = json.loads(raw_value)
        except json.JSONDecodeError:
            config = None

        if isinstance(config, dict):
            raw_accounts = config.get("accounts", [])
            if isinstance(raw_accounts, list):
                for index, item in enumerate(raw_accounts, start=1):
                    if not isinstance(item, dict):
                        continue
                    cookie = str(item.get("cookie", "")).strip()
                    if not cookie:
                        continue
                    accounts.append(
                        Account(
                            account_name=str(item.get("account_name") or f"账号{index}"),
                            cookie=cookie,
                            proxy=str(item.get("proxy", "")).strip() or default_proxy,
                        )
                    )
        elif isinstance(config, list):
            for index, item in enumerate(config, start=1):
                if isinstance(item, dict):
                    cookie = str(item.get("cookie", "")).strip()
                    proxy = str(item.get("proxy", "")).strip() or default_proxy
                    account_name = str(item.get("account_name") or f"账号{index}")
                else:
                    cookie = str(item).strip()
                    proxy = default_proxy
                    account_name = f"账号{index}"
                if cookie:
                    accounts.append(Account(account_name, cookie, proxy))
        else:
            for index, cookie in enumerate(split_cookie_accounts(raw_value), start=1):
                accounts.append(Account(f"账号{index}", cookie, default_proxy))
    else:
        for index, cookie in enumerate(split_cookie_accounts(raw_value), start=1):
            accounts.append(Account(f"账号{index}", cookie, default_proxy))

    return accounts


def load_extra_headers() -> dict:
    raw = os.getenv("NODESEEK_EXTRA_HEADERS", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        print("NODESEEK_EXTRA_HEADERS 不是合法 JSON，已忽略")
        return {}
    if not isinstance(data, dict):
        print("NODESEEK_EXTRA_HEADERS 必须是 JSON 对象，已忽略")
        return {}
    return {str(key): str(value) for key, value in data.items()}


class NodeSeekClient:
    """单个账号的会话。"""

    def __init__(self, account: Account):
        self.account = account
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        ua = os.getenv("NODESEEK_UA", "").strip()
        if ua:
            self.session.headers["User-Agent"] = ua
        self.session.headers.update(load_extra_headers())
        if account.proxy:
            self.session.proxies.update({"http": account.proxy, "https": account.proxy})

        # 显式指定 domain，避免 cookiejar 因 host 前缀（www.）匹配不上而不发送
        for name, value in parse_cookie(account.cookie).items():
            self.session.cookies.set(name, value, domain=".nodeseek.com", path="/")

    def request(self, method: str, url: str, **kwargs):
        return self.session.request(method, url, timeout=25, verify=VERIFY, **kwargs)

    def warmup(self) -> None:
        """先访问一次 /board，模拟真实会话。

        Cloudflare 对「只打接口、不访问页面」的请求更敏感；预热失败不阻断签到。
        """
        try:
            response = self.request(
                "GET",
                BOARD_URL,
                headers={
                    "Accept": (
                        "text/html,application/xhtml+xml,application/xml;q=0.9,"
                        "image/avif,image/webp,image/apng,*/*;q=0.8"
                    ),
                    "Referer": f"{BASE_URL}/categories/daily",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "same-origin",
                },
            )
            print(f"  预热 /board: HTTP {response.status_code}，{len(response.content)} 字节")
        except requests.RequestException as exc:
            print(f"  预热 /board 失败（不影响签到）: {exc}")

    def attendance(self):
        """返回 (payload 或 None, HTTP 状态码, 响应原文)。"""
        response = self.request("POST", ATTENDANCE_URL, headers=ATTENDANCE_HEADERS, data=b"")
        raw = response.text or ""
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return payload, response.status_code, raw


def classify(payload, status_code: int, raw: str) -> tuple:
    """把接口响应归类为 (state, message, gain, current)。"""
    gain = ""
    current = ""

    if isinstance(payload, dict):
        message = normalize_text(payload.get("message") or payload.get("msg") or "")
        if payload.get("success") is True:
            if payload.get("gain") is not None:
                gain = str(payload.get("gain"))
            if payload.get("current") is not None:
                current = str(payload.get("current"))
            text = message or "签到成功"
            if gain:
                text = f"{text}（本次 +{gain}）"
            if current:
                text = f"{text}，当前 {current}"
            return "signed", text, gain, current

        lowered = message.lower()
        if any(marker in message or marker in lowered for marker in ALREADY_MARKERS):
            return "already", message or "今天已经签到过了", gain, current
        if any(marker in lowered for marker in RISK_MARKERS):
            return (
                "failed",
                f"被风控拦截: {message or 'high risk action'}。"
                "检查 cookie 是否含 cf_clearance、UA 是否与抓 cookie 的浏览器一致、是否需要用代理",
                gain,
                current,
            )
        if any(marker in lowered for marker in INVALID_COOKIE_MARKERS):
            return "failed", f"登录态无效: {message or 'USER NOT FOUND'}，请重新抓取 cookie", gain, current
        if message:
            return "failed", message, gain, current

        # 没有 message 但带了其他字段，原样展示，方便排查接口变更
        return "failed", f"未知响应: {excerpt(json.dumps(payload, ensure_ascii=False), 200)}", gain, current

    lowered_raw = (raw or "").lower()
    if any(marker in lowered_raw for marker in CF_MARKERS):
        return "failed", f"被 Cloudflare 挑战页拦截（HTTP {status_code}），cookie 里的 cf_clearance 可能已过期", gain, current

    return "failed", f"HTTP {status_code}，非 JSON 响应: {excerpt(raw, 200)}", gain, current


def process_account(account: Account) -> AccountResult:
    print(f"\n[{account.account_name}] 开始处理")
    client = NodeSeekClient(account)

    if DEBUG:
        cookie_names = sorted(parse_cookie(account.cookie).keys())
        print(f"  cookie 字段: {', '.join(cookie_names) or '空'}")
        print(f"  代理: {account.proxy or '无'}")

    client.warmup()

    try:
        payload, status_code, raw = client.attendance()
    except requests.RequestException as exc:
        print(f"  签到请求异常: {exc}")
        return AccountResult(account.account_name, "failed", f"请求异常: {exc}")

    if DEBUG:
        print(f"  签到响应: HTTP {status_code}，{excerpt(raw, 500)}")

    state, message, gain, current = classify(payload, status_code, raw)
    print(f"  结果: {message}")
    return AccountResult(account.account_name, state, message, gain, current)


def version_label() -> str:
    return f"v{VERSION} (build {BUILD})"


def build_notification(results: list, start_time: datetime, end_time: datetime) -> tuple:
    total = len(results)
    signed = sum(1 for item in results if item.state == "signed")
    already = sum(1 for item in results if item.state == "already")
    failed = total - signed - already

    if failed == 0 and signed:
        title = f"NodeSeek 签到成功 {signed}/{total}"
    elif failed and (signed or already):
        title = "NodeSeek 签到部分失败"
    elif failed:
        title = "NodeSeek 签到失败"
    else:
        title = "NodeSeek 今日已签到"

    state_labels = {"signed": "成功", "already": "已签到", "failed": "失败"}
    parts = []
    for item in results:
        label = state_labels.get(item.state, item.state)
        parts.append(f"[{label}] {item.account_name}: {item.message}")

    duration = int((end_time - start_time).total_seconds())
    parts.append(
        f"\n账号数: {total}，本次签到: {signed}，今日已签到: {already}，失败: {failed}"
    )
    parts.append(f"耗时: {duration} 秒")
    parts.append(f"脚本版本: {version_label()}")
    return title, "\n\n".join(parts)


def main() -> None:
    start_time = datetime.now()
    print("=" * 50)
    print("NodeSeek 每日签到脚本")
    print(f"版本: {version_label()}")
    print(f"调试模式: {'开启' if DEBUG else '关闭'}")
    print(f"开始时间: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 50)

    accounts = load_accounts()
    if not accounts:
        print("示例：nodeseek={'accounts':[{'account_name':'账号1','cookie':'session=xxx; cf_clearance=xxx'}]}")
        return

    print(f"共获取到 {len(accounts)} 个账号")
    results = []
    for index, account in enumerate(accounts):
        results.append(process_account(account))
        if index < len(accounts) - 1:
            wait_seconds = random.randint(2, 5)
            print(f"等待 {wait_seconds} 秒后处理下一个账号...")
            time.sleep(wait_seconds)

    end_time = datetime.now()
    print("=" * 50)
    print("执行完成")
    print(f"结束时间: {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"执行耗时: {int((end_time - start_time).total_seconds())} 秒")
    print("=" * 50)

    try:
        title, content = build_notification(results, start_time, end_time)
        send(title, content)
        print("推送通知发送完成")
    except Exception as exc:
        print(f"推送通知发送失败: {exc}")


if __name__ == "__main__":
    main()
