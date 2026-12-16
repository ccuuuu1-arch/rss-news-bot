import os
import json
import html
import time
import random
import feedparser
import requests

# ================= 설정 =================
RSS_URLS = [
    # 비트코인 / 암호화폐 / 가상자산 구글 뉴스 RSS
    "https://news.google.com/rss/search?q=%EB%B9%84%ED%8A%B8%EC%BD%94%EC%9D%B8+OR+%EC%95%94%ED%98%B8%ED%99%94%ED%8F%90+OR+%EA%B0%80%EC%83%81%EC%9E%90%EC%82%B0&hl=ko&gl=KR&ceid=KR:ko",
]
MAX_TELEGRAM_POSTS = 2   # 한 번 실행 시 텔레그램 최대 발송 수
MAX_THREADS_POSTS = 1    # 한 번 실행 시 스레드 최대 업로드 수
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


def load_sent_links():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_sent_links(links):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(links[-200:], f, ensure_ascii=False, indent=2)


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


def summarize_with_gemini(title, summary_text):
    prompt = f"""
    아래 뉴스 기사를 투자자 관점에서 핵심만 3줄로 간결하게 요약해 줘.
    - 마크다운 기호(*, #, _)는 절대 쓰지 말고, 각 줄은 '- '로 시작해 줘.
    - 불필요한 인사말이나 서론 없이 요약 3줄만 출력해 줘.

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
            return res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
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


def send_threads(text):
    if not THREADS_ACCESS_TOKEN:
        print("⚠️ 스레드 토큰이 없어 스레드 업로드를 건너뜁니다.")
        return False

    text = text[:495]

    # 1단계: 컨테이너 생성 (me 경로 사용으로 USER_ID 오류 원천 차단)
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

    # 2단계: 게시물 발행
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

    return True


def main():
    sent_links = load_sent_links()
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
                ai_summary = summarize_with_gemini(title, summary)

                # 1) 텔레그램 전송
                safe_title = html.escape(title)
                safe_summary = html.escape(ai_summary)
                tg_msg = (
                    f"<b>📰 {safe_title}</b>\n\n"
                    f"{safe_summary}\n\n"
                    f"🔗 <a href='{link}'>기사 원문 보기</a>"
                )
                send_telegram(tg_msg)
                tg_count += 1
                print(f"✅ 텔레그램 전송 완료: {title}")

                # 2) 스레드 업로드
                if threads_count < MAX_THREADS_POSTS:
                    footer = random.choice(THREADS_FOOTERS)
                    threads_msg = (
                        f"📰 {title}\n\n"
                        f"{ai_summary}\n\n"
                        f"{footer}\n"
                        f"#암호화폐"
                    )
                    try:
                        if send_threads(threads_msg):
                            threads_count += 1
                            print(f"✅ 스레드 업로드 완료: {title}")
                    except Exception as te:
                        print(f"❌ 스레드 업로드 실패 ({title}): {te}")

                sent_links.append(link)
                time.sleep(5)
            except Exception as e:
                print(f"❌ 오류 발생 ({title}): {e}")
                time.sleep(5)

    save_sent_links(sent_links)


if __name__ == "__main__":
    main()
