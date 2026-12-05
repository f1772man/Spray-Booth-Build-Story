import os
import sys
import time
import json
import base64
import hashlib
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta

KST = timezone(timedelta(hours=9))

# Path to .env and state
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOCS_DIR = os.path.abspath(os.path.join(BASE_DIR, ".."))
ENV_PATH = os.path.join(DOCS_DIR, ".env")
LOCAL_ENV_PATH = os.path.join(BASE_DIR, ".env")
STATE_PATH = os.path.join(BASE_DIR, "cults_bot_state.json")

def load_env():
    env = {}
    for p in (ENV_PATH, LOCAL_ENV_PATH):
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            env[k.strip()] = v.strip()
            except Exception:
                pass
    return env

FILE_ENV = load_env()

# Read from OS environment first (for GitHub Actions secrets), fallback to .env file
API_KEY = os.environ.get("CULTS_API_KEY") or FILE_ENV.get("CULTS_API_KEY", "")
USERNAME = os.environ.get("CULTS_USERNAME") or FILE_ENV.get("CULTS_USERNAME", "EasyDesigns")
WEBHOOK_SALE = os.environ.get("DISCORD_WEBHOOK_SALE") or FILE_ENV.get("DISCORD_WEBHOOK_SALE", "")
WEBHOOK_REPORT = os.environ.get("DISCORD_WEBHOOK_REPORT") or FILE_ENV.get("DISCORD_WEBHOOK_REPORT", "")
WEBHOOK_MESSAGE = os.environ.get("DISCORD_WEBHOOK_MESSAGE") or FILE_ENV.get("DISCORD_WEBHOOK_MESSAGE", "")

def load_state():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"known_sales": [], "known_comments": [], "last_daily_report_date": "", "last_views": 0, "last_downloads": 0}

TRANSIENT_HTTP_CODES = {403, 429, 500, 502, 503, 504}

def normalize_state(state):
    normalized = dict(state)
    normalized["known_sales"] = sorted(set(normalized.get("known_sales", [])))
    normalized["known_comments"] = sorted(set(normalized.get("known_comments", [])))
    return normalized

def save_state(state):
    try:
        normalized = normalize_state(state)
        new_content = json.dumps(normalized, indent=2, ensure_ascii=False) + "\n"
        if os.path.exists(STATE_PATH):
            try:
                with open(STATE_PATH, "r", encoding="utf-8") as f:
                    if f.read() == new_content:
                        return
            except Exception:
                pass
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            f.write(new_content)
    except Exception as e:
        print("Warning: could not save state:", e)

def country_flag(code):
    if not code or len(code) != 2:
        return ""
    code = code.upper()
    try:
        return chr(ord(code[0]) + 127397) + chr(ord(code[1]) + 127397)
    except Exception:
        return ""

def query_cults(query, max_retries=3):
    auth_str = f"{USERNAME}:{API_KEY}"
    auth_b64 = base64.b64encode(auth_str.encode("utf-8")).decode("utf-8")

    req = urllib.request.Request(
        "https://cults3d.com/graphql",
        data=json.dumps({"query": query}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Basic {auth_b64}",
            "User-Agent": "EasyDesigns-Cults3D-Monitor/1.0"
        }
    )
    for attempt in range(1, max_retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")[:300]
            except Exception:
                pass
            print(f"Cults3D API attempt {attempt}/{max_retries} HTTP {e.code} error: {e.reason} | {err_body}")
            if e.code in TRANSIENT_HTTP_CODES and attempt < max_retries:
                time.sleep(2 * attempt)
            else:
                raise e
        except Exception as e:
            print(f"Cults3D API attempt {attempt}/{max_retries} failed: {type(e).__name__}: {e}")
            if attempt < max_retries:
                time.sleep(2 * attempt)
            else:
                raise e

def send_discord_webhook(webhook_url, payload):
    if not webhook_url:
        print("Webhook URL missing!")
        return False
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0"
        }
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status in (200, 204)
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8", errors="replace")
        print(f"Failed to send webhook: {e} | Discord Response: {error_body}")
        return False
    except Exception as e:
        print("Failed to send webhook:", e)
        return False

SALES_QUERY_FIELDS = """
        salesBatch(limit: 10) {
          total
          results {
            id
            createdAt
            orderCountry {
              name
              code
            }
            income {
              cents
              currency
            }
            buyer {
              nick
            }
            creation {
              name
              url
              illustrationImageUrl
              viewsCount
              downloadsCount
            }
          }
        }
"""

COMMENTS_QUERY_FIELDS = """
        commentsBatch(limit: 10) {
          total
          results {
            text
            publishedAt
            creator {
              nick
              url
            }
            commented {
              __typename
              ... on Creation {
                name
                url
              }
            }
          }
        }
"""

