#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
中国联通 · 签到页话费红包自动兑换话费充值抵扣券（独立脚本）

new Env('联通话费券兑换')
cron: 58 9,17 * * *
tag: 中国联通

每天 9:58 / 17:58 启动，等到 10:00 / 18:00 场次开场后只提交一次兑换。
场次只开放一两分钟，必须准点；结果接口常先回 0053「兑换失败」，
实际在后台排队处理，所以最终以红包账户明细里的兑换记录为准。

以下情况只写日志、不推送、退出码 0：
  - 今天已经兑过（不论面额、不论是不是在 App 里手动兑的）
  - 红包余额不够目标券面额（不够时不请求场次列表）
  - 离开场超过 3 分钟（多半是手动误触发）
提交过兑换后，成功或失败都推送；失败、登录失败、找不到场次时退出码 1。

环境变量：
  chinaUnicomCookie       与 unicom_daily.py 共用，只用第 1 个账号；登录逻辑直接复用同目录的 unicom_daily.py
  UNICOM_REDEEM_PRODUCT   可选，目标券名，默认「10元话费充值抵扣券」
  UNICOM_REDEEM_DRY_RUN=1 可选，只检查、打印将要做什么，不等待、不提交、不推送

兑到的券要在 App「我的-卡券」里激活，激活后 7 天内按固定金额充值时抵扣（10 元券满 100 元可用）。
"""
import os
import re
import sys
import json
import time
import importlib.util
from datetime import datetime, timedelta

SCRIPT_VERSION = "2026-12-13.r1"
UNICOM_DAILY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "unicom_daily.py")
TARGET = os.environ.get("UNICOM_REDEEM_PRODUCT", "10元话费充值抵扣券").strip()
DRY_RUN = os.environ.get("UNICOM_REDEEM_DRY_RUN", "").strip() == "1"
MAX_WAIT_SECONDS = 180
LEDGER_WAIT_SECONDS = 90
BASE = "https://act.10010.com/SigninApp"
ORIGIN = {"Origin": "https://img.client.10010.com"}
HEADERS = {
    "Origin": "https://img.client.10010.com",
    "Referer": "https://img.client.10010.com/",
    "X-Requested-With": "com.sinovatech.unicom.ui",
}
TIME_FMT = "%Y-%m-%d %H:%M:%S"


def mask(text):
    return re.sub(r"1\d{10}", lambda x: x.group(0)[:3] + "****" + x.group(0)[7:], str(text))


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def notify(title, body):
    title = f"[{SCRIPT_VERSION}] {title}"
    print(f"\n{title}\n{body}", flush=True)
    if DRY_RUN:
        print("[dry-run] 不推送通知")
        return
    try:
        from notify import send
    except Exception as e:
        print(f"加载通知模块失败: {e}")
        return
    for attempt in range(1, 4):
        try:
            send(title, body)
            return
        except Exception as e:
            print(f"推送失败（第 {attempt} 次）: {e}")
            if attempt < 3:
                time.sleep(20 * attempt)


def load_unicom():
    spec = importlib.util.spec_from_file_location("unicom_daily", UNICOM_DAILY_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def post(user, path, data=None, headers=ORIGIN):
    # 同一凭据几秒内登录两次时，后一次的会话在 act.10010.com 上回「您还没有登录」，
    # 马上重登仍然不行，隔 20 秒左右重登即恢复（2026-12-10 实测）。只重试一次。
    for attempt in (1, 2):
        res = user.request("post", BASE + path, data=data, headers=headers)
        if res is None:
            raise RuntimeError(f"{path} 请求失败")
        payload = res.json()
        if attempt == 1 and "登录" in str(payload.get("msg") or ""):
            log(f"{path} 提示「{payload.get('msg')}」，20 秒后重新登录再试")
            time.sleep(20)
            if not user.ensure_login():
                raise RuntimeError(f"重新登录失败：{getattr(user, 'login_error', '')}")
            continue
        return payload


def ledger_exchanges(user, since):
    """红包账户明细里 since 之后的兑换记录，[(时间, 记录)]，新的在前。"""
    payload = post(user, "/convert/phoneDetails", {"log_type": "1", "number": "1", "list_num": ""})
    if payload.get("status") != "0000":
        raise RuntimeError(f"账户明细查询失败: {payload.get('msg')}")
    rows = (payload.get("data") or {}).get("detailedBO") or []
    found = []
    for row in rows if isinstance(rows, list) else []:
        text = f"{row.get('from_bussname') or ''}{row.get('remark') or ''}"
        if "兑换" not in text:
            continue
        try:
            when = datetime.strptime(str(row.get("order_time")), TIME_FMT)
        except ValueError:
            continue
        if when >= since:
            found.append((when, row))
    return sorted(found, key=lambda x: x[0], reverse=True)


def find_session(user, attempts=4, gap=10):
    # 2026-12-13 09:58 实测：接口回 0000 但 datails 里没有 tabItems，几分钟后又正常，所以隔 10 秒重试
    for attempt in range(1, attempts + 1):
        payload = post(user, "/new_convert/prizeList")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        details = data.get("datails") if isinstance(data.get("datails"), dict) else {}
        tabs = details.get("tabItems")
        if payload.get("status") == "0000" and isinstance(tabs, list):
            break
        log(f"场次列表没有场次数据（第 {attempt}/{attempts} 次）: " + mask(json.dumps(payload, ensure_ascii=False))[:300])
        if attempt == attempts:
            raise RuntimeError(f"场次列表连续 {attempts} 次没有场次数据（{payload.get('status')} {payload.get('msg')}）")
        time.sleep(gap)
    now = datetime.now()
    candidates = []
    for tab in tabs:
        for item in tab.get("timeLimitQuanListData") or []:
            if item.get("product_name") != TARGET:
                continue
            start = datetime.strptime(item["startTime"], TIME_FMT)
            end = datetime.strptime(item["endTime"], TIME_FMT)
            if end > now:
                candidates.append((start, item, tab.get("time")))
    return min(candidates, key=lambda c: c[0]) if candidates else None


def nominal_price():
    """券名里的面额，例如「10元话费充值抵扣券」→ 10。"""
    match = re.match(r"(\d+(?:\.\d+)?)元", TARGET)
    return float(match.group(1)) if match else 0.0


def price_of(item):
    try:
        return float(item.get("eb_count_per"))
    except (TypeError, ValueError):
        return nominal_price()


def failure_reason(submit, result):
    for payload in (result, submit):
        if not payload:
            continue
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        detail = (data.get("rightBtn") or {}).get("name") if isinstance(data.get("rightBtn"), dict) else ""
        code = data.get("errorCode") or payload.get("status")
        msg = payload.get("msg") or payload.get("message") or ""
        parts = [p for p in (detail, msg) if p]
        if parts:
            return f"{' / '.join(parts)}（{code}）"
    return "未知原因"


def redeem(user, item):
    """提交一次兑换。返回 (是否成功, 说明, 账户明细里的记录或 None)。"""
    submitted_at = datetime.now()
    submit = post(user, "/convert/prizeConvert",
                  {"product_id": item["product_id"], "typeCode": item.get("type_code") or "0"}, HEADERS)
    log("提交: " + mask(json.dumps(submit, ensure_ascii=False))[:500])
    uuid_val = (submit.get("data") or {}).get("uuid") if isinstance(submit.get("data"), dict) else None
    if submit.get("status") != "0000" or not uuid_val:
        return False, failure_reason(submit, None), None

    result = None
    for i in range(1, 5):
        time.sleep(1.5)
        result = post(user, "/convert/prizeConvertResult", {"uuid": uuid_val}, HEADERS)
        log(f"结果 #{i}: " + mask(json.dumps(result, ensure_ascii=False))[:500])
        if result.get("status") == "0000":
            return True, "结果接口确认成功", None
        if isinstance(result.get("data"), dict) and result["data"].get("errorCode"):
            return False, failure_reason(submit, result), None

    # 0053 之类没有明确错误码：后台可能还在排队，按账户明细确认（2026-12-10 实测晚了约 25 秒入账）
    since = submitted_at - timedelta(seconds=30)
    deadline = time.time() + LEDGER_WAIT_SECONDS
    while time.time() < deadline:
        time.sleep(5)
        try:
            for when, row in ledger_exchanges(user, since):
                if TARGET in f"{row.get('from_bussname') or ''}{row.get('remark') or ''}":
                    log(f"账户明细已有兑换记录: {when:%H:%M:%S} {row.get('remark')}")
                    return True, f"结果接口返回 {failure_reason(submit, result)}，但账户明细已入账", row
        except Exception as e:
            log(f"查询账户明细出错: {e}")
    return False, failure_reason(submit, result) + f"，{LEDGER_WAIT_SECONDS} 秒内账户明细也没有兑换记录", None


def main():
    log(f"目标: {TARGET}{' [dry-run]' if DRY_RUN else ''}")
    unicom = load_unicom()
    accounts = [c for c in re.split(r"[&\n]", os.environ.get("chinaUnicomCookie", "")) if c.strip()]
    if not accounts:
        notify("联通兑换 ❌", "未配置 chinaUnicomCookie")
        return 1
    user = unicom.UserService(1, accounts[0].strip())
    user.configure_proxy()
    if not user.ensure_login():
        notify("联通兑换 ❌", f"登录失败：{getattr(user, 'login_error', '') or '凭据可能已失效'}")
        return 1

    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    done_today = ledger_exchanges(user, today)
    if done_today:
        when, row = done_today[0]
        log(f"今天 {when:%H:%M} 已兑换过（{row.get('remark')}），跳过")
        return 0

    balance = user.sign_getTelephone(silent=True)
    if balance is None:
        raise RuntimeError("红包余额查询失败")
    # 大多数日子余额都不够，先按券名面额比一下，不够就不去碰场次列表
    if balance < nominal_price():
        log(f"红包余额 {balance} 元不够 {nominal_price():g} 元，跳过")
        return 0

    session = find_session(user)
    if not session:
        notify("联通兑换 ❌", f"没有找到「{TARGET}」的可用场次（今天的场次都已结束，或活动改版了）")
        return 1
    start, item, tab_time = session
    price = price_of(item)
    log(f"场次 {tab_time} | 剩余 {item.get('stockSurplus')}/{item.get('stockSum')} | 面额 {price:g} 元 | 红包 {balance} 元")
    if balance < price:
        log(f"红包余额 {balance} 元不够 {price:g} 元，跳过")
        return 0

    wait = (start - datetime.now()).total_seconds()
    if DRY_RUN:
        log(f"[dry-run] 会在 {start:%H:%M:%S} 后提交一次兑换（距开场 {wait:.0f} 秒），本次不提交")
        return 0
    if wait > MAX_WAIT_SECONDS:
        log(f"距离 {tab_time} 场还有 {wait / 60:.0f} 分钟，超过 {MAX_WAIT_SECONDS} 秒等待上限，跳过")
        return 0
    if wait > 0:
        log(f"等待开场 {wait:.1f} 秒")
        time.sleep(wait + 0.5)

    ok, detail, row = redeem(user, item)
    time.sleep(1)
    after = None
    if row and row.get("books_after_num") is not None:
        try:
            after = float(row["books_after_num"]) / 100
        except (TypeError, ValueError):
            after = None
    if after is None:
        after = user.sign_getTelephone(silent=True)

    if ok:
        notify("联通兑换 ✅", "\n".join([
            f"{TARGET} 兑换成功（{tab_time} 场）",
            f"说明：{detail}",
            f"红包 {balance} → {after} 元",
            f"请在 App「我的-卡券」里激活，激活后 7 天内充值使用（{(item.get('back_remark') or '').strip()}），"
            f"券有效期至 {item.get('proValidendtimeFtm') or item.get('pro_validendtime')}",
        ]))
        return 0
    notify("联通兑换 ❌", f"{TARGET} 兑换失败（{tab_time} 场）\n原因：{detail}\n红包 {balance} → {after} 元")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        notify("联通兑换 ❌", f"脚本异常：{type(e).__name__}: {mask(e)}")
        sys.exit(1)
