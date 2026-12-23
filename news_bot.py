import os
import re
import json
import html
import time
import base64
import random
import textwrap
from datetime import datetime, timezone, timedelta
from urllib.parse import quote
import feedparser
import requests
from PIL import Image, ImageDraw, ImageFont

# ================= 설정 =================
RSS_URLS = [
    "[https://news.google.com/rss/search?q=%EB%B9%84%ED%8A%B8%EC%BD%94%EC%9D%B8+OR+%EC%95%94%ED%98%B8%ED%99%94%ED%8F%90+OR+%EA%B0%80%EC%83%81%EC%9E%90%EC%82%B0&hl=ko&gl=KR&ceid=KR:ko](https://news.google.com/rss/search?q=%EB%B9%84%ED%8A%B8%EC%BD%94%EC%9D%B8+OR+%EC%95%94%ED%98%B8%ED%99%94%ED%8F%90+OR+%EA%B0%80%EC%83%81%EC%9E%90%EC%82%B0&hl=ko&gl=KR&ceid=KR:ko)",
]
LISTING_RSS_QUERY = "(업비트 OR 빗썸 OR 바이낸스) (상장 OR 거래지원)"

MAX_TELEGRAM_POSTS = 2   # 매시간 일반 뉴스 텔레그램 최대 발송 수
MAX_LISTING_NEWS = 1     # 상장 뉴스 텔레그램 최대 발송 수
MAX_ATTEMPTS = 5         # 오류 시 최대 시도 횟수
STATE_FILE = "sent_links.json"

# 텔레그램 3시간 브리핑 발행 시각 (한국 시간 기준, 하루 6회)
BRIEFING_HOURS_KST = [8, 11, 14, 17, 20, 23]
# 스레드 브리핑 발행 시각 (피로도 방지 및 핵심 트래픽 시간대 집중, 하루 3회)
THREADS_BRIEFING_HOURS_KST = [8, 17, 23]

GEMINI_API_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
TELEGRAM_TOKEN = (os.environ.get("TELEGRAM_TOKEN") or "").strip()
CHAT_ID = (os.environ.get("CHAT_ID") or "").strip()

THREADS_ACCESS_TOKEN = (os.environ.get("THREADS_ACCESS_TOKEN") or "").strip()
GITHUB_TOKEN = (os.environ.get("GITHUB_TOKEN") or "").strip()
GITHUB_REPOSITORY = (os.environ.get("GITHUB_REPOSITORY") or "").strip()

DISCLAIMER_TEXT = "※ 본 내용은 제공된 뉴스 기반의 단순 정보이며, 특정 자산의 매수·매도 권유가 아닙니다."

THREADS_FOOTERS = [
    "🚨 기사 뜨기 전에 업비트 API로 신규 상장 바로 쏴주는 무료 텔레그램 → 프로필 링크",
    "⚡ 업비트 신규 상장 1분 컷 자동 감지 + 실시간 코인 속보는 프로필 링크 무료 텔레그램에서 확인하세요.",
    "📌 거래소 상장 직후 급등 놓치기 싫다면? 업비트 공식 API 연동 상장 알림 봇은 프로필 링크에 있습니다.",
    "🔔 실시간 가상자산 속보와 업비트·바이낸스 상장 알림은 프로필 링크 무료 텔레그램에 가장 먼저 올라옵니다.",
]
# ========================================

_CACHED_MODELS = []
KST = timezone(timedelta(hours=9))


def validate_required_env():
    missing = [
        name
        for name, val in [
            ("GEMINI_API_KEY", GEMINI_API_KEY),
            ("TELEGRAM_TOKEN", TELEGRAM_TOKEN),
            ("CHAT_ID", CHAT_ID),
        ]
        if not val
    ]
    if missing:
        raise EnvironmentError(f"필수 환경변수가 누락되었습니다: {', '.join(missing)}")


