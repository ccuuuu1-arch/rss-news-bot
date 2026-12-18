import os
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
    "https://news.google.com/rss/search?q=%EB%B9%84%ED%8A%B8%EC%BD%94%EC%9D%B8+OR+%EC%95%94%ED%98%B8%ED%99%94%ED%8F%90+OR+%EA%B0%80%EC%83%81%EC%9E%90%EC%82%B0&hl=ko&gl=KR&ceid=KR:ko",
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

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()

THREADS_ACCESS_TOKEN = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "").strip()

THREADS_FOOTERS = [
    "🚨 기사 뜨기 전에 업비트 API로 신규 상장 바로 쏴주는 무료 텔레그램 → 프로필 링크",
    "⚡ 업비트 신규 상장 1분 컷 자동 감지 + 실시간 코인 속보는 프로필 링크 무료 텔레그램에서 확인하세요.",
    "📌 거래소 상장 직후 급등 놓치기 싫다면? 업비트 공식 API 연동 상장 알림 봇은 프로필 링크에 있습니다.",
    "🔔 실시간 가상자산 속보와 업비트·바이낸스 상장 알림은 프로필 링크 무료 텔레그램에 가장 먼저 올라옵니다.",
]
# ========================================

_CACHED_MODELS = []
KST = timezone(timedelta(hours=9))


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                return {"links": data, "upbit_markets": [], "recent_news": [], "last_briefing_slot": ""}
            return {
                "links": data.get("links", []),
                "upbit_markets": data.get("upbit_markets", []),
                "recent_news": data.get("recent_news", []),
                "last_briefing_slot": data.get("last_briefing_slot", ""),
            }
    return {"links": [], "upbit_markets": [], "recent_news": [], "last_briefing_slot": ""}


