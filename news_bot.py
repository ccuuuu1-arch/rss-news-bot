import os
import json
import html
import feedparser
import requests

# ================= 설정 =================
RSS_URLS = [
    # 비트코인 / 암호화폐 / 가상자산 구글 뉴스 RSS
    "https://news.google.com/rss/search?q=%EB%B9%84%ED%8A%B8%EC%BD%94%EC%9D%B8+OR+%EC%95%94%ED%98%B8%ED%99%94%ED%8F%90+OR+%EA%B0%80%EC%83%81%EC%9E%90%EC%82%B0&hl=ko&gl=KR&ceid=KR:ko",
]
MAX_POSTS_PER_RUN = 2  # 한 번 실행 시 최대 발송 기사 수
STATE_FILE = "sent_links.json"

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
# ========================================


def load_sent_links():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_sent_links(links):
    # 최근 200개 링크만 유지 (파일 비대화 방지)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(links[-200:], f, ensure_ascii=False, indent=2)


def summarize_with_gemini(title, summary_text):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    prompt = f"""
    아래 뉴스 기사를 투자자 관점에서 핵심만 3줄로 간결하게 요약해 줘.
    - 마크다운 기호(*, #, _)는 절대 쓰지 말고, 각 줄은 '- '로 시작해 줘.
    - 불필요한 인사말이나 서론 없이 요약 3줄만 출력해 줘.

    제목: {title}
    내용: {summary_text}
    """
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    res = requests.post(url, json=payload, timeout=30)
    res.raise_for_status()
    return res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()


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


def main():
    sent_links = load_sent_links()
    sent_count = 0

    for rss_url in RSS_URLS:
        feed = feedparser.parse(rss_url)
        for entry in feed.entries:
            if sent_count >= MAX_POSTS_PER_RUN:
                break

            link = entry.get("link", "")
            title = entry.get("title", "")
            summary = entry.get("summary", title)

            if not link or link in sent_links:
                continue

            try:
                ai_summary = summarize_with_gemini(title, summary)
                safe_title = html.escape(title)
                safe_summary = html.escape(ai_summary)

                msg = (
                    f"<b>📰 {safe_title}</b>\n\n"
                    f"{safe_summary}\n\n"
                    f"🔗 <a href='{link}'>기사 원문 보기</a>"
                )
                send_telegram(msg)
                sent_links.append(link)
                sent_count += 1
                print(f"✅ 전송 완료: {title}")
            except Exception as e:
                print(f"❌ 오류 발생 ({title}): {e}")

    save_sent_links(sent_links)


if __name__ == "__main__":
    main()