def _process_sales(sales, state, force_notify=False):
    known_sales = set(state.get("known_sales", []))
    new_sales_count = 0
    for s in sales:
        sale_id = s.get("id")
        if force_notify or (sale_id not in known_sales):
            c = s.get("creation") or {}
            b = s.get("buyer") or {}
            country = s.get("orderCountry") or {}
            income = s.get("income") or {}

            cents = income.get("cents", 0)
            currency = income.get("currency", "EUR")
            amount_str = f"€{cents / 100:.2f} {currency}"

            c_name = c.get("name", "DIY 3D Design")
            c_url = c.get("url", "https://cults3d.com")
            thumb = c.get("illustrationImageUrl", "")
            buyer_nick = b.get("nick", "Anonymous Maker")
            country_name = country.get("name", "Unknown")
            flag = country_flag(country.get("code", ""))

            created_at = s.get("createdAt", "")
            try:
                dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                dt_str = dt.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
            except Exception:
                dt_str = created_at

            embed = {
                "title": "🎉 [NEW SALE] 새로운 주문이 접수되었습니다!",
                "description": f"**[{c_name}]({c_url})**\nCults3D에서 새로운 해외 주문이 성사되었습니다.",
                "color": 0x10B981, # Emerald Green
                "fields": [
                    {"name": "👤 구매 고객", "value": f"`{buyer_nick}`", "inline": True},
                    {"name": "🌍 구매 국가", "value": f"{flag} {country_name}", "inline": True},
                    {"name": "💰 정산 수익", "value": f"**{amount_str}** (순수익)", "inline": True},
                    {"name": "📦 제품 바로가기", "value": f"[Cults3D 제품 페이지 열기 ↗]({c_url})", "inline": False},
                    {"name": "⏱️ 주문 일시", "value": f"{dt_str}", "inline": False}
                ],
                "footer": {"text": "Cults3D EasyDesigns Sale Tracker • Real-time Notification"}
            }
            if thumb:
                embed["thumbnail"] = {"url": thumb}

            payload = {
                "username": "Cults3D EasyDesigns Sale Alert",
                "avatar_url": "https://cults3d.com/favicon.png",
                "content": "@everyone 🎉 **[NEW SALE]** 새로운 Cults3D 주문이 접수되었습니다!",
                "embeds": [embed]
            }

            print(f"Sending sale alert for {sale_id} by {buyer_nick}...")
            if send_discord_webhook(WEBHOOK_SALE, payload):
                print(f"Sale alert sent successfully for {sale_id}!")
                known_sales.add(sale_id)
                new_sales_count += 1
            else:
                print(f"Failed sending alert for {sale_id}")

    state["known_sales"] = sorted(known_sales)
    save_state(state)
    print(f"Check sales complete. {new_sales_count} new sale(s) processed.")
    return new_sales_count

def check_sales(force_notify=False):
    print("Checking for Cults3D sales...")
    state = load_state()
    query = f"{{\n  myself {{{SALES_QUERY_FIELDS}  }}\n}}"
    res = query_cults(query)
    data = (res.get("data") or {}).get("myself") or {}
    sales = (data.get("salesBatch") or {}).get("results") or []
    return _process_sales(sales, state, force_notify=force_notify)

def _process_comments(comments, state, force_notify=False):
    known_comments = set(state.get("known_comments", []))
    new_comments_count = 0
    target_webhook = WEBHOOK_MESSAGE or WEBHOOK_SALE

    for cm in comments:
        c_creator = cm.get("creator") or {}
        creator_nick = c_creator.get("nick", "User")
        published_at = cm.get("publishedAt", "")
        text = (cm.get("text") or "").strip()

        c_hash = hashlib.md5(f"{creator_nick}_{published_at}_{text[:40]}".encode("utf-8")).hexdigest()

        if creator_nick.lower() == USERNAME.lower() and not force_notify:
            known_comments.add(c_hash)
            continue

        if force_notify or (c_hash not in known_comments):
            commented_obj = cm.get("commented") or {}
            target_name = commented_obj.get("name", "EasyDesigns Profile / 3D Model")
            target_url = commented_obj.get("url", f"https://cults3d.com/en/users/{USERNAME}/comments")
            reply_url = f"https://cults3d.com/en/users/{USERNAME}/comments"

            try:
                dt = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
                dt_str = dt.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
            except Exception:
                dt_str = published_at

            display_text = text if len(text) <= 1000 else text[:997] + "..."

            embed = {
                "title": "💬 [NEW COMMENT] 새로운 고객 문의/댓글이 등록되었습니다!",
                "description": f"**\"{display_text}\"**",
                "color": 0xA855F7, # Purple / Violet
                "fields": [
                    {"name": "👤 작성자", "value": f"`@{creator_nick}`", "inline": True},
                    {"name": "📦 대상", "value": f"[{target_name[:35]}]({target_url})", "inline": True},
                    {"name": "⏱️ 등록 일시", "value": f"{dt_str}", "inline": True},
                    {"name": "💬 답변하기", "value": f"[Cults3D에서 답글 작성하기 ↗]({reply_url})", "inline": False}
                ],
                "footer": {"text": "Cults3D EasyDesigns Customer Q&A Tracker"}
            }

            payload = {
                "username": "Cults3D EasyDesigns Q&A Bot",
                "avatar_url": "https://cults3d.com/favicon.png",
                "content": "@everyone 💬 **[NEW COMMENT]** 새로운 고객 문의/댓글이 도착했습니다!",
                "embeds": [embed]
            }

            print(f"Sending comment alert from @{creator_nick}...")
            if send_discord_webhook(target_webhook, payload):
                print("Comment alert sent successfully!")
                known_comments.add(c_hash)
                new_comments_count += 1
            else:
                print("Failed sending comment alert")

    state["known_comments"] = sorted(known_comments)
    save_state(state)
    print(f"Check comments complete. {new_comments_count} new comment(s) processed.")
    return new_comments_count

