import asyncio
import datetime
import json
import os
import re
import textwrap
import edge_tts
import feedparser
import requests
import yfinance as yf
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as patches
from PIL import Image, ImageDraw, ImageFont
from moviepy.editor import AudioFileClip, ImageClip, concatenate_videoclips

# ================= 환경 및 폰트 자동 설정 =================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

if os.path.exists("C:/Windows/Fonts/malgunbd.ttf"):
    FONT_PATH = "C:/Windows/Fonts/malgunbd.ttf"
    plt.rcParams["font.family"] = "Malgun Gothic"
else:
    FONT_PATH = "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf"
    plt.rcParams["font.family"] = "NanumGothic"

plt.rcParams["axes.unicode_minus"] = False

VOICE = "ko-KR-InJoonNeural"  # 남성: InJoonNeural / 여성: SunHiNeural
TODAY_STR = datetime.datetime.now().strftime("%Y%m%d")
OUTPUT_VIDEO = f"coin_shorts_{TODAY_STR}.mp4"

RSS_URL = "https://news.google.com/rss/search?q=%EB%B9%84%ED%8A%B8%EC%BD%94%EC%9D%B8+OR+%EC%95%94%ED%98%B8%ED%99%94%ED%8F%90+OR+%EA%B0%80%EC%83%81%EC%9E%90%EC%82%B0&hl=ko&gl=KR&ceid=KR:ko"
# ==========================================================

W, H = 1080, 1920
BG_COLOR = (9, 15, 28, 255)
CARD_BG = (16, 25, 44, 255)
CYAN = (56, 189, 248, 255)
BLUE_DOWN = (59, 130, 246, 255)
GREEN_UP = (16, 185, 129, 255)
AMBER = (245, 158, 11, 255)
WHITE = (248, 250, 252, 255)
YELLOW = (253, 224, 71, 255)
GRAY = (148, 163, 184, 255)


