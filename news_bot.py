import os
import json
import html
import time
import random
from urllib.parse import quote
import feedparser
import requests

# ================= 설정 =================
RSS_URLS = [
    # 비트코인 / 암호화폐 / 가상자산 구글 뉴스 RSS
    "https://news.google.com/rss/search?q=%EB%B9%84%ED%8A%B8%EC%BD%94%EC%9D%B8+OR+%EC%95%94%ED%98%B8%ED%99%94%ED%8F%90+OR+%EA%B0%80%EC%83%81%EC%9E%90%EC%82%B0&hl=ko&gl=KR&ceid=KR:ko",
]
LISTING_RSS_QUERY = "(업비트 OR 빗썸 OR 바이낸스) (상장 OR 거래지원)"

MAX_TELEGRAM_POSTS = 2   # 일반 뉴스 텔레그램 최대 발송 수
MAX_LISTING_NEWS = 1     # 상장 뉴스 텔레그램 최대 발송 수 (스레드 미발송)
MAX_THREADS_POSTS = 1    # 스레드 최대 업로드 수 (스팸 방지)
MAX_ATTEMPTS = 5         # 오류 시 최대 시도 횟수
STATE_FILE = "sent_links.json"

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()

THREADS_ACCESS_TOKEN = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()

THREADS_FOOTERS = [
    "⚡ 실시간 속보 · 업비트/바이낸스 상장 알림은 프로필 링크 텔레그램에서 무료로 확인하세요.",
    "📌 더 빠른 코인 속보와 거래소 상장 알림은 프로필 링크 무료 텔레그램에 올라옵니다.",
    "🔔 주요 가상자산 뉴스와 상장 소식을 놓치고 싶지 않다면 프로필 링크 텔레그램을 확인해 보세요.",
    "💡 실시간 시장 브리핑과 긴급 상장 알림은 프로필 링크 텔레그램에서 바로 받아보실 수 있습니다.",
]
# ========================================

_CACHED_MODELS = []


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                return {"links": data, "upbit_markets": []}
            return {
                "links": data.get("links", []),
                "upbit_markets": data.get("upbit_markets", []),
            }
    return {"links": [], "upbit_markets": []}