def check_comments(force_notify=False):
    print("Checking for Cults3D comments & customer messages...")
    state = load_state()
    query = f"{{\n  myself {{{COMMENTS_QUERY_FIELDS}  }}\n}}"
    res = query_cults(query)
    data = (res.get("data") or {}).get("myself") or {}
    comments = (data.get("commentsBatch") or {}).get("results") or []
    return _process_comments(comments, state, force_notify=force_notify)

def run_monitor():
    """Combined single-query monitor for scheduled GitHub Actions runs with graceful transient-error handling."""
    print("Running combined Cults3D monitor (sales + comments)...")
    state = load_state()
    combined_query = f"{{\n  myself {{{SALES_QUERY_FIELDS}{COMMENTS_QUERY_FIELDS}  }}\n}}"
    try:
        res = query_cults(combined_query)
    except urllib.error.HTTPError as e:
        if e.code in TRANSIENT_HTTP_CODES:
            print(f"::warning::Transient Cults3D API HTTP {e.code} ({e.reason}) during monitor cycle. Skipping; next scheduled run will recover automatically.")
            return
        raise
    except (urllib.error.URLError, TimeoutError) as e:
        print(f"::warning::Transient network error ({type(e).__name__}: {e}) during monitor cycle. Skipping; next scheduled run will recover automatically.")
        return

    data = (res.get("data") or {}).get("myself") or {}
    sales = (data.get("salesBatch") or {}).get("results") or []
    comments = (data.get("commentsBatch") or {}).get("results") or []

    _process_sales(sales, state, force_notify=False)
    _process_comments(comments, state, force_notify=False)

    try:
        check_daily_report_if_due()
    except urllib.error.HTTPError as e:
        if e.code in TRANSIENT_HTTP_CODES:
            print(f"::warning::Transient Cults3D API HTTP {e.code} ({e.reason}) during fail-safe daily report check. Will retry next cycle.")
            return
        raise
    except (urllib.error.URLError, TimeoutError) as e:
        print(f"::warning::Transient network error ({type(e).__name__}: {e}) during fail-safe daily report check. Will retry next cycle.")
        return