def save_state(state):
    state["links"] = state["links"][-300:]
    state["recent_news"] = state["recent_news"][-30:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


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
        url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={GEMINI_API_KEY}"
        for attempt in range(2):  # 429 발생 시 1회 대기 후 재시도
            try:
                res = requests.post(url, json=payload, timeout=45)
                if res.status_code == 429:
                    print(f"⏳ {model_name} 요청 한도(429) 초과, 20초 대기 후 재시도...")
                    time.sleep(20)
                    continue
                res.raise_for_status()
                return res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
            except Exception as e:
                last_err = e
                print(f"⚠️ {model_name} 실패, 다음 모델 시도: {e}")
                time.sleep(3)
                break
    raise last_err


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
    news_text = "\n".join([f"- {n['title']}: {n['summary']}" for n in recent_news])
    prompt = f"""
    너는 SNS 바이럴에 능통한 가상자산 애널리스트이자 COIN NEWS 에디터야.
    아래는 최근 3시간 동안 수집된 가상자산 뉴스 목록이야.
    중복 내용은 합치고 가장 중요한 핵심 이슈 3가지만 추려서 반드시 아래 JSON 형식으로만 답해 줘. 마크다운 기호(*, # 등)는 쓰지 마.

    [작성 규칙]
    1. card_title: "비트코인 약보합세" 같은 밋밋한 신문 제목은 절대 금지. 스크롤을 멈추게 만드는 질문형·숫자형·대비형 훅(Hook)으로 16자 이내 작성.
       (좋은 예: "비트코인 반등, 찐반등일까?", "해킹 96억 달러, 코인 괜찮나?", "4.7만 달러 공방, 지금 살까?")
    2. card_points: 각 항목 30자 이내로 핵심 수치나 키워드가 드러나게 한 줄 정리.
    3. thread_body:
       - 1~3번 번호로 핵심 이슈를 간결하게 정리
       - 맨 마지막 줄에는 팔로워들이 찬반이나 본인 포지션을 댓글로 남기고 싶게 만드는 구체적인 양자택일형 질문 1줄 추가 (예: "지금 자리, 분할 매수 vs 추가 하락 대기 여러분의 선택은?")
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
    return json.loads(raw_json)


def create_briefing_card(card_title, card_points, time_label, output_path="briefing.png"):
    """다크 네이비 핀테크 스타일 1080x1080 요약 카드 이미지 생성"""
    W, H = 1080, 1080
    img = Image.new("RGB", (W, H), "#0B1120")
    draw = ImageDraw.Draw(img)

    # 한글 폰트 로드 (Ubuntu GitHub Actions 기준 NanumGothic)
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

    # 상단 포인트 라인 & 배지
    draw.rectangle([(0, 0), (W, 14)], fill="#38BDF8")
    draw.rounded_rectangle([(80, 80), (350, 138)], radius=12, fill="#1E293B", outline="#38BDF8", width=2)
    draw.text((108, 92), "COIN BRIEFING", font=font_badge, fill="#38BDF8")
    draw.text((380, 95), time_label, font=font_time, fill="#94A3B8")

    # 메인 제목 (자동 줄바꿈)
    y = 195
    for line in textwrap.wrap(card_title, width=15):
        draw.text((80, y), line, font=font_title, fill="#F8FAFC")
        y += 78

    # 구분선
    y += 20
    draw.line([(80, y), (W - 80, y)], fill="#334155", width=2)
    y += 50

    # 핵심 3가지 포인트 카드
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

    # 하단 워터마크
    draw.text((80, H - 85), "COIN NEWS  |  3시간 핵심 시황 요약", font=font_footer, fill="#64748B")
    img.save(output_path)
    return output_path


def upload_image_to_github(local_file_path, repo_path="images/coin_briefing.png"):
    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
        raise RuntimeError("GITHUB_TOKEN 또는 GITHUB_REPOSITORY 환경변수가 없습니다.")

    url = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/contents/{repo_path}"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }

    res_get = requests.get(url, headers=headers, timeout=15)
    sha = res_get.json().get("sha") if res_get.status_code == 200 else None

    with open(local_file_path, "rb") as f:
        content_b64 = base64.b64encode(f.read()).decode("utf-8")

    data = {
        "message": f"Update coin briefing image {datetime.now(KST).strftime('%Y-%m-%d %H:%M')}",
        "content": content_b64,
    }
    if sha:
        data["sha"] = sha

    res_put = requests.put(url, headers=headers, json=data, timeout=20)
    res_put.raise_for_status()

    ts = int(time.time())
    return f"https://raw.githubusercontent.com/{GITHUB_REPOSITORY}/main/{repo_path}?t={ts}"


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


def send_telegram_photo(image_path, caption):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    with open(image_path, "rb") as photo:
        res = requests.post(
            url,
            data={"chat_id": CHAT_ID, "caption": caption[:1000], "parse_mode": "HTML"},
            files={"photo": photo},
            timeout=30,
        )
    res.raise_for_status()


def send_threads_with_image(image_url, text, reply_text=None):
    if not THREADS_ACCESS_TOKEN:
        print("⚠️ 스레드 토큰이 없어 스레드 업로드를 건너뜁니다.")
        return False

    create_url = "https://graph.threads.net/v1.0/me/threads"
    publish_url = "https://graph.threads.net/v1.0/me/threads_publish"

    # 1) 이미지 컨테이너 생성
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
        raise RuntimeError(f"이미지 컨테이너 생성 실패: {create_res.text}")

    creation_id = create_res.json()["id"]
    time.sleep(5)  # 메타 서버 이미지 처리 대기

    # 2) 본문 발행
    publish_res = requests.post(
        publish_url,
        data={"creation_id": creation_id, "access_token": THREADS_ACCESS_TOKEN},
        timeout=20,
    )
    if not publish_res.ok:
        raise RuntimeError(f"게시 발행 실패: {publish_res.text}")

    post_id = publish_res.json().get("id")

    # 3) 첫 댓글(애널리스트 코멘트) 등록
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
        except Exception as e:
            print(f"❌ 업비트 상장 알림 전송 실패 ({code}): {e}")

    state["upbit_markets"] = current_codes


def check_listing_news(state):
    """업비트/빗썸/바이낸스 상장 속보 뉴스 수집 (텔레그램 전용)"""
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
            tg_msg = (
                f"<b>🚨 [상장 속보] {html.escape(ko_title)}</b>\n\n"
                f"{html.escape(ai_summary)}\n\n"
                f"🔗 <a href='{link}'>기사 원문 보기</a>"
            )
            send_telegram(tg_msg)
            sent_links.append(link)
            count += 1
            time.sleep(5)
        except Exception as e:
            print(f"❌ 상장 속보 처리 오류 ({title}): {e}")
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

    recent_news = state.get("recent_news", [])
    if not recent_news:
        print("📭 최근 3시간 동안 수집된 새 뉴스가 없어 브리핑을 건너뜁니다.")
        return

    try:
        briefing = generate_3h_briefing(recent_news)
        time_label = now_kst.strftime("%m.%d %H:00 KST")
        img_path = create_briefing_card(briefing["card_title"], briefing["card_points"], time_label)

        # 1) 텔레그램에 카드 이미지 + 브리핑 전송 (하루 6회)
        tg_caption = (
            f"<b>📊 [3시간 핵심 브리핑] {html.escape(briefing['card_title'])}</b>\n\n"
            f"{html.escape(briefing['thread_body'])}\n\n"
            f"💬 <b>애널리스트 코멘트</b>\n{html.escape(briefing['analyst_comment'])}"
        )
        send_telegram_photo(img_path, tg_caption)
        print("✅ 텔레그램 3시간 브리핑 전송 완료")

        # 2) 스레드 발행은 지정된 핵심 시간대(8, 17, 23시)에만 실행 (하루 3회)
        if now_kst.hour in THREADS_BRIEFING_HOURS_KST:
            image_url = upload_image_to_github(img_path)
            footer = random.choice(THREADS_FOOTERS)
            threads_body = f"📊 {briefing['card_title']}\n\n{briefing['thread_body']}\n\n#암호화폐"
            first_comment = f"💬 {briefing['analyst_comment']}\n\n{footer}"

            if send_threads_with_image(image_url, threads_body, reply_text=first_comment):
                print("✅ 스레드 3시간 브리핑(이미지+댓글) 업로드 완료")
        else:
            print(f"⏭️ 현재 {now_kst.hour}시(KST): 텔레그램만 발행 완료 (스레드 발행 시각: {THREADS_BRIEFING_HOURS_KST})")

        # 발행 완료 후 누적 리스트 초기화
        state["recent_news"] = []
        state["last_briefing_slot"] = slot_key

    except Exception as e:
        print(f"❌ 3시간 브리핑 처리 실패: {e}")


def main():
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
                    f"🔗 <a href='{link}'>기사 원문 보기</a>"
                )
                send_telegram(tg_msg)
                tg_count += 1
                print(f"✅ 텔레그램 실시간 전송 완료: {ko_title}")

                # 3시간 브리핑용으로 누적 저장
                state["recent_news"].append({
                    "title": ko_title,
                    "summary": ai_summary,
                })
                sent_links.append(link)
                time.sleep(5)
            except Exception as e:
                print(f"❌ 오류 발생 ({title}): {e}")
                time.sleep(5)

    # 4) 3시간 간격 통합 브리핑 (텔레그램 6회 / 스레드 3회 분리 발행)
    run_3h_briefing(state)

    save_state(state)


if __name__ == "__main__":
    main()