def _mask_secrets(msg: str) -> str:
    text = str(msg)
    for secret in [GEMINI_API_KEY, TELEGRAM_TOKEN, THREADS_ACCESS_TOKEN, GITHUB_TOKEN]:
        if secret:
            text = text.replace(secret, "***")
    return text


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return {"links": data, "upbit_markets": [], "recent_news": [], "last_briefing_slot": ""}
            if isinstance(data, dict):
                recent_news = data.get("recent_news", [])
                if not isinstance(recent_news, list):
                    recent_news = []
                recent_news = [item for item in recent_news if isinstance(item, dict)]
                return {
                    "links": data.get("links", []) if isinstance(data.get("links", []), list) else [],
                    "upbit_markets": data.get("upbit_markets", []) if isinstance(data.get("upbit_markets", []), list) else [],
                    "recent_news": recent_news,
                    "last_briefing_slot": str(data.get("last_briefing_slot", "") or ""),
                }
        except Exception as e:
            print(f"⚠️ 상태 파일 로드 실패, 초기화합니다: {_mask_secrets(e)}")
    return {"links": [], "upbit_markets": [], "recent_news": [], "last_briefing_slot": ""}


def save_state(state):
    state["links"] = state["links"][-300:]
    state["recent_news"] = [item for item in state.get("recent_news", []) if isinstance(item, dict)][-30:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def get_working_models():
    global _CACHED_MODELS
    if _CACHED_MODELS:
        return _CACHED_MODELS

    list_url = f"[https://generativelanguage.googleapis.com/v1beta/models?key=](https://generativelanguage.googleapis.com/v1beta/models?key=){GEMINI_API_KEY}"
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

    def model_priority(name):
        n = name.lower()
        if "3.1-flash-lite" in n:
            return (0, n)
        if "3-flash" in n:
            return (1, n)
        if "2.5-flash" in n:
            return (9, n)  # 404가 나는 2.5 계열은 맨 뒤로
        return (2, n)

    candidates.sort(key=model_priority)
    if not candidates:
        raise RuntimeError("사용 가능한 Gemini Flash 모델을 찾을 수 없습니다.")

    _CACHED_MODELS = candidates[:3]
    print(f"🤖 후보 Gemini 모델: {_CACHED_MODELS}")
    return _CACHED_MODELS


def call_gemini(prompt, json_mode=False):
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    if json_mode:
        payload["generationConfig"] = {"responseMimeType": "application/json"}

    last_err = None
    for model_name in get_working_models():
        url = f"[https://generativelanguage.googleapis.com/v1beta/](https://generativelanguage.googleapis.com/v1beta/){model_name}:generateContent?key={GEMINI_API_KEY}"
        for _ in range(2):  # 429 발생 시 1회 대기 후 재시도
            try:
                res = requests.post(url, json=payload, timeout=45)
                if res.status_code == 429:
                    print(f"⏳ {model_name} 요청 한도(429) 초과, 20초 대기 후 재시도...")
                    time.sleep(20)
                    continue
                res.raise_for_status()
                data = res.json()
                candidates = data.get("candidates") or []
                parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
                text = (parts[0].get("text") or "").strip() if parts else ""
                if not text:
                    raise ValueError("Gemini 응답 텍스트가 비어 있습니다.")
                return text
            except Exception as e:
                last_err = e
                print(f"⚠️ {model_name} 실패, 다음 모델 시도: {_mask_secrets(e)}")
                time.sleep(3)
                break
    raise RuntimeError(f"Gemini 호출 실패: {_mask_secrets(last_err)}")


def _extract_json_object(raw_text: str):
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"(\{.*\}|\[.*\])", cleaned, flags=re.DOTALL)
        if not match:
            raise ValueError("Gemini JSON 응답에서 객체/배열을 찾지 못했습니다.")
        parsed = json.loads(match.group(1))

    if isinstance(parsed, list):
        dict_items = [item for item in parsed if isinstance(item, dict)]
        if not dict_items:
            raise ValueError("Gemini JSON 배열 내에 객체(dict)가 없습니다.")
        parsed = dict_items[0]

    if not isinstance(parsed, dict):
        raise ValueError(f"예상치 못한 JSON 루트 타입: {type(parsed).__name__}")
    return parsed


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
- 첫 줄은 '제목: '으로 시작해서 기사 제목을 자연스러운 한국어로 적어 줘.
- 그다음 3줄은 '- '로 시작하는 핵심 요약 3줄만 출력해 줘.
- 불필요한 인사말이나 서론 없이 지정된 형식만 출력해 줘.

    제목: {title}
    내용: {summary_text}
    """
    raw_text = call_gemini(prompt, json_mode=False)
    return parse_gemini_output(raw_text, title)


def generate_3h_briefing(recent_news):
    safe_news = [item for item in recent_news if isinstance(item, dict)]
    if not safe_news:
        raise ValueError("브리핑할 유효한 뉴스 항목이 없습니다.")

    news_text = "\n".join([
        f"- {str(n.get('title', '')).strip()}: {str(n.get('summary', '')).strip()}"
        for n in safe_news[-20:]
    ])
    prompt = f"""
    너는 SNS 바이럴에 능통한 가상자산 애널리스트이자 COIN NEWS 에디터야.
    아래는 최근 3시간 동안 수집된 가상자산 뉴스 목록이야.
    중복 내용은 합치고 가장 중요한 핵심 이슈 3가지만 추려서 반드시 단일 JSON 객체({{...}}) 형식으로만 답해 줘. 배열([])로 감싸지 마. 마크다운 기호(*, # 등)는 쓰지 마.

    [작성 규칙]
1. card_title: "비트코인 약보합세" 같은 밋밋한 신문 제목은 절대 금지. 스크롤을 멈추게 만드는 질문형·숫자형·대비형 훅(Hook)으로 16자 이내 작성.
2. card_points: 각 항목 30자 이내로 핵심 수치나 키워드가 드러나게 한 줄 정리.
3. thread_body:
- 1~3번 번호로 핵심 이슈를 간결하게 정리
  - 맨 마지막 줄에는 팔로워들이 찬반이나 본인 포지션을 댓글로 남기고 싶게 만드는 구체적인 양자택일형 질문 1줄 추가
  - 공백 포함 350자 이내
4. analyst_comment: 본문의 흥미를 신뢰도로 연결하는 증권사 애널리스트 시선의 차분하고 객관적인 시장 총평 (2~3문장, 250자 이내)

    [뉴스 목록]
    {news_text}

    [JSON 형식]
    {{
      "card_title": "16자 이내 시선을 끄는 훅 제목",
      "card_points": [
        "핵심 이슈 1 (30자 이내 한 줄)",
        "핵심 이슈 2 (30자 이내 한 줄)",
        "핵심 이슈 3 (30자 이내 한 줄)"
      ],
      "thread_body": "번호 요약 3줄 + 찬반/선택 유도 질문 1줄",
      "analyst_comment": "차분하고 객관적인 애널리스트 총평"
    }}
    """
    raw_json = call_gemini(prompt, json_mode=True)
    parsed = _extract_json_object(raw_json)

    raw_points = parsed.get("card_points")
    if isinstance(raw_points, list):
        card_points = [str(p).strip() for p in raw_points if str(p).strip()][:3]
    elif isinstance(raw_points, str) and raw_points.strip():
        card_points = [raw_points.strip()]
    else:
        card_points = [str(n.get("title", "")).strip() for n in safe_news[:3]]

    while len(card_points) < 3:
        card_points.append("주요 시황 변동성 점검 필요")

    card_title = str(parsed.get("card_title") or "코인 시장 핵심 이슈 체크").strip()[:30]
    thread_body = str(parsed.get("thread_body") or "\n".join(f"{i+1}. {p}" for i, p in enumerate(card_points))).strip()
    analyst_comment = str(parsed.get("analyst_comment") or "단기 변동성 확대 구간으로 주요 지지·저항 및 수급 확인이 필요합니다.").strip()

    return {
        "card_title": card_title,
        "card_points": card_points,
        "thread_body": thread_body,
        "analyst_comment": analyst_comment,
    }


def create_briefing_card(card_title, card_points, time_label, output_path="briefing.png"):
    """다크 네이비 핀테크 스타일 1080x1080 요약 카드 이미지 생성"""
    W, H = 1080, 1080
    img = Image.new("RGB", (W, H), "#0B1120")
    try:
        draw = ImageDraw.Draw(img)

        bold_path = "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf"
        reg_path = "/usr/share/fonts/truetype/nanum/NanumGothic.ttf"
        try:
            font_badge = ImageFont.truetype(bold_path, 30)
            font_time = ImageFont.truetype(reg_path, 28)
            font_title = ImageFont.truetype(bold_path, 58)
            font_point = ImageFont.truetype(bold_path, 38)
            font_footer = ImageFont.truetype(reg_path, 26)
        except Exception:
            font_badge = font_time = font_title = font_point = font_footer = ImageFont.load_default()

        draw.rectangle([(0, 0), (W, 14)], fill="#38BDF8")
        draw.rounded_rectangle([(80, 80), (350, 138)], radius=12, fill="#1E293B", outline="#38BDF8", width=2)
        draw.text((108, 92), "COIN BRIEFING", font=font_badge, fill="#38BDF8")
        draw.text((380, 95), time_label, font=font_time, fill="#94A3B8")

        y = 195
        for line in textwrap.wrap(card_title, width=15):
            draw.text((80, y), line, font=font_title, fill="#F8FAFC")
            y += 78

        y += 20
        draw.line([(80, y), (W - 80, y)], fill="#334155", width=2)
        y += 50

        for idx, point in enumerate(card_points[:3], 1):
            wrapped = textwrap.wrap(point, width=22)
            box_h = max(130, 55 + len(wrapped) * 52)
            draw.rounded_rectangle([(80, y), (W - 80, y + box_h)], radius=20, fill="#1E293B")
            draw.text((115, y + 32), f"0{idx}", font=font_badge, fill="#38BDF8")

            text_y = y + 30
            for line in wrapped:
                draw.text((185, text_y), line, font=font_point, fill="#E2E8F0")
                text_y += 52
            y += box_h + 28

        draw.text((80, H - 85), "COIN NEWS  |  3시간 핵심 시황 요약", font=font_footer, fill="#64748B")
        img.save(output_path)
        return output_path
    finally:
        img.close()


def upload_image_to_github(local_file_path, repo_path="images/coin_briefing.png"):
    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
        raise RuntimeError("GITHUB_TOKEN 또는 GITHUB_REPOSITORY 환경변수가 없습니다.")

    url = f"[https://api.github.com/repos/](https://api.github.com/repos/){GITHUB_REPOSITORY}/contents/{repo_path}"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }

    res_get = requests.get(url, headers=headers, timeout=20)
    sha = res_get.json().get("sha") if res_get.status_code == 200 else None

    with open(local_file_path, "rb") as f:
        content_b64 = base64.b64encode(f.read()).decode("utf-8")

    data = {
        "message": f"Update coin briefing image {datetime.now(KST).strftime('%Y-%m-%d %H:%M')} [skip ci]",
        "content": content_b64,
    }
    if sha:
        data["sha"] = sha

    for attempt in range(3):
        res_put = requests.put(url, headers=headers, json=data, timeout=20)
        if res_put.status_code in {429, 500, 502, 503, 504} and attempt < 2:
            time.sleep(2 ** (attempt + 1))
            continue
        res_put.raise_for_status()
        break

    ts = int(time.time())
    return f"[https://raw.githubusercontent.com/](https://raw.githubusercontent.com/){GITHUB_REPOSITORY}/main/{repo_path}?t={ts}"


def _post_telegram_with_retry(url, **kwargs):
    for attempt in range(3):
        try:
            res = requests.post(url, timeout=20, **kwargs)
            res.raise_for_status()
            return res
        except requests.RequestException as e:
            status = getattr(e.response, "status_code", None)
            desc = "알 수 없는 오류"
            if e.response is not None:
                try:
                    desc = e.response.json().get("description", desc)
                except ValueError:
                    desc = "응답 파싱 불가"
            if status in {400, 401, 403, 404} or attempt == 2:
                raise RuntimeError(f"텔레그램 발송 실패 (HTTP {status} - {desc})") from None
            time.sleep(2 ** (attempt + 1))


def send_telegram(message):
    url = f"[https://api.telegram.org/bot](https://api.telegram.org/bot){TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    _post_telegram_with_retry(url, json=payload)


def send_telegram_photo(image_path, caption):
    url = f"[https://api.telegram.org/bot](https://api.telegram.org/bot){TELEGRAM_TOKEN}/sendPhoto"
    with open(image_path, "rb") as photo:
        photo_bytes = photo.read()
    _post_telegram_with_retry(
        url,
        data={"chat_id": CHAT_ID, "caption": caption[:1000], "parse_mode": "HTML"},
        files={"photo": ("briefing.png", photo_bytes, "image/png")},
    )


def send_threads_with_image(image_url, text, reply_text=None):
    if not THREADS_ACCESS_TOKEN:
        print("⚠️ 스레드 토큰이 없어 스레드 업로드를 건너뜁니다.")
        return False

    create_url = "[https://graph.threads.net/v1.0/me/threads](https://graph.threads.net/v1.0/me/threads)"
    publish_url = "[https://graph.threads.net/v1.0/me/threads_publish](https://graph.threads.net/v1.0/me/threads_publish)"

    create_res = requests.post(
        create_url,
        data={
            "media_type": "IMAGE",
            "image_url": image_url,
            "text": text[:495],
            "access_token": THREADS_ACCESS_TOKEN,
        },
        timeout=20,
    )
    if not create_res.ok:
        err_msg = create_res.text
        try:
            err_msg = create_res.json().get("error", {}).get("message", err_msg)
        except ValueError:
            pass
        raise RuntimeError(f"이미지 컨테이너 생성 실패: {_mask_secrets(err_msg)}")

    creation_id = create_res.json()["id"]
    time.sleep(5)

    publish_res = requests.post(
        publish_url,
        data={"creation_id": creation_id, "access_token": THREADS_ACCESS_TOKEN},
        timeout=20,
    )
    if not publish_res.ok:
        err_msg = publish_res.text
        try:
            err_msg = publish_res.json().get("error", {}).get("message", err_msg)
        except ValueError:
            pass
        raise RuntimeError(f"게시 발행 실패: {_mask_secrets(err_msg)}")

    post_id = publish_res.json().get("id")

    if reply_text and post_id:
        time.sleep(3)
        c_res = requests.post(
            create_url,
            data={
                "media_type": "TEXT",
                "text": reply_text[:495],
                "reply_to_id": post_id,
                "access_token": THREADS_ACCESS_TOKEN,
            },
            timeout=20,
        )
        if c_res.ok:
            time.sleep(2)
            requests.post(
                publish_url,
                data={"creation_id": c_res.json()["id"], "access_token": THREADS_ACCESS_TOKEN},
                timeout=20,
            )
            print("💬 스레드 첫 댓글(애널리스트 코멘트) 등록 완료")

    return True


def check_upbit_listings(state):
    """업비트 공식 마켓 API에서 신규 상장 코인 감지 (텔레그램 전용)"""
    try:
        res = requests.get("[https://api.upbit.com/v1/market/all?isDetails=false](https://api.upbit.com/v1/market/all?isDetails=false)", timeout=20)
        res.raise_for_status()
        markets = res.json()
    except Exception as e:
        print(f"⚠️ 업비트 마켓 조회 실패: {_mask_secrets(e)}")
        return

    current_codes = [m["market"] for m in markets]
    known_codes = set(state.get("upbit_markets", []))

    if not known_codes:
        state["upbit_markets"] = current_codes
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
            f"🔗 <a href='[https://upbit.com/exchange?code=CRIX.UPBIT](https://upbit.com/exchange?code=CRIX.UPBIT).{code}'>업비트 거래소 바로가기</a>\n"
            f"{html.escape(DISCLAIMER_TEXT)}"
        )
        try:
            send_telegram(msg)
        except Exception as e:
            print(f"❌ 업비트 상장 알림 전송 실패 ({code}): {_mask_secrets(e)}")

    state["upbit_markets"] = current_codes


def check_listing_news(state):
    """업비트/빗썸/바이낸스 상장 속보 뉴스 수집 (텔레그램 전용)"""
    sent_links = state["links"]
    rss_url = f"[https://news.google.com/rss/search?q=](https://news.google.com/rss/search?q=){quote(LISTING_RSS_QUERY)}&hl=ko&gl=KR&ceid=KR:ko"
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
            tg_msg = (
                f"<b>🚨 [상장 속보] {html.escape(ko_title)}</b>\n\n"
                f"{html.escape(ai_summary)}\n\n"
                f"🔗 <a href='{link}'>기사 원문 보기</a>\n"
                f"{html.escape(DISCLAIMER_TEXT)}"
            )
            send_telegram(tg_msg)
            sent_links.append(link)
            count += 1
            time.sleep(5)
        except Exception as e:
            print(f"❌ 상장 속보 처리 오류 ({title}): {_mask_secrets(e)}")
            break


def run_3h_briefing(state):
    """3시간마다 누적된 뉴스를 통합 요약해 발행 (텔레그램 6회 / 스레드 3회 분리)"""
    now_kst = datetime.now(KST)
    slot_key = now_kst.strftime("%Y-%m-%d-%H")

    if now_kst.hour not in BRIEFING_HOURS_KST:
        print(f"⏰ 현재 {now_kst.hour}시(KST): 3시간 브리핑 시간 아님")
        return

    if state.get("last_briefing_slot") == slot_key:
        print(f"⏭️ {slot_key} 회차 브리핑 이미 완료됨")
        return

    recent_news = [item for item in state.get("recent_news", []) if isinstance(item, dict)]
    if not recent_news:
        print("📭 최근 3시간 동안 수집된 새 뉴스가 없어 브리핑을 건너뜁니다.")
        return

    img_path = f"temp_briefing_{slot_key}.png"
    try:
        briefing = generate_3h_briefing(recent_news)
        time_label = now_kst.strftime("%m.%d %H:00 KST")
        create_briefing_card(briefing["card_title"], briefing["card_points"], time_label, output_path=img_path)

        tg_caption = (
            f"<b>📊 [3시간 핵심 브리핑] {html.escape(briefing['card_title'])}</b>\n\n"
            f"{html.escape(briefing['thread_body'])}\n\n"
            f"💬 <b>애널리스트 코멘트</b>\n{html.escape(briefing['analyst_comment'])}\n\n"
            f"{html.escape(DISCLAIMER_TEXT)}"
        )
        send_telegram_photo(img_path, tg_caption)
        print("✅ 텔레그램 3시간 브리핑 전송 완료")

        if now_kst.hour in THREADS_BRIEFING_HOURS_KST:
            image_url = upload_image_to_github(img_path)
            footer = random.choice(THREADS_FOOTERS)
            threads_body = (
                f"📊 {briefing['card_title']}\n\n"
                f"{briefing['thread_body']}\n\n"
                f"{DISCLAIMER_TEXT}\n\n#암호화폐"
            )
            first_comment = f"💬 {briefing['analyst_comment']}\n\n{footer}"

            if send_threads_with_image(image_url, threads_body, reply_text=first_comment):
                print("✅ 스레드 3시간 브리핑(이미지+댓글) 업로드 완료")
        else:
            print(f"⏭️ 현재 {now_kst.hour}시(KST): 텔레그램만 발행 완료 (스레드 발행 시각: {THREADS_BRIEFING_HOURS_KST})")

        state["recent_news"] = []
        state["last_briefing_slot"] = slot_key

    except Exception as e:
        print(f"❌ 3시간 브리핑 처리 실패: {_mask_secrets(e)}")
    finally:
        if os.path.exists(img_path):
            os.remove(img_path)


def main():
    validate_required_env()
    state = load_state()
    sent_links = state["links"]

    # 1) 업비트 신규 마켓 상장 체크 (텔레그램 실시간)
    check_upbit_listings(state)

    # 2) 거래소 상장 속보 뉴스 체크 (텔레그램 실시간)
    check_listing_news(state)

    # 3) 일반 코인 뉴스 수집 (텔레그램 실시간 + 3시간 브리핑용 누적)
    tg_count = 0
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
                tg_msg = (
                    f"<b>📰 {html.escape(ko_title)}</b>\n\n"
                    f"{html.escape(ai_summary)}\n\n"
                    f"🔗 <a href='{link}'>기사 원문 보기</a>\n"
                    f"{html.escape(DISCLAIMER_TEXT)}"
                )
                send_telegram(tg_msg)
                tg_count += 1
                print(f"✅ 텔레그램 실시간 전송 완료: {ko_title}")

                state["recent_news"].append({
                    "title": ko_title,
                    "summary": ai_summary,
                })
                sent_links.append(link)
                time.sleep(5)
            except Exception as e:
                print(f"❌ 오류 발생 ({title}): {_mask_secrets(e)}")
                time.sleep(5)

    # 4) 3시간 간격 통합 브리핑 (텔레그램 6회 / 스레드 3회 분리 발행)
    run_3h_briefing(state)

    save_state(state)


if __name__ == "__main__":
    main()
