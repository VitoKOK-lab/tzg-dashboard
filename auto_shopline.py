#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Shopline 自動下載訂單報表 v3.1
- Session 儲存：登入一次，之後自動重用
- 支援 Google Authenticator 2FA（手動登入後不再需要）
- 正確選擇器：a.export-item
- 🆕 支援指定日期範圍：
    python auto_shopline.py                       # 預設：當月 1 號 ~ 今天
    python auto_shopline.py --month 2026-03       # 整個 3 月
    python auto_shopline.py --start 2026-01-01 --end 2026-01-31
"""
import os
import re
import sys
import json
import time
import argparse
import calendar as _cal
from pathlib import Path
from datetime import datetime, timedelta
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

try:
    import pyotp
    HAS_PYOTP = True
except ImportError:
    HAS_PYOTP = False

load_dotenv()

EMAIL        = os.getenv('SHOPLINE_EMAIL', '')
PASSWORD     = os.getenv('SHOPLINE_PASSWORD', '')
TOTP_SECRET  = os.getenv('TZG_TOTP_SECRET', '').strip()

SHOP_ID      = 'tzgrotw251'
LOGIN_URL    = f'https://admin.shoplineapp.com/admin/{SHOP_ID}'
REPORT_URL   = f'https://admin.shoplineapp.com/admin/{SHOP_ID}/reports/orders_by_product'
DATA_DIR     = Path('./data')
SESSION_FILE = Path('./shopline_session.json')   # 儲存登入 Session

# 第一次測試用 False（看得見）；確認OK後改 True（背景執行）
# 排程模式可用環境變數 TZG_HEADLESS=1 強制 headless（launchd 半夜自動跑用）
HEADLESS = os.getenv('TZG_HEADLESS', '0') == '1'

# 背景模式登入失敗（Session 過期、自動 2FA 也過不了）時的結束碼：
# 主流程.sh 看到 3 會跳通知、改用看得見的瀏覽器重跑一次讓人登入
LOGIN_NEEDED_EXIT = 3

def log(msg):
    print(f'[{datetime.now():%H:%M:%S}] {msg}')

def is_logged_in(page):
    """確認目前頁面是否已登入"""
    url = page.url
    log(f'目前 URL：{url}')
    # 只要不在 SSO 登入頁，且在 shoplineapp.com 後台，就視為已登入
    return 'admin.shoplineapp.com' in url and 'sso.' not in url and '/oauth/' not in url

# 2FA 驗證碼欄位：排除帳號、密碼、隱藏欄位後，看得見的文字/數字輸入框
OTP_CANDIDATES = (
    'input:not([type="email"]):not([type="password"]):not([type="hidden"])'
    ':not([type="checkbox"]):not([type="radio"]):not([type="submit"])'
    ':not([name*="email"]):not([name*="account"]):not([name*="user"])'
)


def _visible(loc):
    try:
        return loc.is_visible() and loc.is_enabled()
    except Exception:
        return False


def manual_login(page):
    """開啟瀏覽器讓使用者手動登入（含 2FA）"""
    log('=' * 50)
    log('需要手動登入 — 請看【彈出的 Chromium 瀏覽器視窗】')
    log('（不是你平常用的 Chrome，是另一個新開的視窗）')
    log('  1. 在那個視窗輸入帳號密碼')
    log('  2. 輸入 Google Authenticator 驗證碼')
    log('  3. 進入後台後腳本會自動繼續（不需要按 Enter）')
    log('=' * 50)

    page.goto(LOGIN_URL, wait_until='load', timeout=30000)

    # ── 步驟 1：填 email ──
    try:
        page.wait_for_selector('input[type="email"]', timeout=8000)
        page.locator('input[type="email"]').first.fill(EMAIL)
        page.wait_for_timeout(500)
        # 點送出（可能是 Next 或直接 Sign In）
        page.locator('button[type="submit"], input[type="submit"]').first.click()
        log('已填 email 並送出')
    except PlaywrightTimeout:
        log('[!] 找不到 email 欄位，請手動操作')

    # ── 步驟 2：填 password（部分 SSO 分兩頁）──
    try:
        page.wait_for_selector('input[type="password"]', timeout=8000)
        page.locator('input[type="password"]').first.fill(PASSWORD)
        page.wait_for_timeout(500)
        page.locator('button[type="submit"], input[type="submit"]').first.click()
        log('已填密碼並送出')
    except PlaywrightTimeout:
        log('[!] 找不到密碼欄位，可能已跳過')

    # ── 步驟 3：2FA 驗證碼 ──
    # 舊版只等 15 秒、只認少數幾種欄位名稱，Shopline 的驗證碼頁對不上就直接跳過
    # （2026-12-21 實測：有 TZG_TOTP_SECRET 也沒自動填）。改成輪詢最多 90 秒，
    # 任何「看得見、不是帳號密碼」的輸入框都當驗證碼欄位；6 格分開的輸入框用鍵盤逐字打。
    log('等待 2FA 驗證碼頁面...')
    auto = bool(TOTP_SECRET and HAS_PYOTP)
    if not auto:
        log('（.env 沒有 TZG_TOTP_SECRET 或缺 pyotp，需要在 Chromium 視窗手動輸入驗證碼）')
    filled = False
    for i in range(90):
        if re.search(r'/admin/tzgrotw251(/|$)', page.url) and 'sso' not in page.url:
            break  # 已進後台（可能不需要 2FA）
        boxes = [b for b in page.locator(OTP_CANDIDATES).all() if _visible(b)]
        if boxes and not filled:
            if not auto:
                log('偵測到 2FA 輸入框，請在 Chromium 視窗輸入驗證碼...')
                break
            code = pyotp.TOTP(TOTP_SECRET).now()
            try:
                if len(boxes) >= 6:          # 6 格分開的驗證碼欄位
                    boxes[0].click()
                    page.keyboard.type(code, delay=80)
                else:
                    boxes[0].fill(code)
                page.wait_for_timeout(400)
                page.keyboard.press('Enter')
                page.wait_for_timeout(800)
                btn = page.locator('button[type="submit"]:visible, input[type="submit"]:visible')
                if btn.count() and 'sso' in page.url:
                    btn.first.click()
                filled = True
                log(f'已自動填入並送出 2FA 驗證碼（{len(boxes)} 個欄位）')
            except Exception as e:
                log(f'[!] 自動填 2FA 失敗：{e}')
                break
        page.wait_for_timeout(1000)
    else:
        if not filled:
            log('[!] 90 秒內沒找到 2FA 輸入框，截圖：debug_2fa.png')
            try:
                page.screenshot(path='debug_2fa.png', full_page=True)
                log('  頁面輸入框：' + json.dumps(page.evaluate(
                    "() => [...document.querySelectorAll('input')].map(e => ({type:e.type,name:e.name,id:e.id,ph:e.placeholder,ml:e.maxLength}))"
                ), ensure_ascii=False)[:600])
            except Exception:
                pass

    # ── 最終等待：跳轉到後台（最多 3 分鐘）──
    log('等待進入後台...')
    try:
        page.wait_for_url('**/admin/tzgrotw251/**', timeout=180000)
        log(f'[✓] 登入成功！URL：{page.url}')
        return True
    except PlaywrightTimeout:
        log(f'[X] 等待逾時，目前 URL：{page.url}')
        return False

def clear_overlays(page, remove_modals=True):
    """
    清掉可能擋住按鈕點擊的 modal / 遮罩 / Intercom 客服訊息。

    Shopline 後台常跳系統公告/版本更新 modal（uib-modal-window / .modal.fade.in），
    覆蓋整頁讓按鈕點不到（Playwright: "element intercepts pointer events"）。

    Intercom 客服視窗也會不定期自動彈出訊息/公告卡片（例如 2026-09-29 那次，
    跳出 400x675 的 intercom-messenger-frame，剛好蓋住匯出按鈕，導致
    Locator.click 卡滿 30 秒逾時）。Intercom 的 class 是每次改版都會變的
    動態 hash（如 intercom-with-namespace-16hcfgl），沒辦法寫死比對，
    只有 "intercom" 這個字首是穩定的 —— 用字串包含比對抓所有相關元素，
    不管 Intercom 怎麼改版都擋得住。

    remove_modals=False：只隱藏 Intercom，不動 .modal / backdrop。
    匯出確認對話框本身就是 .modal.fade.in，在它已經開啟後再清 modal 會把
    對話框一起刪掉（2026-09-29 引入的 bug：匯出從未真正送出，之後每晚
    下載到的都是舊任務的檔案）。第二次點擊前務必傳 False。
    """
    return page.evaluate('''(removeModals) => {
        let n = 0;
        if (removeModals) {
            document.querySelectorAll('.modal.fade.in, .modal-backdrop, [uib-modal-window]').forEach(el => { el.remove(); n++; });
            document.body.classList.remove('modal-open');
            document.body.style.overflow = '';
        }
        document.querySelectorAll('body *').forEach(el => {
            const cls = (typeof el.className === 'string') ? el.className : '';
            if (/intercom/i.test(cls) || /intercom/i.test(el.id || '')) {
                const rect = el.getBoundingClientRect();
                if (rect.width > 0 && rect.height > 0) {
                    el.style.setProperty('display', 'none', 'important');
                    n++;
                }
            }
        });
        return n;
    }''', remove_modals)


def handle_2fa_page(page):
    """新分頁跳到 sso.shoplineapp.com 的 2FA 頁時，用 TZG_TOTP_SECRET 自動填。"""
    if not TOTP_SECRET:
        log('[X] .env 缺 TZG_TOTP_SECRET — 無法自動 2FA')
        return False
    if not HAS_PYOTP:
        log('[X] 缺 pyotp 套件 — 請執行：pip3 install pyotp')
        return False
    try:
        code = pyotp.TOTP(TOTP_SECRET).now()
        log(f'產生 TOTP：{code[:2]}****')
        OTP_SEL = (
            'input[type="text"], input[type="tel"], '
            'input[autocomplete="one-time-code"], '
            'input[placeholder*="驗證"], input[placeholder*="6位"]'
        )
        page.wait_for_selector(OTP_SEL, timeout=10000)
        otp = page.locator(OTP_SEL).first
        otp.fill('')
        otp.fill(code)
        page.wait_for_timeout(300)
        page.locator('button[type="submit"], input[type="submit"]').first.click()
        log('已送出 TOTP')
        page.wait_for_url('**/jobs/**/download**', timeout=30000)
        log(f'2FA 通過，到達：{page.url[:80]}')
        return True
    except Exception as e:
        log(f'[X] 2FA 流程失敗：{e}')
        return False


# S3 URL 放在頁面 JS 陣列裡（雙引號）；截止符只用引號 / 空白 / 角括號 / 方括號，
# & 不能當 delimiter 否則會把 X-Amz-* query 參數切掉。
_S3_RE = re.compile(r'"(https://[^"]*amazonaws[^"]*)"')


def download_via_new_tab(context, dl_link, save_path, source_page=None):
    """
    Shopline 2025+ 下載流程實情：
    /admin/.../jobs/<id>/download 頁面的 HTML 內嵌一個 S3 URL 陣列
    （window.onload 時 window.open() 各個 URL 觸發下載）。

    我們**不走** window.open 那條路（在 Playwright 各種擋、context download 事件
    也不一定會 fire）。直接：
      1. 開新分頁到 /jobs/<id>/download
      2. 若被踢到 sso 2FA → 用 TOTP 過關
      3. 從最終那頁 HTML regex 抽出 S3 URL
      4. 用 context.request.get() 抓下來（S3 signed URL 本身不需要 cookies）
    """
    # 拿 dl_link 的 href；若沒有就 fallback 走 click → expect_page
    try:
        href = dl_link.get_attribute('href')
    except Exception:
        href = None

    page = None
    try:
        if href:
            target = href if href.startswith('http') else f'https://admin.shoplineapp.com{href}'
            page = context.new_page()
            log(f'開新分頁下載頁：{target[:80]}')
            page.goto(target, wait_until='load', timeout=30000)
        else:
            # href 拿不到值時走點擊 fallback —— 這其實是常見路徑
            # （Shopline 的下載連結常常沒有 href 屬性），Intercom 訊息卡片
            # 隨時可能剛好蓋在按鈕上，點擊前先清一次遮罩。
            if source_page is not None:
                removed = clear_overlays(source_page)
                if removed:
                    log(f'（下載前）清掉 {removed} 個遮罩元素（modal/Intercom）')
            try:
                with context.expect_page(timeout=15000) as new_page_info:
                    dl_link.click()
                page = new_page_info.value
                page.wait_for_load_state('load', timeout=15000)
            except PlaywrightTimeout:
                log('[X] 點下載後沒有新分頁')
                return None
            log(f'新分頁：{page.url[:80]}')

        # 若被踢去 2FA → 自動過
        if 'two_factor' in page.url or 'sso.' in page.url:
            if not handle_2fa_page(page):
                return None
            # handle_2fa_page 內部已經等到 /download，這裡再多等 DOM
            try:
                page.wait_for_load_state('load', timeout=15000)
            except Exception:
                pass

        # 抽出 S3 URL（在 <script> 的字串陣列裡）
        html = page.content()
        m = _S3_RE.search(html)
        if not m:
            log('[X] /download 頁面找不到 S3 URL')
            page.screenshot(path='debug_download_page.png')
            return None
        s3_url = m.group(1)
        # Shopline 在 <script> 陣列裡把 & 編成 &、也可能有 &amp;、還有 \x2f 等 JS escape
        s3_url = (
            s3_url
            .replace('\\u0026', '&')
            .replace('\\u003d', '=')
            .replace('&amp;', '&')
        )
        log(f'S3 URL（全長 {len(s3_url)}）: {s3_url[:120]}...')

        # 直接抓（S3 signed URL 已含權限資訊）
        resp = context.request.get(s3_url, timeout=60000)
        if resp.status != 200:
            log(f'[X] S3 回應 {resp.status}')
            return None
        body = resp.body()
        if not body or len(body) < 1000:
            log(f'[X] 下載內容太小（{len(body)} bytes），可能不是實際檔案')
            return None
        with open(save_path, 'wb') as f:
            f.write(body)
        log(f'[✓] 下載完成：{save_path}（{len(body):,} bytes）')
        return str(save_path)
    finally:
        try:
            if page:
                page.close()
        except Exception:
            pass


def validate_downloaded_range(path, month_start, month_end):
    """
    匯出是依「訂單日期」篩選，正確的檔案不可能含範圍外的訂單。
    若檔案內有早於 start 或晚於 end 的訂單 → 一定是下載到別的任務的舊檔。
    month_start / month_end 格式：YYYY/MM/DD。回傳 (ok, 說明)。
    """
    import pandas as pd
    try:
        try:
            df = pd.read_excel(path, usecols=['訂單日期'])
        except Exception:
            df = pd.read_excel(path, usecols=['訂單日期'], engine='calamine')
    except Exception as e:
        return False, f'無法讀取檔案：{e}'
    d = pd.to_datetime(df['訂單日期'], errors='coerce').dropna()
    if len(d) == 0:
        return True, '檔案無訂單（範圍內可能真的沒單），無法驗證日期'
    s = datetime.strptime(month_start, '%Y/%m/%d')
    e = datetime.strptime(month_end, '%Y/%m/%d') + timedelta(days=1)
    dmin, dmax = d.min().to_pydatetime(), d.max().to_pydatetime()
    detail = f'要求 {month_start}~{month_end}，檔內訂單 {dmin:%Y-%m-%d %H:%M} ~ {dmax:%Y-%m-%d %H:%M}（{len(d)} 列）'
    if dmin < s or dmax >= e:
        return False, detail
    return True, detail


def parse_date_range():
    """從命令列參數決定要下載的日期範圍（回傳 YYYY/MM/DD 格式）"""
    p = argparse.ArgumentParser(description='Shopline 訂單報表下載')
    p.add_argument('--month', type=str, metavar='YYYY-MM',
                   help='整個月份（例：2026-03）')
    p.add_argument('--start', type=str, metavar='YYYY-MM-DD', help='起始日期')
    p.add_argument('--end',   type=str, metavar='YYYY-MM-DD', help='結束日期')
    args = p.parse_args()

    if args.month:
        try:
            dt = datetime.strptime(args.month, '%Y-%m')
        except ValueError:
            print(f'[X] 月份格式錯誤：{args.month}（應為 YYYY-MM）')
            sys.exit(1)
        last_day = _cal.monthrange(dt.year, dt.month)[1]
        return (datetime(dt.year, dt.month, 1).strftime('%Y/%m/%d'),
                datetime(dt.year, dt.month, last_day).strftime('%Y/%m/%d'))
    if args.start and args.end:
        try:
            s = datetime.strptime(args.start, '%Y-%m-%d')
            e = datetime.strptime(args.end,   '%Y-%m-%d')
        except ValueError:
            print(f'[X] 日期格式錯誤（應為 YYYY-MM-DD）')
            sys.exit(1)
        return s.strftime('%Y/%m/%d'), e.strftime('%Y/%m/%d')

    # 預設：當月 1 號 ~ 今天
    today = datetime.now()
    return (today.replace(day=1).strftime('%Y/%m/%d'),
            today.strftime('%Y/%m/%d'))


def run(month_start=None, month_end=None):
    DATA_DIR.mkdir(exist_ok=True)

    # 若沒傳入日期，預設用本月 1 號 ~ 今天
    today = datetime.now()
    if month_start is None:
        month_start = today.replace(day=1).strftime('%Y/%m/%d')
    if month_end is None:
        month_end = today.strftime('%Y/%m/%d')
    log(f'匯出範圍：{month_start} ~ {month_end}')

    with sync_playwright() as p:
        # --disable-popup-blocking：Shopline 下載頁用 window.open() 觸發真下載，
        # 沒關掉會被擋 → 收不到 download 事件。
        browser = p.chromium.launch(
            headless=HEADLESS,
            slow_mo=100 if not HEADLESS else 0,
            args=['--disable-popup-blocking'],
        )

        # ── 載入或建立 Session ────────────────────────────────
        if SESSION_FILE.exists():
            log(f'載入已儲存的 Session：{SESSION_FILE}')
            storage = json.loads(SESSION_FILE.read_text(encoding='utf-8'))
            context = browser.new_context(storage_state=storage, accept_downloads=True)
        else:
            log('沒有 Session，將手動登入')
            context = browser.new_context(accept_downloads=True)

        page = context.new_page()

        # ── 1. 確認登入狀態 ───────────────────────────────────
        log('確認登入狀態...')
        page.goto(REPORT_URL, wait_until='load', timeout=30000)

        # 如果跳到 SSO 頁，代表 Session 過期或不存在
        if 'sso' in page.url or not is_logged_in(page):
            log('Session 已過期或不存在，需要重新登入')
            # 背景模式又沒有 TOTP 金鑰 → 沒人能輸驗證碼，直接回報 3，
            # 讓主流程.sh 改用「看得見的瀏覽器」重跑、跳出來讓人登入
            if HEADLESS and not (TOTP_SECRET and HAS_PYOTP):
                log('[X] 背景模式無法輸入 2FA 驗證碼，需要人工登入（exit 3）')
                browser.close()
                sys.exit(LOGIN_NEEDED_EXIT)
            if not manual_login(page):
                browser.close()
                sys.exit(LOGIN_NEEDED_EXIT if HEADLESS else 1)

            # 儲存新 Session
            storage = context.storage_state()
            SESSION_FILE.write_text(json.dumps(storage), encoding='utf-8')
            log(f'[✓] Session 已儲存：{SESSION_FILE}（下次免登入）')

            # 重新前往報表頁
            page.goto(REPORT_URL, wait_until='load', timeout=30000)
        else:
            log('Session 有效，直接進入報表頁')

        # ── 2. 前往報表匯出頁 ────────────────────────────────
        log('前往報表匯出頁...')
        page.goto(REPORT_URL, wait_until='load', timeout=30000)

        # 等待匯出區塊載入
        try:
            page.wait_for_selector('.export-row', timeout=15000)
            log('匯出區塊已載入')
        except PlaywrightTimeout:
            log('[X] 找不到 .export-row，截圖：debug_report.png')
            page.screenshot(path='debug_report.png')
            browser.close()
            sys.exit(1)

        # ── 3. 設定日期範圍 ──────────────────────────────────
        log(f'設定日期：{month_start} ~ {month_end}')

        # Shopline 日期輸入框（報表頁有 start/end date）
        DATE_SEL = 'input[ng-model*="date"], input[placeholder*="yyyy"], input[type="date"]'
        date_inputs = page.locator(DATE_SEL)
        n_dates = date_inputs.count()
        log(f'找到 {n_dates} 個日期輸入框')

        # 先記錄 ng-model 屬性供除錯
        info = page.evaluate(f'''() => {{
            const els = document.querySelectorAll('{DATE_SEL}');
            return Array.from(els).map(el => ({{
                ngModel: el.getAttribute('ng-model'),
                type: el.type,
                placeholder: el.placeholder,
                value: el.value
            }}));
        }}''')
        log(f'日期框詳情：{info}')

        if n_dates >= 2:
            # ── 方法 A：Angular $setViewValue（最正確的 AngularJS 方式）──
            ng_result = page.evaluate(f'''() => {{
                const inputs = document.querySelectorAll('{DATE_SEL}');
                const log = [];
                function setNgInput(el, val) {{
                    try {{
                        const ctrl  = angular.element(el).controller('ngModel');
                        const scope = angular.element(el).scope();
                        if (ctrl && scope) {{
                            scope.$apply(function() {{
                                ctrl.$setViewValue(val);
                                ctrl.$render();
                            }});
                            log.push('ok:' + (el.getAttribute('ng-model') || el.name || '?'));
                            return;
                        }}
                    }} catch(e) {{ log.push('ngErr:' + e.message.slice(0, 50)); }}
                    // fallback：直接設值 + 事件
                    el.value = val;
                    ['input','change','blur'].forEach(t =>
                        el.dispatchEvent(new Event(t, {{bubbles: true}}))
                    );
                    log.push('fallback:' + (el.getAttribute('ng-model') || '?'));
                }}
                if (inputs[0]) setNgInput(inputs[0], '{month_start}');
                if (inputs[1]) setNgInput(inputs[1], '{month_end}');
                return {{
                    log:    log,
                    values: Array.from(inputs).slice(0, 2).map(el => el.value)
                }};
            }}''')
            log(f'Angular 設定結果：{ng_result}')
            page.wait_for_timeout(600)

            # ── 驗證最終值 ──
            final = page.evaluate(f'''() => {{
                const els = document.querySelectorAll('{DATE_SEL}');
                return Array.from(els).slice(0, 2).map(el => el.value);
            }}''')
            log(f'驗證最終日期值：{final}')
            page.wait_for_timeout(400)
        else:
            log('[!] 找不到日期輸入框，使用頁面預設日期範圍')

        JOBS_URL = f'https://admin.shoplineapp.com/admin/{SHOP_ID}/jobs'

        # ── 4. 點擊匯出，同時攔截 API 回應 ──────────────────────
        log('尋找匯出按鈕...')
        export_btn = page.locator('a.export-item').first
        if export_btn.count() == 0:
            log('[X] 找不到匯出按鈕，截圖：debug_no_btn.png')
            page.screenshot(path='debug_no_btn.png')
            browser.close()
            sys.exit(1)

        timestamp  = datetime.now().strftime('%Y%m%d_%H%M%S')
        start_safe = month_start.replace('/', '')   # 2026/04/01 → 20260401
        end_safe   = month_end.replace('/', '')
        filename   = f'shopline_{start_safe}_to_{end_safe}_{timestamp}.xlsx'
        save_path = DATA_DIR / filename

        # 提前清一次遮罩/Intercom；點對話框確認按鈕之前會再清一次。
        removed = clear_overlays(page)
        if removed:
            log(f'清掉 {removed} 個遮罩元素（modal/Intercom）')

        # ── 第一次點擊：打開選擇欄位對話框 ──
        log('第一次點擊匯出...')
        export_btn.click()
        page.wait_for_timeout(2000)

        # 截圖確認對話框內容（第一次）
        page.screenshot(path='debug_export_modal.png')
        log('截圖：debug_export_modal.png（對話框）')

        # ── 第二次點擊：對話框底部的藍色「匯出」確認按鈕 ──
        # 對話框結構：標題「匯出訂單報表」，底部有「取消」和藍色「匯出」
        log('等待對話框出現...')
        try:
            # 等對話框標題出現
            page.wait_for_selector(
                'text=匯出訂單報表, text=匯出訂單',
                timeout=8000
            )
            log('對話框已出現')
        except PlaywrightTimeout:
            log('[!] 未偵測到對話框標題，繼續嘗試...')

        page.wait_for_timeout(1000)

        # 對話框底部的藍色確認「匯出」按鈕
        # 截圖顯示按鈕在底部右側，class 應含 btn-primary
        confirm_btn = page.locator(
            'button.btn-primary:has-text("匯出"), '
            'a.btn-primary:has-text("匯出"), '
            'button.btn.btn-primary'
        ).last  # 用 .last 取底部最後一個，避免點到背景的按鈕

        if confirm_btn.count() > 0:
            log('找到對話框確認按鈕，第二次點擊匯出...')
            # 只隱藏 Intercom（訊息卡片可能在等待期間才彈出）。
            # 絕對不能移除 .modal —— 匯出確認對話框本身就是 .modal。
            removed2 = clear_overlays(page, remove_modals=False)
            if removed2:
                log(f'隱藏 {removed2} 個 Intercom 元素')
            page.wait_for_timeout(500)
            # 記下送出時間：之後只認「這個時間點之後建立」的匯出任務
            submit_dt = datetime.now()
            # 用 JS .click() 觸發 AngularJS ng-click 事件
            clicked = page.evaluate('''() => {
                const btn = document.querySelector(
                    'button.btn-primary[ng-click="export()"], '  +
                    'button.btn-primary.ng-binding'
                );
                if (!btn) return false;
                btn.click();
                return true;
            }''')
            if not clicked:
                log('[X] 確認按鈕不存在，匯出沒有送出，截圖：debug_modal_btn.png')
                page.screenshot(path='debug_modal_btn.png')
                browser.close()
                sys.exit(1)
            log('已送出第二次點擊（JS click）')
        else:
            log('[!] 找不到藍色確認按鈕，截圖：debug_modal_btn.png')
            page.screenshot(path='debug_modal_btn.png')
            browser.close()
            sys.exit(1)

        log('已送出匯出請求，等待 Shopline 伺服器處理（約 1 分鐘）...')

        # ── 5. 輪詢 /jobs 頁等待下載連結出現 ─────────────────────
        # Shopline 需要約 1 分鐘才能生成檔案，先等 60 秒再開始檢查
        page.wait_for_timeout(60000)
        log('開始輪詢下載連結...')

        def find_my_job_download(page):
            """
            在 jobs 表格中找「本次送出之後建立、且已執行完成」的那一列，回傳該列的下載元素。
            不能抓「頁面第一個下載」：新任務還沒完成時，第一個下載屬於舊任務，
            會悄悄下載到舊檔案（資料停滯卻不報錯）。
            回傳 (locator 或 None, 說明文字)
            """
            rows = page.evaluate("""() => Array.from(document.querySelectorAll('table tbody tr')).map(tr =>
                Array.from(tr.children).map(td => td.innerText.replace(/\\s+/g, ' ').trim()))""")
            cutoff = submit_dt.replace(second=0, microsecond=0) - timedelta(minutes=1)
            found_pending = False
            for idx, cells in enumerate(rows):
                if len(cells) < 4:
                    continue
                status, exec_txt = cells[2], cells[3]
                try:
                    exec_dt = datetime.strptime(exec_txt, '%Y-%m-%d %I:%M%p')
                except ValueError:
                    continue
                if exec_dt < cutoff:
                    continue   # 舊任務（本次送出之前）
                if '執行完成' in status:
                    loc = page.locator('table tbody tr').nth(idx).get_by_text('下載', exact=True).first
                    return loc, f'第 {idx + 1} 列 {exec_txt} {status}'
                found_pending = True
            if found_pending:
                return None, '本次任務已建立，尚未執行完成'
            return None, 'jobs 列表找不到本次送出的任務'

        # 最多再等 3 分鐘（每 15 秒一次）
        for i in range(12):
            try:
                page.goto(JOBS_URL, wait_until='load', timeout=30000)
                # 等 Angular 渲染完成（等 table 或 job row 出現）
                try:
                    page.wait_for_selector('table tr, .job-row', timeout=8000)
                except PlaywrightTimeout:
                    pass
                page.wait_for_timeout(2000)

                # 截圖供第一次確認（只截一次）
                if i == 0:
                    page.screenshot(path='debug_jobs_page.png', full_page=True)
                    log('截圖：debug_jobs_page.png')

                dl_link, why = find_my_job_download(page)

                if dl_link is not None:
                    log(f'[✓] 準備下載：{why}')
                    # 2025 起 Shopline 改成：點下載 → 新分頁 → 2FA → 取 S3 URL 下載
                    result_path = download_via_new_tab(context, dl_link, save_path, source_page=page)
                    if result_path:
                        ok, detail = validate_downloaded_range(result_path, month_start, month_end)
                        if not ok:
                            log(f'[X] 下載的檔案日期範圍與要求不符，視為抓錯任務：{detail}')
                            try:
                                Path(result_path).unlink()
                            except OSError:
                                pass
                            browser.close()
                            sys.exit(1)
                        log(f'[✓] 檔案驗證通過：{detail}')
                        browser.close()
                        return result_path
                    log('[!] 新分頁流程失敗，繼續下一輪重試...')
                else:
                    log(f'[wait] {why}')

                elapsed = 60 + (i + 1) * 15
                log(f'[{i+1}/12] 尚未就緒，繼續等待... (共 {elapsed} 秒)')
                page.wait_for_timeout(12000)

            except Exception as e:
                log(f'[!] 輪詢時出錯：{e}，繼續重試...')
                page.wait_for_timeout(15000)

        log('[X] 等待超時（4分鐘），截圖：debug_jobs_timeout.png')
        page.screenshot(path='debug_jobs_timeout.png', full_page=True)
        browser.close()
        sys.exit(1)

# ─────────────────────────────────────────
if __name__ == '__main__':
    print('=' * 60)
    print(' Shopline 自動下載 v3.1')
    print('=' * 60)
    start, end = parse_date_range()
    try:
        path = run(start, end)
        print(f'\n[✅ 成功] 檔案已存至：{path}')
        sys.exit(0)
    except SystemExit:
        raise
    except Exception as e:
        print(f'\n[❌ 失敗] {e}')
        import traceback; traceback.print_exc()
        sys.exit(1)