def fetch_coin_data(ticker, name):
    """yfinance로 최근 12일 실제 코인 캔들/거래량 데이터 수집"""
    print(f"📊 {name}({ticker}) 실시간 차트 데이터 수집 중...")
    df = yf.download(ticker, period="1mo", interval="1d", progress=False)
    if df.empty:
        raise RuntimeError(f"{name} 데이터를 가져오지 못했습니다.")

    if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df.columns = df.columns.get_level_values(0)

    df = df.dropna().tail(12)
    ohlc = [
        (float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"]))
        for _, r in df.iterrows()
    ]
    volumes = [float(r["Volume"]) for _, r in df.iterrows()]

    last_close = ohlc[-1][3]
    prev_close = ohlc[-2][3] if len(ohlc) >= 2 else last_close
    pct_change = ((last_close - prev_close) / prev_close) * 100 if prev_close else 0.0

    return {
        "name": name,
        "ohlc": ohlc,
        "volumes": volumes,
        "last_close": last_close,
        "pct_change": pct_change,
    }


def fetch_latest_headlines(limit=6):
    """구글 뉴스 RSS에서 최신 코인 기사 제목 수집"""
    print("📰 최신 코인 뉴스 수집 중...")
    feed = feedparser.parse(RSS_URL)
    return [entry.get("title", "") for entry in feed.entries[:limit] if entry.get("title")]


def get_gemini_model():
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
    res = requests.get(url, timeout=20)
    res.raise_for_status()
    models = [
        m["name"] for m in res.json().get("models", [])
        if "generateContent" in m.get("supportedGenerationMethods", [])
        and "flash" in m["name"].lower()
        and "tts" not in m["name"].lower()
        and "image" not in m["name"].lower()
        and "thinking" not in m["name"].lower()
    ]
    models.sort(key=lambda x: (0 if "3.1-flash-lite" in x.lower() else 1, x))
    return models[0]


def generate_script_with_gemini(btc_data, eth_data, headlines):
    """실시간 BTC/ETH 시세 + 뉴스 헤드라인으로 4슬라이드 대본/자막/업로드 문구 JSON 자동 생성"""
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")

    print("🤖 Gemini로 오늘의 코인 숏폼 대본 및 업로드 문구 생성 중...")
    model_name = get_gemini_model()
    url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={GEMINI_API_KEY}"

    news_text = "\n".join(f"- {h}" for h in headlines)
    prompt = f"""
    너는 암호화폐 숏폼 전문 PD야. 아래 오늘의 실제 코인 시세와 최신 뉴스를 바탕으로 40초 내외 숏폼 대본과 SNS 업로드용 문구를 JSON으로 작성해 줘.
    반드시 순수 JSON만 출력하고 마크다운 코드블록(```)은 쓰지 마.

    [실시간 시세]
    - 비트코인(BTC): ${btc_data['last_close']:,.0f} ({btc_data['pct_change']:+.2f}%)
    - 이더리움(ETH): ${eth_data['last_close']:,.0f} ({eth_data['pct_change']:+.2f}%)

    [최신 코인 뉴스 헤드라인]
    {news_text}

    [출력 JSON 형식]
    {{
      "compare_headline": "15자 이내 핵심 제목",
      "compare_sub": "22자 이내 부제목",
      "compare_narration": "1문장 자연스러운 한국어 오프닝 멘트",
      "compare_subtitles": ["짧은 자막1", "짧은 자막2"],
      "btc_sub": "비트코인 1줄 요약 (22자 이내)",
      "btc_narration": "비트코인 흐름 설명 1~2문장",
      "btc_subtitles": ["짧은 자막1", "짧은 자막2"],
      "eth_sub": "이더리움 1줄 요약 (22자 이내)",
      "eth_narration": "이더리움 흐름 설명 1~2문장",
      "eth_subtitles": ["짧은 자막1", "짧은 자막2"],
      "top_news": [
        {{"badge": "4글자이내", "title": "22자 이내 뉴스 제목", "desc": "25자 이내 1줄 요약"}},
        {{"badge": "4글자이내", "title": "22자 이내 뉴스 제목", "desc": "25자 이내 1줄 요약"}},
        {{"badge": "4글자이내", "title": "22자 이내 뉴스 제목", "desc": "25자 이내 1줄 요약"}}
      ],
      "news_narration": "오늘 코인 핵심 뉴스 3가지를 빠르게 짚고 마지막에 '실시간 코인 속보와 상장 알림은 프로필 링크 텔레그램에서 확인하세요.'로 마무리",
      "news_subtitles": ["짧은 자막1", "짧은 자막2", "실시간 속보·상장 알림은 프로필 링크 텔레그램!"],
      "upload_title": "네이버 클립/유튜브 쇼츠용 클릭을 부르는 후킹 제목 (35자 이내, 이모지 1개 포함)",
      "upload_desc": "오늘 시황 2줄 핵심 요약 + '⚡ 실시간 코인 속보·상장 알림은 프로필 링크 텔레그램에서 확인하세요!'",
      "upload_hashtags": "#비트코인 #이더리움 #코인뉴스 #가상자산 #암호화폐 #코인시황"
    }}
    """
    res = requests.post(url, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=45)
    res.raise_for_status()
    raw = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
    return json.loads(raw)


async def generate_voice(text, output_path):
    communicate = edge_tts.Communicate(text, VOICE, rate="+12%")
    await communicate.save(output_path)


def render_pro_candlestick_chart(output_path, market_data):
    ohlc_data = market_data["ohlc"]
    volumes = market_data["volumes"]
    pct = market_data["pct_change"]
    accent_color = "#10B981" if pct >= 0 else "#3B82F6"

    fig = plt.figure(figsize=(9.2, 7.6), dpi=100, facecolor="#10192C")
    gs = fig.add_gridspec(4, 1, hspace=0.08)
    ax_price = fig.add_subplot(gs[:3, 0])
    ax_vol = fig.add_subplot(gs[3, 0], sharex=ax_price)

    for ax in (ax_price, ax_vol):
        ax.set_facecolor("#10192C")
        ax.tick_params(colors="#94A3B8", labelsize=12)
        ax.yaxis.tick_right()
        ax.grid(True, color="#1E293B", linestyle="--", linewidth=0.9, alpha=0.8)
        for spine in ax.spines.values():
            spine.set_color("#1E293B")

    closes = [c[3] for c in ohlc_data]
    x_vals = list(range(len(ohlc_data)))
    price_range = max(closes) - min(closes) or 1.0

    for i, (o, h, l, c) in enumerate(ohlc_data):
        color = "#10B981" if c >= o else "#3B82F6"
        ax_price.plot([i, i], [l, h], color=color, linewidth=2.2, zorder=3)
        body_bottom = min(o, c)
        body_height = max(abs(c - o), price_range * 0.015)
        rect = patches.Rectangle((i - 0.32, body_bottom), 0.64, body_height, facecolor=color, edgecolor=color, zorder=4)
        ax_price.add_patch(rect)
        ax_vol.bar(i, volumes[i], width=0.62, color=color, alpha=0.55, zorder=3)

    ma = [sum(closes[max(0, i - 2):i + 1]) / len(closes[max(0, i - 2):i + 1]) for i in range(len(closes))]
    ax_price.plot(x_vals, ma, color="#F59E0B", linewidth=2.4, alpha=0.9, zorder=5)

    last_close = closes[-1]
    ax_price.axhline(last_close, color=accent_color, linestyle="--", linewidth=1.8, alpha=0.8, zorder=2)
    ax_price.scatter([x_vals[-1]], [last_close], color=accent_color, s=110, edgecolors="white", linewidth=2, zorder=7)
    ax_price.text(
        x_vals[-1] - 0.3, last_close,
        f"${last_close:,.0f} ({pct:+.2f}%)",
        color="white", fontsize=13, fontweight="bold", ha="right", va="center",
        bbox=dict(facecolor=accent_color, edgecolor="none", boxstyle="round,pad=0.35"),
        zorder=7,
    )

    ax_price.set_xlim(-0.8, len(ohlc_data) - 0.2)
    plt.setp(ax_price.get_xticklabels(), visible=False)
    ax_vol.set_xticks([])
    ax_vol.set_yticks([])
    ax_vol.set_ylabel("VOL", color="#64748B", fontsize=10, fontweight="bold")

    plt.tight_layout(pad=1.2)
    plt.savefig(output_path, facecolor=fig.get_facecolor())
    plt.close(fig)


def draw_base_slide(tag, headline, sub):
    img = Image.new("RGBA", (W, H), BG_COLOR)
    draw = ImageDraw.Draw(img)

    tag_font = ImageFont.truetype(FONT_PATH, 30)
    title_font = ImageFont.truetype(FONT_PATH, 60)
    sub_font = ImageFont.truetype(FONT_PATH, 34)
    footer_font = ImageFont.truetype(FONT_PATH, 30)

    draw.rounded_rectangle([80, 140, 580, 205], radius=12, fill=(18, 42, 74, 255), outline=CYAN, width=2)
    draw.text((105, 154), tag, font=tag_font, fill=CYAN)
    draw.text((80, 250), headline, font=title_font, fill=WHITE)
    draw.text((80, 345), sub, font=sub_font, fill=GRAY)

    draw.rounded_rectangle([80, 1710, 1000, 1795], radius=16, fill=(12, 26, 52, 255), outline=CYAN, width=2)
    draw.text((120, 1735), "⚡ 실시간 코인 속보 · 상장 알림 → 프로필 링크 텔레그램", font=footer_font, fill=CYAN)

    return img, draw


def draw_compare_dashboard(draw, btc_data, eth_data):
    big_font = ImageFont.truetype(FONT_PATH, 78)
    label_font = ImageFont.truetype(FONT_PATH, 40)
    desc_font = ImageFont.truetype(FONT_PATH, 36)

    btc_color = GREEN_UP if btc_data["pct_change"] >= 0 else BLUE_DOWN
    eth_color = GREEN_UP if eth_data["pct_change"] >= 0 else BLUE_DOWN

    # 비트코인 카드
    draw.rounded_rectangle([80, 480, 515, 1240], radius=26, fill=CARD_BG, outline=btc_color, width=3)
    draw.text((125, 540), "BTC 비트코인", font=label_font, fill=btc_color)
    draw.text((125, 695), f"{btc_data['pct_change']:+.2f}%", font=big_font, fill=btc_color)
    draw.text((125, 845), f"${btc_data['last_close']:,.0f}", font=desc_font, fill=WHITE)
    btc_status = "▲ 상승 흐름" if btc_data["pct_change"] >= 0 else "▼ 하락 흐름"
    draw.rounded_rectangle([125, 1050, 470, 1135], radius=14, fill=(20, 35, 65, 255), outline=btc_color, width=2)
    draw.text((175, 1072), btc_status, font=label_font, fill=btc_color)

    # 이더리움 카드
    draw.rounded_rectangle([565, 480, 1000, 1240], radius=26, fill=CARD_BG, outline=eth_color, width=3)
    draw.text((610, 540), "ETH 이더리움", font=label_font, fill=eth_color)
    draw.text((610, 695), f"{eth_data['pct_change']:+.2f}%", font=big_font, fill=eth_color)
    draw.text((610, 845), f"${eth_data['last_close']:,.0f}", font=desc_font, fill=WHITE)
    eth_status = "▲ 강세 흐름" if eth_data["pct_change"] >= 0 else "▼ 약세 흐름"
    draw.rounded_rectangle([610, 1050, 955, 1135], radius=14, fill=(20, 35, 65, 255), outline=eth_color, width=2)
    draw.text((660, 1072), eth_status, font=label_font, fill=eth_color)


def draw_news_cards(draw, news_list):
    badge_font = ImageFont.truetype(FONT_PATH, 28)
    num_font = ImageFont.truetype(FONT_PATH, 32)
    title_font = ImageFont.truetype(FONT_PATH, 38)
    desc_font = ImageFont.truetype(FONT_PATH, 29)
    colors = [AMBER, CYAN, GREEN_UP]

    start_y, card_h, gap = 465, 285, 28
    for idx, item in enumerate(news_list[:3]):
        y1 = start_y + idx * (card_h + gap)
        y2 = y1 + card_h
        accent = colors[idx % len(colors)]

        draw.rounded_rectangle([80, y1, 1000, y2], radius=22, fill=CARD_BG, outline=(45, 65, 100, 255), width=2)
        draw.rounded_rectangle([80, y1, 96, y2], radius=8, fill=accent)

        draw.text((125, y1 + 26), f"0{idx + 1}", font=num_font, fill=accent)
        draw.rounded_rectangle([185, y1 + 22, 355, y1 + 66], radius=10, fill=(25, 40, 68, 255), outline=accent, width=2)
        draw.text((205, y1 + 28), item["badge"], font=badge_font, fill=accent)

        wrapped_title = "\n".join(textwrap.wrap(item["title"], width=23)[:2])
        draw.multiline_text((125, y1 + 88), wrapped_title, font=title_font, fill=WHITE, spacing=10)
        draw.text((125, y2 - 58), f"• {item['desc'][:28]}", font=desc_font, fill=GRAY)


def add_bottom_subtitle(base_rgba, subtitle_text):
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    sub_font = ImageFont.truetype(FONT_PATH, 42)

    bbox = draw.textbbox((0, 0), subtitle_text, font=sub_font)
    text_w, text_h = bbox[2] - bbox[0], bbox[3] - bbox[1]

    pad_x, pad_y = 40, 22
    box_w = min(text_w + pad_x * 2, W - 80)
    box_x1, box_y1 = (W - box_w) // 2, 1490
    draw.rounded_rectangle([box_x1, box_y1, box_x1 + box_w, box_y1 + text_h + pad_y * 2], radius=18, fill=(0, 0, 0, 215))
    draw.text(((W - text_w) // 2, box_y1 + pad_y - 4), subtitle_text, font=sub_font, fill=YELLOW)

    return Image.alpha_composite(base_rgba, overlay).convert("RGB")


def send_video_to_telegram(video_path, script):
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        print("ℹ️ 텔레그램 토큰/채팅ID 미설정 — 로컬 저장만 완료했습니다.")
        return

    title = script.get("upload_title", f"[{TODAY_STR}] 오늘의 코인 시황 요약")
    desc = script.get("upload_desc", "오늘 비트코인·이더리움 흐름과 핵심 뉴스 3가지를 40초 만에 확인하세요.")
    tags = script.get("upload_hashtags", "#비트코인 #이더리움 #코인뉴스 #가상자산 #코인시황")

    caption = (
        f"🎬 [{TODAY_STR}] 코인 숏폼 도착!\n\n"
        f"📌 복붙용 제목\n{title}\n\n"
        f"📝 복붙용 설명\n{desc}\n\n"
        f"🏷️ 복붙용 해시태그\n{tags}"
    )[:1000]

    print("📤 텔레그램으로 영상 및 복붙용 문구 전송 중...")
    url = f"[https://api.telegram.org/bot](https://api.telegram.org/bot){TELEGRAM_BOT_TOKEN}/sendVideo"
    with open(video_path, "rb") as video_file:
        res = requests.post(
            url,
            data={
                "chat_id": TELEGRAM_CHAT_ID,
                "caption": caption,
            },
            files={"video": video_file},
            timeout=120,
        )
    res.raise_for_status()
    print("✅ 텔레그램 영상 전송 완료!")


def main():
    # 1) 실시간 코인 시세 & 뉴스 수집
    btc_data = fetch_coin_data("BTC-USD", "Bitcoin")
    eth_data = fetch_coin_data("ETH-USD", "Ethereum")
    headlines = fetch_latest_headlines(limit=6)

    # 2) Gemini로 대본·자막·업로드 문구 자동 생성
    script = generate_script_with_gemini(btc_data, eth_data, headlines)

    # 3) 실제 캔들차트 렌더링
    render_pro_candlestick_chart("chart_btc_live.png", btc_data)
    render_pro_candlestick_chart("chart_eth_live.png", eth_data)

    slides = [
        {
            "id": 1, "type": "compare",
            "tag": f"COIN NEWS · {TODAY_STR}",
            "headline": script["compare_headline"],
            "sub": script["compare_sub"],
            "narration": script["compare_narration"],
            "subtitles": script["compare_subtitles"],
        },
        {
            "id": 2, "type": "btc_chart",
            "tag": "BITCOIN · BTC/USD LIVE",
            "headline": f"BTC ${btc_data['last_close']:,.0f} ({btc_data['pct_change']:+.2f}%)",
            "sub": script["btc_sub"],
            "narration": script["btc_narration"],
            "subtitles": script["btc_subtitles"],
        },
        {
            "id": 3, "type": "eth_chart",
            "tag": "ETHEREUM · ETH/USD LIVE",
            "headline": f"ETH ${eth_data['last_close']:,.0f} ({eth_data['pct_change']:+.2f}%)",
            "sub": script["eth_sub"],
            "narration": script["eth_narration"],
            "subtitles": script["eth_subtitles"],
        },
        {
            "id": 4, "type": "news",
            "tag": "COIN NEWS · 오늘의 주요 뉴스",
            "headline": "놓치면 안 될 코인 뉴스 3선",
            "sub": "오늘 크립토 시장을 움직인 핵심 이슈 정리",
            "narration": script["news_narration"],
            "subtitles": script["news_subtitles"],
        },
    ]

    slide_clips = []
    for s in slides:
        audio_path = f"coin_slide_{s['id']}.mp3"
        asyncio.run(generate_voice(s["narration"], audio_path))
        audio = AudioFileClip(audio_path)
        total_dur = audio.duration + 0.25

        img, draw = draw_base_slide(s["tag"], s["headline"], s["sub"])
        if s["type"] == "compare":
            draw_compare_dashboard(draw, btc_data, eth_data)
        elif s["type"] == "btc_chart":
            chart_img = Image.open("chart_btc_live.png").convert("RGBA")
            img.paste(chart_img, (80, 460), chart_img)
        elif s["type"] == "eth_chart":
            chart_img = Image.open("chart_eth_live.png").convert("RGBA")
            img.paste(chart_img, (80, 460), chart_img)
        elif s["type"] == "news":
            draw_news_cards(draw, script["top_news"])

        subtitles = s["subtitles"] or [s["headline"]]
        total_chars = sum(len(t) for t in subtitles) or 1
        sub_clips = []
        for idx, sub_text in enumerate(subtitles):
            frame_path = f"coin_slide_{s['id']}_sub_{idx}.png"
            add_bottom_subtitle(img, sub_text).save(frame_path)
            sub_dur = total_dur * (len(sub_text) / total_chars)
            sub_clips.append(ImageClip(frame_path).set_duration(sub_dur))

        slide_clips.append(concatenate_videoclips(sub_clips, method="compose").set_audio(audio))

    final_video = concatenate_videoclips(slide_clips, method="compose")
    final_video.write_videofile(OUTPUT_VIDEO, fps=24, codec="libx264", audio_codec="aac")
    final_video.close()
    print(f"✅ 오늘의 코인 자동화 숏폼 완성: {OUTPUT_VIDEO}")

    # 4) 텔레그램으로 MP4 + 복붙용 캡션 전송
    send_video_to_telegram(OUTPUT_VIDEO, script)


if __name__ == "__main__":
    main()