def save_state(state):
    state["links"] = state["links"][-300:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def shorten_url(url):
    """긴 구글 뉴스 링크를 짧은 TinyURL로 변환 (스레드 Invalid Link 오류 방지)"""
    try:
        res = requests.get(
            "https://tinyurl.com/api-create.php",
            params={"url": url},
            timeout=10,
        )
        if res.ok and res.text.startswith("http"):
            return res.text.strip()
    except Exception as e:
        print(f"⚠️ URL 단축 실패 (원본 사용): {e}")
    return url


def get_working_models():
    global _CACHED_MODELS
    if _CACHED_MODELS:
        return _CACHED_MODELS

    list_url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
    res = requests.get(list_url, timeout=20)
    res.raise_for_status()
    models = res.json().get("models", [])

    candidates = [
        m["name"] for m in models
        if "generateContent" in m.get("supportedGenerationMethods", [])
        and "flash" in m["name"].lower()
        and "tts" not in m["name"].lower()
        and "image" not in m["name"].lower()
        and "thinking" not in m["name"].lower()
    ]
    candidates.sort(key=lambda x: (0 if "3.1-flash-lite" in x.lower() else 1, x))
    if not candidates:
        raise RuntimeError("사용 가능한 Gemini Flash 모델을 찾을 수 없습니다.")

    _CACHED_MODELS = candidates[:3]
    print(f"🤖 후보 Gemini 모델: {_CACHED_MODELS}")
    return _CACHED_MODELS


def parse_gemini_output(raw_text, fallback_title):
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    ko_title = fallback_title
    summary_lines = []

    for line in lines:
        if line.startswith("제목:"):
            extracted = line.replace("제목:", "", 1).strip()
            if extracted:
                ko_title = extracted
        else:
            summary_lines.append(line)

    ai_summary = "\n".join(summary_lines).strip() or raw_text.strip()
    return ko_title, ai_summary


def summarize_with_gemini(title, summary_text):
    prompt = f"""
    아래 뉴스 기사(영문일 경우 한국어로 번역)를 투자자 관점에서 핵심만 정리해 줘.
    - 반드시 자연스러운 한국어로만 작성해 줘.
    - 마크다운 기호(*, #, _)는 절대 쓰지 마.
    - 첫 줄은 '제목: '으로 시작해서 기사 제목을 자연스러운 한국어로 적어 줘. (이미 한국어면 그대로 깔끔하게 유지)
    - 그다음 3줄은 '- '로 시작하는 핵심 요약 3줄만 출력해 줘.
    - 불필요한 인사말이나 서론 없이 지정된 형식만 출력해 줘.

    제목: {title}
    내용: {summary_text}
    """
    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    last_err = None
    for model_name in get_working_models():
        url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={GEMINI_API_KEY}"
        try:
            res = requests.post(url, json=payload, timeout=45)
            res.raise_for_status()
            raw_text = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
            return parse_gemini_output(raw_text, title)
        except Exception as e:
            last_err = e
            print(f"⚠️ {model_name} 실패, 다음 모델 시도: {e}")
            time.sleep(3)

    raise last_err


def send_telegram(message):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    res = requests.post(url, json=payload, timeout=20)
    res.raise_for_status()


def send_threads(text, reply_text=None):
    if not THREADS_ACCESS_TOKEN:
        print("⚠️ 스레드 토큰이 없어 스레드 업로드를 건너뜁니다.")
        return False

    text = text[:495]

    create_url = "https://graph.threads.net/v1.0/me/threads"
    create_res = requests.post(
        create_url,
        params={
            "media_type": "TEXT",
            "text": text,
            "access_token": THREADS_ACCESS_TOKEN,
        },
        timeout=20,
    )
    if not create_res.ok:
        raise RuntimeError(f"컨테이너 생성 실패 ({create_res.status_code}): {create_res.text}")

    creation_id = create_res.json()["id"]
    time.sleep(2)

    publish_url = "https://graph.threads.net/v1.0/me/threads_publish"
    publish_res = requests.post(
        publish_url,
        params={
            "creation_id": creation_id,
            "access_token": THREADS_ACCESS_TOKEN,
        },
        timeout=20,
    )
    if not publish_res.ok:
        raise RuntimeError(f"게시 발행 실패 ({publish_res.status_code}): {publish_res.text}")

    post_id = publish_res.json().get("id")

    if reply_text and post_id:
        try:
            time.sleep(3)
            reply_create = requests.post(
                create_url,
                params={
                    "media_type": "TEXT",
                    "text": reply_text[:495],
                    "reply_to_id": post_id,
                    "access_token": THREADS_ACCESS_TOKEN,
                },
                timeout=20,
            )
            if not reply_create.ok:
                print(f"⚠️ 첫 댓글 생성 실패: {reply_create.text}")
                return True

            reply_creation_id = reply_create.json()["id"]
            time.sleep(2)

            reply_publish = requests.post(
                publish_url,
                params={
                    "creation_id": reply_creation_id,
                    "access_token": THREADS_ACCESS_TOKEN,
                },
                timeout=20,
            )
            if reply_publish.ok:
                print("💬 스레드 첫 댓글(원문 링크) 등록 완료")
            else:
                print(f"⚠️ 첫 댓글 발행 실패: {reply_publish.text}")
        except Exception as re:
            print(f"⚠️ 첫 댓글 처리 중 오류: {re}")

    return True


def check_upbit_listings(state):
    """업비트 공식 마켓 API에서 신규 상장 코인 감지 (텔레그램 전용)"""
    try:
        res = requests.get("https://api.upbit.com/v1/market/all?isDetails=false", timeout=15)
        res.raise_for_status()
        markets = res.json()
    except Exception as e:
        print(f"⚠️ 업비트 마켓 조회 실패: {e}")
        return

    current_codes = [m["market"] for m in markets]
    known_codes = set(state.get("upbit_markets", []))

    if not known_codes:
        state["upbit_markets"] = current_codes
        print(f"📌 업비트 마켓 초기 목록 저장 완료 ({len(current_codes)}개). 다음 실행부터 신규 상장 알림이 작동합니다.")
        return

    new_markets = [m for m in markets if m["market"] not in known_codes]
    for m in new_markets:
        code = m["market"]
        kr_name = html.escape(m.get("korean_name", ""))
        en_name = html.escape(m.get("english_name", ""))
        msg = (
            f"<b>🚨 [업비트 신규 상장 감지]</b>\n\n"
            f"• 마켓: <b>{code}</b>\n"
            f"• 코인명: {kr_name} ({en_name})\n\n"
            f"🔗 <a href='https://upbit.com/exchange?code=CRIX.UPBIT.{code}'>업비트 거래소 바로가기</a>"
        )
        try:
            send_telegram(msg)
            print(f"🚨 업비트 신규 상장 알림 발송: {code} ({kr_name})")
        except Exception as e:
            print(f"❌ 업비트 상장 알림 전송 실패 ({code}): {e}")

    state["upbit_markets"] = current_codes


def check_listing_news(state):
    """업비트/빗썸/바이낸스 상장 속보 뉴스 수집 (텔레그램 전용, 영문 자동 한글 번역)"""
    sent_links = state["links"]
    rss_url = f"https://news.google.com/rss/search?q={quote(LISTING_RSS_QUERY)}&hl=ko&gl=KR&ceid=KR:ko"
    feed = feedparser.parse(rss_url)
    count = 0

    for entry in feed.entries:
        if count >= MAX_LISTING_NEWS:
            break

        link = entry.get("link", "")
        title = entry.get("title", "")
        summary = entry.get("summary", title)

        if not link or link in sent_links:
            continue

        try:
            ko_title, ai_summary = summarize_with_gemini(title, summary)
            safe_title = html.escape(ko_title)
            safe_summary = html.escape(ai_summary)
            tg_msg = (
                f"<b>🚨 [상장 속보] {safe_title}</b>\n\n"
                f"{safe_summary}\n\n"
                f"🔗 <a href='{link}'>기사 원문 보기</a>"
            )
            send_telegram(tg_msg)
            sent_links.append(link)
            count += 1
            print(f"🚨 텔레그램 상장 속보 전송 완료: {ko_title}")
            time.sleep(5)
        except Exception as e:
            print(f"❌ 상장 속보 처리 오류 ({title}): {e}")
            break


def main():
    state = load_state()
    sent_links = state["links"]

    # 1) 업비트 신규 마켓 상장 체크 (텔레그램 전용)
    check_upbit_listings(state)

    # 2) 거래소 상장 속보 뉴스 체크 (텔레그램 전용)
    check_listing_news(state)

    # 3) 일반 코인 뉴스 수집 (텔레그램 + 스레드)
    tg_count = 0
    threads_count = 0
    attempts = 0

    for rss_url in RSS_URLS:
        feed = feedparser.parse(rss_url)
        for entry in feed.entries:
            if tg_count >= MAX_TELEGRAM_POSTS or attempts >= MAX_ATTEMPTS:
                break

            link = entry.get("link", "")
            title = entry.get("title", "")
            summary = entry.get("summary", title)

            if not link or link in sent_links:
                continue

            attempts += 1
            try:
                ko_title, ai_summary = summarize_with_gemini(title, summary)

                # 텔레그램 전송
                safe_title = html.escape(ko_title)
                safe_summary = html.escape(ai_summary)
                tg_msg = (
                    f"<b>📰 {safe_title}</b>\n\n"
                    f"{safe_summary}\n\n"
                    f"🔗 <a href='{link}'>기사 원문 보기</a>"
                )
                send_telegram(tg_msg)
                tg_count += 1
                print(f"✅ 텔레그램 전송 완료: {ko_title}")

                # 스레드 업로드 (본문 + 첫 댓글 단축 원문 링크)
                if threads_count < MAX_THREADS_POSTS:
                    footer = random.choice(THREADS_FOOTERS)
                    threads_msg = (
                        f"📰 {ko_title}\n\n"
                        f"{ai_summary}\n\n"
                        f"{footer}\n"
                        f"#암호화폐"
                    )
                    short_link = shorten_url(link)
                    reply_msg = f"원문기사 - {short_link}"
                    try:
                        if send_threads(threads_msg, reply_text=reply_msg):
                            threads_count += 1
                            print(f"✅ 스레드 업로드 완료: {ko_title}")
                    except Exception as te:
                        print(f"❌ 스레드 업로드 실패 ({ko_title}): {te}")

                sent_links.append(link)
                time.sleep(5)
            except Exception as e:
                print(f"❌ 오류 발생 ({title}): {e}")
                time.sleep(5)

    save_state(state)


if __name__ == "__main__":
    main()