def send_daily_report(force=False):
    today_kst = datetime.now(KST).strftime("%Y-%m-%d")
    state = load_state()
    if not force and state.get("last_daily_report_date") == today_kst:
        print(f"Daily report already sent today ({today_kst}). Skipping duplicate send.")
        return True

    print("Generating Daily Summary Report...")
    query = """
    {
      myself {
        user {
          nick
          followersCount
          creationsCount
        }
        commentsBatch(limit: 1) {
          total
        }
        salesBatch(limit: 50) {
          total
          results {
            income {
              cents
              currency
            }
          }
        }
        creationsBatch(limit: 20) {
          total
          results {
            name
            url
            viewsCount
            downloadsCount
            likesCount
            price {
              cents
              currency
            }
          }
        }
      }
    }
    """
    res = query_cults(query)
    data = res.get("data", {}).get("myself", {})
    user = data.get("user", {})
    creations = data.get("creationsBatch", {}).get("results", [])
    sales_total = data.get("salesBatch", {}).get("total", 0)
    sales = data.get("salesBatch", {}).get("results", [])
    total_comments = data.get("commentsBatch", {}).get("total", 0)

    total_income_cents = sum(s.get("income", {}).get("cents", 0) for s in sales)
    total_views = sum(c.get("viewsCount", 0) for c in creations)
    total_downloads = sum(c.get("downloadsCount", 0) for c in creations)
    total_likes = sum(c.get("likesCount", 0) for c in creations)

    today_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")

    models_summary = []
    for c in creations:
        name = (c.get("name") or "Untitled").replace("[", "(").replace("]", ")")
        url = c.get("url") or "https://cults3d.com"
        v = c.get("viewsCount") or 0
        d = c.get("downloadsCount") or 0
        l = c.get("likesCount") or 0
        price_obj = c.get("price") or {}
        price_cents = price_obj.get("cents") or 0
        
        short_name = name[:35] + "..." if len(name) > 35 else name
        models_summary.append(
            f"• **[{short_name}]({url})**\n  └ 👁️ {v} | 📥 {d} | ❤️ {l} | €{price_cents/100:.2f}"
        )

    # 디스코드 임베드 필드(value) 1,024자 제한 초과 방지
    if not models_summary:
        models_chunks = ["등록된 모델 없음"]
    else:
        models_chunks = []
        current_chunk = ""
        for item in models_summary:
            if len(current_chunk) + len(item) + 1 > 980:
                models_chunks.append(current_chunk)
                current_chunk = item
            else:
                current_chunk = f"{current_chunk}\n{item}" if current_chunk else item
        if current_chunk:
            models_chunks.append(current_chunk)

    fields = [
        {"name": "👀 총 조회수", "value": f"**{total_views}** 회", "inline": True},
        {"name": "📥 총 다운로드", "value": f"**{total_downloads}** 회", "inline": True},
        {"name": "❤️ 누적 좋아요", "value": f"**{total_likes}** 개", "inline": True},
        {"name": "👥 팔로워", "value": f"**{user.get('followersCount', 0)}** 명", "inline": True},
        {"name": "🛒 총 판매 건수", "value": f"**{sales_total}** 건", "inline": True},
        {"name": "💶 총 누적 순익", "value": f"**€{total_income_cents/100:.2f} EUR**", "inline": True},
        {"name": "💬 누적 댓글/문의", "value": f"**{total_comments}** 건", "inline": True},
    ]

    for idx, chunk in enumerate(models_chunks):
        field_title = "🛠️ 등록된 3D 제품별 현황" if idx == 0 else f"🛠️ 등록된 3D 제품별 현황 ({idx + 1})"
        fields.append({"name": field_title, "value": chunk, "inline": False})

    embed = {
        "title": "📊 [DAILY REPORT] EasyDesigns Cults3D 성과 브리핑",
        "description": f"**EasyDesigns** 브랜드의 3D 설계 키트 누적 마켓플레이스 실적 리포트입니다.\n*(집계 시각: {today_str})*",
        "color": 0x3B82F6, # Royal Blue
        "fields": fields,
        "footer": {"text": "Cults3D EasyDesigns Analytics • Daily Automated Briefing"}
    }

    payload = {
        "username": "Cults3D EasyDesigns Daily Digest",
        "avatar_url": "https://cults3d.com/favicon.png",
        "content": "@everyone 📊 **[DAILY REPORT]** 오늘의 EasyDesigns Cults3D 성과 브리핑이 도착했습니다!",
        "embeds": [embed]
    }

    print("Sending daily report webhook...")
    success = send_discord_webhook(WEBHOOK_REPORT, payload)
    if success:
        print("Daily report sent successfully!")
        # Record today's date so it never sends duplicates
        state = load_state()
        state["last_daily_report_date"] = datetime.now(KST).strftime("%Y-%m-%d")
        save_state(state)
        return True
    else:
        print("Failed to send daily report.")
        return False

def check_daily_report_if_due():
    """Self-healing: If it is 09:00 AM KST or later and today's report hasn't been sent, send it!"""
    state = load_state()
    now_kst = datetime.now(KST)
    today_kst = now_kst.strftime("%Y-%m-%d")
    last_sent = state.get("last_daily_report_date", "")

    if now_kst.hour >= 9 and last_sent != today_kst:
        print(f"Daily report is due for {today_kst} (last sent was: '{last_sent}'). Triggering send...")
        send_daily_report()
    else:
        print(f"Daily report check: already sent today ({today_kst}) or not due yet.")

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "--monitor"
    if mode == "--test-sale":
        check_sales(force_notify=True)
    elif mode == "--test-comment":
        check_comments(force_notify=True)
    elif mode == "--check-sales":
        check_sales(force_notify=False)
    elif mode == "--check-comments":
        check_comments(force_notify=False)
    elif mode == "--daily-report":
        send_daily_report(force=False)
    elif mode == "--force-daily-report":
        send_daily_report(force=True)
    elif mode == "--check-daily-due":
        check_daily_report_if_due()
    elif mode == "--monitor":
        # Full regular check: single combined sales+comments query + fail-safe daily report
        run_monitor()
    elif mode == "--all":
        check_sales(force_notify=True)
        check_comments(force_notify=True)
        send_daily_report()
    else:
        print("Unknown mode. Use: --monitor | --check-sales | --check-comments | --daily-report | --check-daily-due | --all")
