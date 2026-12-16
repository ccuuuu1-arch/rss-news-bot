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
            # 기존 리스트 형식 호환 처리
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
