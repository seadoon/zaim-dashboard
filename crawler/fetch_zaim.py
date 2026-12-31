#!/usr/bin/env python3
"""
Zaim データ取得スクリプト

pyzaim (1.x) を使って Zaim から収支データを取得し、SQLite に保存する。
ログイン部分は WebDriverWait で独自実装し、ページ変更に対応する。

pyzaim 1.x のトランザクションフィールド:
  id, date (datetime.date), type (payment/income/transfer),
  genre (カテゴリ名), account (口座名), amount (int),
  place (店舗名), name (品目名), comment

環境変数:
  ZAIM_ID        - Zaim ログイン ID（メールアドレス）
  ZAIM_PASSWORD  - Zaim パスワード
  DB_PATH        - SQLite DB ファイルパス (省略時: data/zaim.db)
  FETCH_MONTHS   - 取得する月数 (省略時: 3)
"""

import os
import sys
import sqlite3
import logging
import time
from datetime import date, datetime

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger(__name__)


def get_db_path() -> str:
    if path := os.environ.get("DB_PATH"):
        return path
    script_dir = os.path.dirname(os.path.abspath(__file__))
    root_dir = os.path.dirname(script_dir)
    data_dir = os.path.join(root_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, "zaim.db")


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS transactions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            zaim_id     INTEGER NOT NULL UNIQUE,
            date        TEXT NOT NULL,
            type        TEXT NOT NULL,
            category    TEXT,
            genre       TEXT,
            amount      INTEGER NOT NULL,
            place       TEXT,
            name        TEXT,
            comment     TEXT,
            from_account TEXT,
            to_account  TEXT,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS transactions_date_idx     ON transactions (date);
        CREATE INDEX IF NOT EXISTS transactions_type_idx     ON transactions (type);
        CREATE INDEX IF NOT EXISTS transactions_category_idx ON transactions (category);

        CREATE TABLE IF NOT EXISTS zaim_account_balances (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            account_name TEXT NOT NULL,
            balance      INTEGER NOT NULL,
            updated_at   TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS zaim_daily_bank_totals (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            date       TEXT NOT NULL UNIQUE,
            total      INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS zaim_daily_bank_totals_date_idx ON zaim_daily_bank_totals (date);
    """)
    conn.commit()
    # count カラムが存在しない古いDBに追加
    try:
        conn.execute("ALTER TABLE transactions ADD COLUMN count TEXT NOT NULL DEFAULT '集計に含む'")
        conn.commit()
    except Exception:
        pass


def scrape_account_balances(driver) -> list[dict]:
    """Zaim の /home ページから口座残高を取得する。

    1. window.assets でカテゴリ別合計（銀行・電子マネー・ポイント）を取得
    2. .home-balance セクションの div.name / div.value ペアで個別口座を取得
    銀行口座のみ個別保存し、その他カテゴリは window.assets の合計を使う。
    """
    import json
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    accounts = []
    try:
        wait = WebDriverWait(driver, 20)

        # money ページ経由でセッションを確立してから home へ
        driver.get("https://zaim.net/money")
        wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))
        time.sleep(3)

        driver.get("https://zaim.net/home")
        wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))
        time.sleep(7)

        # window.assets: [{name, amount, y}, ...] — カテゴリ別残高
        assets_raw = driver.execute_script(
            "return typeof window.assets!=='undefined' ? JSON.stringify(window.assets) : null;"
        )
        if not assets_raw:
            log.warning("window.assets が未定義 — ログイン済みか確認してください")
            return accounts

        asset_categories = json.loads(assets_raw)
        log.info("window.assets: %s", assets_raw)

        # window.Accounts (完全口座名付き) と .home-balance の value div を結合
        pair_data = driver.execute_script(
            "var sec=document.querySelector('.home-balance')||"
            " document.querySelector('[class*=\"home-balance\"]');"
            " var vals=[];"
            " if(sec){"
            "   sec.querySelectorAll('div[class^=\"value\"]').forEach(function(el){"
            "     vals.push({text:(el.textContent||'').trim(),"
            "                cls:el.getAttribute('class')||''});"
            "   });"
            " }"
            " var accs=typeof window.Accounts!=='undefined'?window.Accounts:[];"
            " return {accounts:accs,values:vals};"
        )
        accs = pair_data.get("accounts", [])
        vals = pair_data.get("values", [])
        log.info("口座数: %d  value数: %d", len(accs), len(vals))
        # window.Accounts の構造を確認するためのデバッグログ
        if accs:
            log.info("Accounts[0] keys: %s", list(accs[0].keys()))
            log.info("Accounts sample: %s", json.dumps(accs[:5], ensure_ascii=False))
        pairs = [
            {"name": a.get("name", ""), "text": v.get("text", ""), "cls": v.get("cls", ""),
             "acc": a}
            for a, v in zip(accs, vals)
        ]

        # yen テキスト ("¥1,234" や "¥-567") を整数に変換
        def parse_yen(text: str) -> int | None:
            if not text or text == "-":
                return None
            cleaned = text.replace("¥", "").replace(",", "").replace(" ", "")
            try:
                return int(cleaned)
            except ValueError:
                return None

        # 銀行口座 (value plus = 正の残高) のみ個別保存
        # カード口座 (value minus = 未払い残高) も個別保存
        bank_accounts: list[dict] = []
        card_accounts: list[dict] = []
        for p in pairs:
            cls = p.get("cls", "")
            name = p.get("name", "")
            amount = parse_yen(p["text"])
            if not name or amount is None:
                continue
            if "plus" in cls and amount > 0:
                bank_accounts.append({"account_name": name, "balance": amount, "category": "銀行"})
                log.info("  銀行: %s → %d", name, amount)
            elif "minus" in cls:
                card_accounts.append({"account_name": name, "balance": amount, "category": "カード"})
                log.info("  カード: %s → %d", name, amount)

        # window.assets の 銀行 合計と突合確認
        asset_bank_total = next(
            (int(a.get("amount", 0)) for a in asset_categories if a.get("name") == "銀行"), 0
        )
        scraped_bank_total = sum(a["balance"] for a in bank_accounts)
        log.info("assets.銀行合計=%d  スクレイプ合計=%d", asset_bank_total, scraped_bank_total)

        # 銀行: 個別口座が取れた場合はそれを使い、それ以外はカテゴリ合計
        if bank_accounts:
            accounts.extend(bank_accounts)
        else:
            log.warning("個別口座取得失敗 — window.assets の銀行合計でフォールバック")
            if asset_bank_total > 0:
                accounts.append({"account_name": "銀行", "balance": asset_bank_total, "category": "銀行"})

        # カード: DOM上で個別口座が取れた場合はそれを使い、それ以外は window.assets のカード合計
        card_cat_total = next(
            (int(a.get("amount", 0)) for a in asset_categories if a.get("name") == "カード"), None
        )
        if card_accounts:
            accounts.extend(card_accounts)
            log.info("カード個別口座: %d 件", len(card_accounts))
        elif card_cat_total is not None:
            accounts.append({"account_name": "カード", "balance": card_cat_total, "category": "カード"})

        # 銀行・カード以外のカテゴリを window.assets から保存
        for cat in asset_categories:
            name = cat.get("name", "")
            if name in ("銀行", "カード"):
                continue
            amount = int(cat.get("amount", 0))
            accounts.append({"account_name": name, "balance": amount, "category": name})

    except Exception as exc:
        import traceback
        log.error("口座残高スクレイピング失敗: %s\n%s", exc, traceback.format_exc())

    return accounts


def upsert_account_balances(conn: sqlite3.Connection, accounts: list[dict]) -> int:
    """zaim_account_balances テーブルを全件置き換え。日次合計も zaim_daily_bank_totals に記録。"""
    if not accounts:
        return 0
    now = datetime.now().isoformat()
    today = date.today().isoformat()

    # category列が無い既存DBに対応（マイグレーション）
    try:
        conn.execute("ALTER TABLE zaim_account_balances ADD COLUMN category TEXT")
    except Exception:
        pass

    conn.execute("DELETE FROM zaim_account_balances")
    sql = "INSERT INTO zaim_account_balances (account_name, balance, category, updated_at) VALUES (?, ?, ?, ?)"
    for a in accounts:
        conn.execute(sql, (a["account_name"], a["balance"], a.get("category"), now))

    # zaim_daily_bank_totals: 銀行カテゴリのみ合計
    total = sum(a["balance"] for a in accounts if a.get("category") == "銀行")
    conn.execute(
        """
        INSERT INTO zaim_daily_bank_totals (date, total, created_at, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(date) DO UPDATE SET total = excluded.total, updated_at = excluded.updated_at
        """,
        (today, total, now, now),
    )
    conn.commit()
    log.info("zaim_daily_bank_totals: %s → %d", today, total)
    return len(accounts)


def upsert_transactions(conn: sqlite3.Connection, records: list[dict]) -> int:
    now = datetime.now().isoformat()
    sql = """
        INSERT INTO transactions
            (zaim_id, date, type, category, genre, amount,
             place, name, comment, from_account, to_account, count, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(zaim_id) DO UPDATE SET
            date         = excluded.date,
            type         = excluded.type,
            category     = excluded.category,
            genre        = excluded.genre,
            amount       = excluded.amount,
            place        = excluded.place,
            name         = excluded.name,
            comment      = excluded.comment,
            from_account = excluded.from_account,
            to_account   = excluded.to_account,
            count        = excluded.count,
            updated_at   = excluded.updated_at
    """
    count = 0
    for r in records:
        raw_date = r.get("date")
        if hasattr(raw_date, "strftime"):
            record_date = raw_date.strftime("%Y-%m-%d")
        else:
            record_date = str(raw_date)[:10]

        tx_type = r.get("type", "")

        # pyzaim 1.x: genre = カテゴリ名, account = 口座名
        genre = r.get("genre") or None
        account = r.get("account") or None

        from_account = account if tx_type in ("payment", "transfer") else None
        to_account = account if tx_type == "income" else None

        count_flag = r.get("count") or "集計に含む"
        conn.execute(sql, (
            r["id"],
            record_date,
            tx_type,
            genre,   # category カラムにも genre を格納
            genre,   # genre カラム
            int(r.get("amount", 0)),
            r.get("place") or None,
            r.get("name") or None,
            r.get("comment") or None,
            from_account,
            to_account,
            count_flag,
            now,
            now,
        ))
        count += 1
    conn.commit()
    return count


def _dump_page_debug(driver, year: int, month: int) -> None:
    """失敗時に現在のページのURL・クラス名・HTMLをログ出力する。"""
    import re
    try:
        log.error("[DEBUG] 現在URL: %s", driver.current_url)
        # JSレンダリングをさらに待つ
        time.sleep(3)
        html = driver.page_source
        # すべてのクラス名を抽出
        all_classes = re.findall(r'class="([^"]+)"', html)
        unique = sorted({
            cls
            for group in all_classes
            for cls in group.split()
        })
        log.error("[DEBUG] 全クラス名 (%d種): %s", len(unique), unique[:80])
        log.error("[DEBUG] ページソース (先頭8000文字):\n%s", html[:8000])
    except Exception as e:
        log.error("[DEBUG] デバッグ情報取得失敗: %s", e)


def get_months_to_fetch() -> list[tuple[int, int]]:
    fetch_months = int(os.environ.get("FETCH_MONTHS", "3"))
    today = date.today()
    months = []
    y, m = today.year, today.month
    for _ in range(fetch_months):
        months.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    return months


def get_chromedriver_path() -> str:
    """webdriver-manager で ChromeDriver パスを取得する。"""
    from webdriver_manager.chrome import ChromeDriverManager
    return ChromeDriverManager().install()


def create_crawler(zaim_id: str, zaim_password: str, driver_path: str, headless: bool = True):
    """
    pyzaim の ZaimCrawler インスタンスを生成する。
    zaim.net から始めてリダイレクト先でログインし、
    zaim.net に戻るまで待機してセッションを確立する。
    """
    from selenium.webdriver import Chrome
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC
    from pyzaim import ZaimCrawler

    options = Options()
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1280,900")
    options.add_argument("--lang=ja-JP")
    options.add_argument(
        "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    if headless:
        options.add_argument("--headless=new")

    service = Service(driver_path)
    driver = Chrome(service=service, options=options)

    try:
        # zaim.net/money から開始 → 未ログイン時は id.kufu.jp へリダイレクトされる
        log.info("zaim.net にアクセス中...")
        driver.get("https://zaim.net/money")

        wait = WebDriverWait(driver, 30)

        # ログインページ (id.kufu.jp) の input が現れるまで待機
        wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "input")))
        log.info("ログインページ URL: %s", driver.current_url)

        # メールフィールドを複数のセレクターで即時チェック
        email_selectors = [
            (By.ID, "email_or_id"),
            (By.NAME, "email_or_id"),
            (By.CSS_SELECTOR, "input.kufu-input:not([type='password'])"),
            (By.CSS_SELECTOR, "input[type='email']"),
            (By.CSS_SELECTOR, "input[autocomplete='email']"),
            (By.XPATH, "//input[not(@type='password') and not(@type='hidden')]"),
        ]

        email_field = None
        for by, selector in email_selectors:
            try:
                email_field = driver.find_element(by, selector)
                log.info("メールフィールド発見: %s=%s", by, selector)
                break
            except Exception:
                continue

        if email_field is None:
            driver.save_screenshot("/tmp/zaim-login-debug.png")
            log.error("ページソース (先頭2000文字):\n%s", driver.page_source[:2000])
            raise RuntimeError("Zaim ログインページのメールフィールドが見つかりません")

        email_field.clear()
        email_field.send_keys(zaim_id)

        def find_password_field():
            for by, selector in [
                (By.ID, "password"),
                (By.NAME, "password"),
                (By.CSS_SELECTOR, "input[type='password']"),
            ]:
                try:
                    field = driver.find_element(by, selector)
                    if field.is_displayed():
                        log.info("パスワードフィールド発見: %s=%s", by, selector)
                        return field
                except Exception:
                    continue
            return None

        def click_submit():
            for by, selector in [
                (By.CSS_SELECTOR, "button[type='submit']"),
                (By.CSS_SELECTOR, "input[type='submit']"),
                (By.XPATH, "//button[contains(.,'ログイン') or contains(.,'次へ') or contains(.,'続ける')]"),
            ]:
                try:
                    btn = driver.find_element(by, selector)
                    if btn.is_displayed() and btn.is_enabled():
                        btn.click()
                        log.info("送信ボタン押下: %s=%s", by, selector)
                        return True
                except Exception:
                    continue
            return False

        # パスワードフィールド（2段階ログインの場合はメール送信後に現れる）
        password_field = find_password_field()
        if password_field is None:
            log.info("パスワード欄が無いため2段階ログインとしてメールを送信")
            if not click_submit():
                email_field.send_keys(Keys.ENTER)
            try:
                WebDriverWait(driver, 20).until(lambda d: find_password_field() is not None)
            except Exception:
                pass
            password_field = find_password_field()

        if password_field is None:
            driver.save_screenshot("/tmp/zaim-login-debug.png")
            log.error("現在URL: %s", driver.current_url)
            log.error("ページソース (先頭2000文字):\n%s", driver.page_source[:2000])
            raise RuntimeError("Zaim ログインページのパスワードフィールドが見つかりません")

        password_field.clear()
        password_field.send_keys(zaim_password)
        if not click_submit():
            password_field.send_keys(Keys.ENTER)

        # ログイン後に zaim.net に戻るまで待機（id.kufu.jp → zaim.net のリダイレクト完了）
        try:
            WebDriverWait(driver, 60).until(
                lambda d: "zaim.net" in d.current_url and "id." not in d.current_url
            )
        except Exception:
            driver.save_screenshot("/tmp/zaim-login-debug.png")
            log.error("ログイン後リダイレクト待ちタイムアウト。現在URL: %s", driver.current_url)
            log.error("ページソース (先頭3000文字):\n%s", driver.page_source[:3000])
            raise
        log.info("ログイン完了 (URL: %s)", driver.current_url)

    except Exception:
        log.error("ログイン失敗。現在 URL: %s", driver.current_url)
        driver.quit()
        raise

    # pyzaim の ZaimCrawler インスタンスを手動構築（ログインは上で完了済み）
    crawler = ZaimCrawler.__new__(ZaimCrawler)
    crawler.driver = driver
    crawler.data = []
    crawler.current = 0
    return crawler


def main() -> None:
    zaim_id = os.environ.get("ZAIM_ID")
    zaim_password = os.environ.get("ZAIM_PASSWORD")

    if not zaim_id or not zaim_password:
        log.error("ZAIM_ID と ZAIM_PASSWORD を環境変数に設定してください")
        sys.exit(1)

    db_path = get_db_path()
    log.info(f"DB: {db_path}")

    months = get_months_to_fetch()
    log.info(f"取得対象: {[f'{y}/{m:02d}' for y, m in months]}")

    log.info("ChromeDriver を準備中...")
    driver_path = get_chromedriver_path()
    log.info(f"ChromeDriver: {driver_path}")

    log.info("Zaim クローラーを初期化中...")
    try:
        crawler = create_crawler(zaim_id, zaim_password, driver_path, headless=True)
    except Exception as exc:
        log.warning("ログイン1回目失敗 (%s)。15秒待って再試行します", exc)
        time.sleep(15)
        crawler = create_crawler(zaim_id, zaim_password, driver_path, headless=True)

    conn = sqlite3.connect(db_path)
    init_db(conn)

    total = 0
    balance_count = 0
    try:
        for year, month in months:
            log.info(f"{year}/{month:02d} を取得中...")
            try:
                data = crawler.get_data(year, month)
                count = upsert_transactions(conn, data)
                log.info(f"  → {count} 件")
                total += count
            except Exception as exc:
                log.error(f"{year}/{month:02d} の取得に失敗しました: {exc}")
                _dump_page_debug(crawler.driver, year, month)

        log.info("口座残高を取得中...")
        accounts = scrape_account_balances(crawler.driver)
        balance_count = upsert_account_balances(conn, accounts)
        log.info(f"口座残高: {balance_count} 件を保存しました")
    finally:
        conn.close()
        try:
            crawler.close()
        except Exception:
            pass

    log.info(f"完了: トランザクション {total} 件、口座残高 {balance_count} 件を保存しました")


if __name__ == "__main__":
    main()
