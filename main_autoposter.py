import os
import json
import argparse
import base64
import requests
import datetime
import re
import html
import hmac
import hashlib
import random
from urllib.parse import quote
from io import BytesIO
from PIL import Image
from openai import OpenAI
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from youtube_transcript_api import YouTubeTranscriptApi
from bs4 import BeautifulSoup

# ==========================================
# 1. 설정 및 API 키 로드
# ==========================================
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
XAI_API_KEY = os.environ.get("XAI")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
# 🌟 [v4] 본문/대본 생성을 GPT-4o에서 Gemini로 교체(비용 절감) — gemini-3.7-flash(기본, 최신
# 프로모션가) 실패 시 gemini-3.5-flash(안정판)로 자동 폴백.
GEMINI_MODEL_PRIMARY = "gemini-3.8-flash"
GEMINI_MODEL_FALLBACK = "gemini-3.5-flash-lite"
GOOGLE_OAUTH_TOKEN_STR = os.environ.get("GOOGLE_TOKEN")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")

TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY")
NAVER_CLIENT_ID = os.environ.get("NAVER_CLIENT_ID")
NAVER_CLIENT_SECRET = os.environ.get("NAVER_CLIENT_SECRET")
YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY")

COUPANG_ACCESS_KEY = os.environ.get("COUPANG_ACCESS_KEY")
COUPANG_SECRET_KEY = os.environ.get("COUPANG_SECRET_KEY")
COUPANG_DOMAIN = "https://api-gateway.coupang.com"

BLOG_REGISTRY = {
    "it": os.environ.get("IT_BLOG_ID"),
    "food": os.environ.get("FOOD_BLOG_ID"),
    "news": os.environ.get("NEWS_BLOG_ID"),
    "stock": os.environ.get("STOCK_BLOG_ID"),
    "travel": os.environ.get("TRAVEL_BLOG_ID")
}

gpt_client = OpenAI(api_key=OPENAI_API_KEY)
xai_client = OpenAI(api_key=XAI_API_KEY, base_url="https://api.x.ai/v1")
SCOPES = ['https://www.googleapis.com/auth/blogger']


def _call_gemini_text(system_prompt, user_content, temperature=0.8, max_output_tokens=4096):
    """🌟 [v4] gpt_client.chat.completions.create()를 대체하는 Gemini 버전 — 시스템/유저 프롬프트를
    Gemini의 systemInstruction/contents로 매핑. gemini-3.7-flash(기본) 실패 시
    gemini-3.5-flash(안정판)로 자동 폴백. thinkingBudget=0 필수 — 실측 결과 켜두면 숨은 사고
    토큰이 콜당 수백~수천개까지 나와 비용이 10배 이상 뛰는 걸 확인했음(꺼도 품질 저하 없음)."""
    last_error = "알 수 없는 오류"
    for model in (GEMINI_MODEL_PRIMARY, GEMINI_MODEL_FALLBACK):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        payload = {
            "contents": [{"parts": [{"text": user_content}]}],
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_output_tokens,
                                  **({} if "lite" in model else {"thinkingConfig": {"thinkingBudget": 0}})},
        }
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        try:
            res = requests.post(url, json=payload, timeout=120)
            res.raise_for_status()
            data = res.json()
            # 응답이 여러 part로 쪼개져 올 때가 있어(예: "```json" 한 줄만 첫 part) 전부 이어붙인다
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
            return text.strip()
        except Exception as e:
            last_error = f"[{model}] {e}"
            print(f"⚠️ Gemini 텍스트 생성 실패: {last_error}")
    raise RuntimeError(f"Gemini 텍스트 생성 전부 실패: {last_error}")

def send_telegram(text):
    if not (TELEGRAM_TOKEN and CHAT_ID):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      data={"chat_id": CHAT_ID, "text": text}, timeout=15)
    except Exception as e:
        print(f"⚠️ 텔레그램 알림 실패: {e}")


# ==========================================
# 2. 이중 방어 쌍끌이 뉴스 검색 엔진 (최신성 강제)
# ==========================================
def fetch_reference_content(url):
    if not url: return "", "", ""
    if "youtube.com" in url or "youtu.be" in url:
        try:
            video_id = url.split("/")[-1].split("?")[0] if "youtu.be" in url else re.search(r"v=([a-zA-Z0-9_-]+)", url).group(1)
            # [FIX] youtube-transcript-api 1.x부터 get_transcript() 클래스메서드가 제거됨 -> 인스턴스 fetch()로 교체
            transcript_list = YouTubeTranscriptApi().fetch(video_id, languages=['ko', 'en']).to_raw_data()
            transcript_text = " ".join([item['text'] for item in transcript_list])
            return f"[유튜브 스크립트]:\n{transcript_text[:4000]}", "유튜브 분석", url
        except:
            return "자막 추출 실패", "유튜브", url

    if TAVILY_API_KEY:
        try:
            payload = {"api_key": TAVILY_API_KEY, "query": url, "search_depth": "advanced", "include_raw_content": True}
            res = requests.post("https://api.tavily.com/search", json=payload, timeout=20)
            if res.status_code == 200:
                data = res.json()
                if data.get("results"):
                    content = data["results"][0].get("raw_content") or data["results"][0].get("content")
                    return content[:4000], data["results"][0].get("title", "참고 기사"), url
        except Exception as e:
            print(f"URL 추출 에러: {e}")
    return "", "", url


def fetch_youtube_trending_topic(category):
    """[NEW] 카테고리 관련 유튜브 인기 영상을 검색해서 자막 기반 소재를 뽑는다 (뉴스 검색과 이중화)."""
    if not YOUTUBE_API_KEY:
        return "", "", ""
    queries = {
        "news": "오늘 사회 이슈", "it": "IT 신기술 리뷰", "stock": "오늘 주식 시황 분석",
        "food": "맛집 먹방 리뷰", "travel": "국내 여행 브이로그"
    }
    query = queries.get(category, "오늘 이슈")
    try:
        youtube = build("youtube", "v3", developerKey=YOUTUBE_API_KEY)
        published_after = (datetime.datetime.utcnow() - datetime.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        res = youtube.search().list(
            part="snippet", q=query, type="video", order="viewCount",
            publishedAfter=published_after, regionCode="KR", relevanceLanguage="ko", maxResults=5
        ).execute()
        for item in res.get("items", []):
            video_id = item["id"]["videoId"]
            title = item["snippet"]["title"]
            try:
                # [FIX] youtube-transcript-api 1.x 인스턴스 fetch() API로 교체 (get_transcript()는 제거됨)
                transcript = YouTubeTranscriptApi().fetch(video_id, languages=["ko", "en"]).to_raw_data()
                text = " ".join(t["text"] for t in transcript)[:4000]
            except Exception:
                text = item["snippet"].get("description", "")[:2000]
            if len(text) > 200:
                url = f"https://www.youtube.com/watch?v={video_id}"
                print(f"✅ [YouTube] 인기영상 소재 확보: {title}")
                return f"[유튜브 인기영상 스크립트]:\n{text}", title, url
    except Exception as e:
        print(f"⚠️ 유튜브 트렌드 검색 에러: {e}")
    return "", "", ""


def _text_trigrams(text):
    t = re.sub(r"\s+", "", text or "")
    return {t[i:i + 3] for i in range(len(t) - 2)} or {t}


def is_recent_duplicate(topic, recent_titles, threshold=0.35):
    """[NEW] 오늘 후보 주제가 최근 발행 제목들과 얼마나 겹치는지 문자 3-gram 자카드 유사도로 체크."""
    if not topic or not recent_titles:
        return False
    topic_grams = _text_trigrams(topic)
    for title in recent_titles:
        title_grams = _text_trigrams(title)
        if not topic_grams or not title_grams:
            continue
        overlap = len(topic_grams & title_grams) / max(1, len(topic_grams | title_grams))
        if overlap >= threshold:
            print(f"⚠️ 중복 의심 (유사도 {overlap:.2f}): '{topic}' ≈ '{title}'")
            return True
    return False


# 🚨 [v2 개선] 리뷰에서 확인된 문제 — 제목만 3-gram 유사도로 비교하면, GPT가 같은 원문 기사를
# 매번 다른 문구의 제목으로 써서 통과시켜버림(실제로 9/5, 9/6 글이 같은 원문 URL을 쓰고도
# 통과됨). 원문 URL 자체를 기록해서, 같은 기사를 소재로 다시 뽑지 않도록 직접 차단한다.
SOURCE_URL_HISTORY_FILE = "used_source_urls.json"


def _load_source_url_history():
    if not os.path.exists(SOURCE_URL_HISTORY_FILE):
        return {}
    try:
        with open(SOURCE_URL_HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_source_url_history(history):
    for cat in history:
        history[cat] = history[cat][-30:]
    with open(SOURCE_URL_HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def mark_source_url_used(category, url):
    if not url:
        return
    history = _load_source_url_history()
    history.setdefault(category, [])
    if url not in history[category]:
        history[category].append(url)
    _save_source_url_history(history)


def generate_auto_topic(category, recent_titles=None):
    print(f"🤖 [{category.upper()}] 최근 48시간 이내 최신 기사 팩트 수집 중...")
    kst = datetime.timezone(datetime.timedelta(hours=9))
    today_str = datetime.datetime.now(kst).strftime("%Y년 %m월 %d일")
    recent_titles = recent_titles or []

    candidates = []  # (ref_content, title, url) 후보들을 모아서 중복 아닌 것부터 채택

    # 🌟 [v5] 뉴스 카테고리는 정치/시사 기사만 계속 쓰면 GEO(생성형 검색엔진 최적화) 관점에서
    # "질문-바로 답" 형태의 생활정보(공지/법 개정/이용법)와 궁합이 안 맞음 — 일정 확률로 정치 기사
    # 대신 생활정보 소재를 검색해서, write_blog_post에서 Q&A 구조로 다르게 작성하게 한다.
    is_life_info_roll = category == "news" and random.random() < 0.4

    if TAVILY_API_KEY:
        try:
            search_queries = {
                "news": "한국 주요 정치 사회 속보 최신 뉴스",
                "it": "IT 테크 신기술 스마트폰 속보 최신 뉴스",
                "stock": "주식 증시 경제 특징주 시황 속보",
                "food": "한국 외식 식품 트렌드 최신 뉴스",
                "travel": "국내외 여행 관광 항공 최신 뉴스"
            }
            query = search_queries.get(category, "오늘 주요 속보")
            if is_life_info_roll:
                query = "정부24 지자체 공지 교통법 개정 도서관 이용법 생활정보 안내"

            payload = {
                "api_key": TAVILY_API_KEY,
                "query": f"{today_str} {query}",
                "search_depth": "advanced",
                "include_raw_content": True,
                "max_results": 3,
                "topic": "news",
                "days": 2 if not is_life_info_roll else 14,
            }
            res = requests.post("https://api.tavily.com/search", json=payload, timeout=15)
            if res.status_code == 200:
                marker = "[생활정보 소스]\n" if is_life_info_roll else ""
                for result in res.json().get('results', []):
                    title = result.get('title', '제목 없음')
                    content = result.get('raw_content') or result.get('content', '')
                    if len(content) > 200:
                        candidates.append((f"{marker}[Tavily 추출 원문]:\n{content[:4000]}", title, result.get('url', '')))
        except Exception as e:
            print(f"⚠️ Tavily 검색 에러: {e}")

    # [NEW] 유튜브 인기영상도 후보로 이중화
    yt_content, yt_title, yt_url = fetch_youtube_trending_topic(category)
    if yt_content:
        candidates.append((yt_content, yt_title, yt_url))

    used_urls = set(_load_source_url_history().get(category, []))
    candidates = [c for c in candidates if c[2] not in used_urls]  # 같은 원문 URL은 아예 후보에서 제외

    for content, title, url in candidates:
        if not is_recent_duplicate(title, recent_titles):
            print(f"✅ 채택된 소재: {title}")
            return content, title, url
    if candidates:
        # 전부 중복 의심이면, 그래도 완전히 막지는 않고 첫 후보로 진행 (로그로만 경고)
        print("⚠️ 모든 후보가 최근 발행분과 유사함 — 그래도 진행합니다.")
        return candidates[0]

    if NAVER_CLIENT_ID and NAVER_CLIENT_SECRET:
        print("⚠️ Tavily/유튜브 검색 실패. 네이버 API(백업)로 최신 속보를 검색합니다.")
        try:
            queries = {"news": "사회 최신 속보", "it": "IT 신기술 최신 속보", "stock": "증시 특징주 최신 속보", "food": "외식 트렌드 최신 뉴스", "travel": "여행 관광 최신 뉴스"}
            headers = {"X-Naver-Client-Id": NAVER_CLIENT_ID, "X-Naver-Client-Secret": NAVER_CLIENT_SECRET}
            params = {"query": queries.get(category, "최신 속보"), "display": 3, "sort": "date"}
            res = requests.get("https://openapi.naver.com/v1/search/news.json", headers=headers, params=params, timeout=10)
            if res.status_code == 200:
                for item in res.json().get('items', []):
                    title = html.unescape(re.sub(r'<[^>]+>', '', item['title']))
                    desc = html.unescape(re.sub(r'<[^>]+>', '', item['description']))
                    link = item.get('originallink') or item['link']
                    if len(desc) > 30 and not is_recent_duplicate(title, recent_titles):
                        print(f"✅ [Naver] 백업 최신 팩트 확보: {title}")
                        return f"[네이버 최신 기사 요약]:\n{desc}\n\n이 기사를 바탕으로 깊이 있게 상상하여 전문가의 시각을 더해 아주 길게 작성하세요.", title, link
        except Exception as e:
            print(f"⚠️ 네이버 검색 에러: {e}")

    return "", "", ""

# ==========================================
# 3. AI 이미지 생성 및 글 작성
# ==========================================
# 🌟 [v3] 만화 캐릭터가 실사 배경에 섞여있는 스타일이 뉴스/IT/증시처럼 진지한 시사 카테고리에는
# 안 어울린다는 피드백(리뷰로 확인) — 이 카테고리들은 캐릭터 없이 순수 보도사진 스타일로,
# food/travel(라이프스타일 성격)만 기존처럼 캐릭터를 유지한다.
CHARACTER_CATEGORIES = {"food", "travel"}


def create_photo_prompt(category, topic, ref_content):
    """
    [v2] 예전엔 배경(실사)과 마스코트(초록배경 카툰)를 따로 생성해서 크로마키로 합성했음 —
    두 이미지의 화풍/조명이 안 맞아 캐릭터가 배경 위에 "붙여넣은 스티커"처럼 붕 떠 보이는
    문제가 있었음. 이제 한 번의 이미지 생성으로 실사 배경과 캐릭터를 같이 그려서, 이미지
    모델이 처음부터 조명/그림자/구도를 통일감 있게 맞추도록 한다 (합성 단계 자체가 필요 없음).
    [v3] news/it/stock은 캐릭터 없이 순수 보도사진 스타일로 분기.
    """
    use_character = category in CHARACTER_CATEGORIES

    character_rule = f"""
    🎨 [캐릭터 통합 규칙 - 매우 중요]
    4개 컷 전부에, 하나의 일관된 카툰 캐릭터가 그 실사 배경 속에 자연스럽게 녹아들어 등장해야 합니다
    (배경만 있는 컷은 안 됩니다).
    - 캐릭터 스타일: 스튜디오 지브리(Ghibli) 애니메이션풍의 부드러운 셀 셰이딩, 따뜻하고 자연스러운 색감의
      페인터리 카툰. 평면적인 흰색 단색 실루엣이나 두꺼운 검은 윤곽선의 심플 라인아트는 절대 금지 —
      배경의 조명/그림자와 어울리는 부드러운 채색과 음영이 있어야 합니다.
    - 캐릭터가 반드시 전신으로 나올 필요는 없습니다. 손, 상반신, 뒷모습, 프레임 한쪽 구석의 작은 인물 등
      장면에 자연스럽게 녹아드는 구도면 충분합니다.
    - 각 컷마다 그 상황의 감정/맥락에 맞는 반응(놀람, 진지함, 분석적 시선, 자신감 등)을 표현하되,
      실제 특정 인물이나 로고/제품을 직접 가리키거나 조작하는 모습은 그리지 마세요.
    - 얼굴/헤어스타일/의상 등 캐릭터 디자인 자체는 4컷 내내 동일하게 유지하고, 포즈/표정/구도만 컷마다 다르게 하세요.
    """ if use_character else """
    🎨 [인물/캐릭터 규칙 - 매우 중요]
    이 카테고리는 진지한 시사/분석 톤이라 만화 캐릭터를 넣지 않습니다. 4개 컷 모두 사람이 전혀
    등장하지 않는 순수 다큐멘터리 사진(사물, 공간, 데이터를 시각화한 추상적 장면 등)이거나,
    등장하더라도 100% 포토리얼리스틱한 실사 인물(카툰/일러스트 아님)만 배치하세요.
    """

    system_msg = f"""
    당신은 퓰리처상을 받은 보도사진 편집장{"이자 스튜디오 지브리풍 일러스트 감독" if use_character else ""}입니다.
    제공된 기사의 핵심 맥락(Context)을 깊이 이해하고, 이슈의 본질을 보여주는 상징적이고 생동감 넘치는 4분할 컷(4-panel photo collage) 영문 프롬프트를 작성하세요.

    🚨 [절대 금지 사항 - CRITICAL]
    - 현존 AI 기술 한계상 이미지 내 텍스트는 무조건 깨집니다. 따라서 ABSOLUTELY NO TEXT, NO LETTERS, NO WORDS, NO TYPOGRAPHY, NO LOGOS, NO SIGNS!
    - 영어든 한글이든 글자는 단 1개도 들어가선 안 됩니다. 글자가 필요한 간판이나 화면 대신 제품/사물의 형태, 상황의 분위기에만 집중하세요.
    - 각 컷의 배경/현장 자체는 3D CG나 일러스트가 아닌, 8k 극사실주의 보도사진(Photorealistic, documentary photography) 스타일로 묘사할 것.
    {character_rule}
    """
    return _call_gemini_text(system_msg, f"주제: {topic}\n내용: {ref_content}",
                              temperature=0.7, max_output_tokens=1024)


def generate_and_split_images_xai(prompt, out_dir=".", use_character=True):
    """이미지 생성 시점에 배경(실사)+캐릭터(지브리풍 카툰)를 한 번에 같이 그려서, 별도 합성 없이
    바로 완성 이미지로 씀 (경로 리스트를 반환). [v3] use_character=False면 캐릭터 없이 순수 사진."""
    if use_character:
        final_prompt = (
            f"A seamless photo collage of 4 panels in a 2x2 grid. Each panel is a photorealistic, "
            f"documentary-style real-world scene, with ONE consistent Ghibli-style painterly cartoon "
            f"character naturally blended into that same photorealistic scene (soft cel-shading, warm "
            f"natural colors matching the scene's lighting — not a flat white silhouette or thick black "
            f"outline). The character does not need to be full-body. {prompt} "
            f"Highly realistic environment, cinematic lighting, ABSOLUTELY NO TEXT, NO WORDS, NO LOGOS, "
            f"NO LETTERS, no signs, no typography, clean visual only."
        )
    else:
        final_prompt = (
            f"A seamless photo collage of 4 panels in a 2x2 grid. Each panel is a photorealistic, "
            f"documentary-style news photograph — no cartoon or illustrated elements anywhere, no "
            f"mascot character. If people appear, they must be fully photorealistic real humans. {prompt} "
            f"Highly realistic environment, cinematic lighting, ABSOLUTELY NO TEXT, NO WORDS, NO LOGOS, "
            f"NO LETTERS, no signs, no typography, clean visual only."
        )
    try:
        response = xai_client.images.generate(
            model="grok-imagine-image",
            prompt=final_prompt,
            extra_body={"aspect_ratio": "1:1", "resolution": "2k"},
            n=1
        )
        img = Image.open(BytesIO(requests.get(response.data[0].url).content))
        w, h = img.size
        cw, ch = w // 2, h // 2
        margin = 15
        job_id = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        out_paths = []
        for r in range(2):
            for c in range(2):
                l, t = c * cw + margin, r * ch + margin
                ri, b = l + cw - (margin * 2), t + ch - (margin * 2)
                cropped = img.crop((l, t, ri, b)).resize((600, 600), Image.Resampling.LANCZOS)
                if cropped.mode in ('RGBA', 'P'): cropped = cropped.convert('RGB')
                out_path = os.path.join(out_dir, f"_bgcrop_{job_id}_{len(out_paths)}.jpg")
                cropped.save(out_path, quality=88)
                out_paths.append(out_path)
        return out_paths
    except Exception as e:
        print(f"⚠️ 배경 이미지 생성 실패: {e}")
        return []


def image_paths_to_b64(paths):
    """이미지 생성 시점에 배경+캐릭터를 이미 같이 그렸으므로, 합성 없이 그대로 base64 인코딩만 한다."""
    out = []
    for path in paths:
        with open(path, "rb") as f:
            out.append(f"data:image/jpeg;base64,{base64.b64encode(f.read()).decode()}")
    return out



# 🚨 [v2 개선] 카테고리별로 완전히 다른 구조 필요 — 예전엔 뉴스/IT/증시/맛집/여행 전부 똑같은
# "칼럼니스트 심층분석" 틀을 썼는데, 리뷰 결과 맛집 글에도 "경쟁사 비교/산업 파급력 예측" 같은
# 안 어울리는 구조가 반복되고, 원문에 없는 수치/조건이 "전문가 통찰"이란 명목으로 만들어지는
# 문제가 확인됨(예: 원문 "일부 상품에 포함" → 블로그 "포함"으로 조건 소실). 카테고리를 정보형
# (food/travel — 독자가 바로 쓸 정보가 목적)과 분석형(news/it/stock — 시사 해설이 목적)으로
# 나눠서 각각 다른 글 구조를 쓴다.
INFO_CATEGORIES = {"food", "travel"}

# 🌟 [v3] 쿠팡 파트너스 수익화 — 예전엔 food/travel만 시도(INFO_CATEGORIES 재사용)했는데, 이건
# "글 구조"(정보형 vs 분석형) 기준이라 목적이 다름. 수익화는 전 카테고리 대상으로 분리.
# stock/it/news처럼 특정 상품과 자연히 안 엮이는 글이 많은 카테고리는, 본문 관련 키워드 추출이
# NONE을 반환하면 아래 FALLBACK_PRODUCT_KEYWORDS로 대체해서 "이 글과 관련된 상품"이 아니라
# "요즘 많이 찾는 생활템" 식으로 문구를 바꿔 자연스럽게 수익화 섹션을 항상 붙인다(사용자 요청).
COUPANG_CATEGORIES = {"stock", "it", "food", "news", "travel"}
# 🚨 [v7] 2026-09-28 애드센스 '가치가 별로 없는 콘텐츠' 2차 거절(901, 567) 대응 — 심사 기간에는
# 본문과 무관한 제휴 링크('요즘 많이 찾는 생활템')가 얇은 제휴 콘텐츠 신호가 되므로 전 카테고리에서 끈다.
# 승인 후 다시 켜려면 이 줄을 지우면 된다.
COUPANG_CATEGORIES = set()
FALLBACK_PRODUCT_KEYWORDS = {
    "stock": ["투자 경제 서적", "모니터암", "가계부 다이어리", "블루라이트 차단 안경"],
    "it": ["무선 마우스 키보드 세트", "모니터암", "보조배터리", "웹캠"],
    "food": ["밀폐용기 세트", "에어프라이어", "전자레인지 용기"],
    "news": ["독서대", "무선 이어폰", "휴대용 가습기"],
    "travel": ["여행용 캐리어", "보조배터리", "여행 파우치 세트"],
}

CATEGORY_STRUCTURE = {
    "food": """
    <h2>매장명 + 핵심 키워드가 결합된 제목</h2>
    (이 매장/음식이 왜 화제인지, 원문에 나온 사실 기반으로 2문단)
    <br><br>
    [IMAGE_1]
    <br><br>
    (메뉴 구성과 가격 — 원문에 나온 실제 메뉴명/가격만 기재. 없으면 "가격 미확인, 매장에 문의 필요"라고 쓸 것)
    <br><br>
    <table {table_style}>
      <thead><tr><th {th_style}>확인 항목</th><th {th_style}>내용</th></tr></thead>
      <tbody><tr><td {td_style}>위치/영업시간</td><td {td_style}>원문에 있으면 기재, 없으면 미확인 표시</td></tr>
      <tr><td {td_style}>예약 필요 여부</td><td {td_style}>원문 기준</td></tr></tbody>
    </table>
    <br><br>
    [IMAGE_2]
    <br><br>
    (이 매장을 고려할 때 확인해야 할 점 — 원문에 없는 맛 평가나 방문 경험은 절대 쓰지 말 것)
    <br><br>
    <blockquote {blockquote_style}>정보 요약 한 줄</blockquote>
    """,
    "travel": """
    <h2>장소/행사명 + 핵심 키워드가 결합된 제목</h2>
    (이 여행지/행사가 누구에게 맞는지, 원문 기반 2문단)
    <br><br>
    [IMAGE_1]
    <br><br>
    (일정·교통·비용 — 원문에 나온 날짜/요금/조건만 기재. "일부 상품에 한정" 같은 원문의 조건과
    예외는 절대 생략하거나 일반화하지 말고 그대로 반영할 것)
    <br><br>
    <table {table_style}>
      <thead><tr><th {th_style}>확인 항목</th><th {th_style}>내용</th></tr></thead>
      <tbody><tr><td {td_style}>예약 방법/링크</td><td {td_style}>원문 기준, 없으면 미확인 표시</td></tr>
      <tr><td {td_style}>참여 조건</td><td {td_style}>원문의 예외·제한사항 그대로</td></tr></tbody>
    </table>
    <br><br>
    [IMAGE_2]
    <br><br>
    (독자가 예약/방문 전 실제로 확인해야 할 사항)
    <br><br>
    <blockquote {blockquote_style}>정보 요약 한 줄</blockquote>
    """,
    # 🌟 [v5] GEO(생성형 검색엔진 최적화)를 노리는 생활정보형 — AI 검색이 그대로 인용하기 좋게
    # "질문 → 바로 답" 구조를 명시적으로 강제. <h3>Q. ...</h3><p>A. ...</p> 태그 형식을 반드시
    # 지켜야 write_blog_post가 이걸 파싱해서 FAQPage 구조화 데이터를 자동으로 붙일 수 있음.
    "life_info": """
    <h2>독자가 실제로 검색할 법한 질문형 제목 (예: '도서관 대출 기간, 며칠까지 늘었나')</h2>
    (이 정보가 왜 지금 확인해야 하는 사안인지, 원문 기반 1~2문단 — 배경 설명은 짧게)
    <br><br>
    [IMAGE_1]
    <br><br>
    (아래 Q&A는 반드시 이 태그 형식 그대로 3~5개 작성 — AI 검색엔진이 그대로 인용할 수 있도록
    질문은 실제 검색어처럼 짧고 구체적으로, 답변은 원문 사실만으로 2~4문장 안에 결론부터 말할 것)
    <h3>Q. 첫 번째로 가장 궁금할 질문</h3>
    <p>A. 원문 기반 명확한 답변</p>
    <h3>Q. 두 번째 질문</h3>
    <p>A. 원문 기반 명확한 답변</p>
    <h3>Q. 세 번째 질문</h3>
    <p>A. 원문 기반 명확한 답변</p>
    <br><br>
    <table {table_style}>
      <thead><tr><th {th_style}>확인 항목</th><th {th_style}>내용</th></tr></thead>
      <tbody><tr><td {td_style}>시행일/적용 대상</td><td {td_style}>원문 기준, 없으면 미확인 표시</td></tr>
      <tr><td {td_style}>문의처/근거 기관</td><td {td_style}>원문 기준</td></tr></tbody>
    </table>
    <br><br>
    [IMAGE_2]
    <br><br>
    <blockquote {blockquote_style}>핵심 요약 한 줄</blockquote>
    """,
    "_default": """
    <h2>핵심 키워드 + 후킹 장치가 결합된 제목</h2>
    (독자가 겪는 상황/숫자로 3초 안에 몰입시키는 도입부 2~3문단, 문단당 3~4문장 — 앞서 정한
    "핵심 인사이트 한 가지"를 여기서부터 향해 가도록 시작할 것)
    <br><br>
    [IMAGE_1]
    <br><br>
    (원문에 있는 사실과 수치만 기반으로 한 구체적 설명 2~3문단, 문단당 3~4문장 — 원문에 없는
    수치나 조건은 절대 만들지 말 것. 도입부와 같은 사실을 표현만 바꿔 반복하지 말 것)
    <br><br>
    (선택 — 본문에 없는 추가 수치/비교 데이터가 원문에 있을 때만 아래 표를 넣고, 없으면 표 자체와
    이 문단을 통째로 생략:
    <table {table_style}>
      <thead><tr><th {th_style}>핵심 지표 / 비교 항목</th><th {th_style}>수치(출처: 원문) 및 해설</th></tr></thead>
      <tbody><tr><td {td_style}>원문에 있는 데이터만 기입 — 본문 문장 재활용 금지</td><td {td_style}>해설 — 원문 사실과 칼럼니스트 해석을 문장으로 구분</td></tr></tbody>
    </table>
    )
    <br><br>
    [IMAGE_2]
    <br><br>
    (선택 — 이 이슈의 배경/경쟁 구도를 원문이 실제로 뒷받침할 때만 3~4문단으로 쓰고, 뒷받침할 근거가
    빈약하면 이 섹션은 통째로 생략. 쓸 경우 "~로 예상된다"처럼 칼럼니스트의 해석임을 명시)
    <br><br>
    [IMAGE_3]
    <br><br>
    (선택 — 향후 전망도 원문에 근거가 있을 때만 "필자의 예측으로는" 같은 표현과 함께 2~3문단으로
    쓰고, 근거 없이 막연한 전망이 될 것 같으면 이 섹션도 생략)
    <br><br>
    [IMAGE_4]
    <br><br>
    (전체 내용을 관통하는 요약 1~2문단 — 위에서 이미 쓴 문장을 그대로 반복하지 말고, "그래서 결국
    무엇이 핵심인가"를 한 번 더 응축해서 새로운 문장으로)
    <br><br>
    <blockquote {blockquote_style}>글 전체의 주제를 관통하는 마무리 한 줄 요약</blockquote>
    """,
}


def write_blog_post(category, base64_images, ref_content="", topic=""):
    blockquote_style = 'style="border-left: 5px solid #d32f2f; padding: 18px 25px; margin: 35px 0; background-color: #fff9f9; color: #111; font-weight: 800; font-size: 1.15em; border-radius: 0 10px 10px 0; line-height: 1.6;"'
    table_style = 'style="width: 100%; border-collapse: collapse; margin: 35px 0; font-size: 0.95em; font-family: sans-serif; box-shadow: 0 4px 15px rgba(0, 0, 0, 0.05); border-radius: 8px; overflow: hidden;"'
    th_style = 'style="background-color: #1a202c; color: #ffffff; text-align: center; padding: 14px 15px; font-weight: bold;"'
    td_style = 'style="padding: 14px 15px; border-bottom: 1px solid #edf2f7; text-align: left; color: #2d3748; font-weight: 500;"' # 가독성을 위해 좌측 정렬로 변경

    kst = datetime.timezone(datetime.timedelta(hours=9))
    today_str = datetime.datetime.now(kst).strftime("%Y년 %m월 %d일")

    # 🌟 [v5] generate_auto_topic이 뉴스 카테고리에서 일정 확률로 생활정보 소재를 찾으면
    # ref_content 맨 앞에 이 마커를 붙여둠 — 정치/시사 칼럼 톤 대신 Q&A 정보형으로 전환.
    is_life_info = ref_content.startswith("[생활정보 소스]")

    persona = (
        "당신은 실제 방문·구매 경험 없이, 주어진 원문 자료만으로 독자에게 실용적인 정보를 정리해주는 "
        "에디터입니다." if (category in INFO_CATEGORIES or is_life_info) else
        "당신은 한국 최고의 탑티어 비즈니스/IT/경제 분야를 아우르는 날카로운 시각의 칼럼니스트이자, "
        "동시에 네이버/구글 검색 상위노출과 클릭을 부르는 카피라이팅에 능한 에디터입니다."
    )

    structure_key = "life_info" if is_life_info else category
    structure = CATEGORY_STRUCTURE.get(structure_key, CATEGORY_STRUCTURE["_default"]).format(
        table_style=table_style, th_style=th_style, td_style=td_style, blockquote_style=blockquote_style,
    )

    system_prompt = f"""
    {persona}

    🚨 [사실 기반 작성 원칙 - 가장 중요, 반드시 지킬 것]
    1. 익명 처리(A사, 모 기업 등) 절대 금지! 원문에 등장하는 **실제 기업명, 인물명, 구체적 수치, 투자 금액, 확률 등 데이터**를 무조건 그대로 명시하세요.
    2. 수치·조건·예외는 원문에 있는 그대로만 쓰세요. 원문이 "일부 상품/일부 회차에만 해당"처럼 조건을
       달았다면, 그 조건을 절대 생략하거나 "전체 제공"처럼 일반화하지 마세요.
    3. 원문에 없는 수치(전환율, 비용, 성능 등)를 만들어내지 마세요. 근거 없는 수치는 아예 쓰지 않는
       편이 지어내는 것보다 낫습니다.
    4. 실제로 방문/시식/체험한 적이 없으므로 "직접 먹어보니", "방문해보니", "직원분과 대화해보니"처럼
       체험한 것처럼 쓰지 마세요. "원문에 따르면", "알려진 바로는" 같은 표현을 쓰세요.
    5. 향후 전망이나 경쟁 구도 분석처럼 원문에 없는 해석을 추가할 때는 "~로 보인다", "필자의 판단으로는"
       처럼 이것이 사실이 아니라 해설/전망이라는 것을 문장에서 드러내세요. 원문 사실과 해설을
       뒤섞어서 전부 확정된 사실처럼 쓰지 마세요.
    6. 이미지는 실제 해당 장소/제품의 사진이 아니라 분위기를 표현한 참고 이미지입니다. 이미지 속
       장면을 이 매장/제품의 실제 사진인 것처럼 구체적으로 설명하지 마세요.
    7. 마크다운 기호(```, markdown, html, **, #) 절대 금지! 오직 순수 HTML 태그만 사용.

    🚨 [분량보다 인사이트 — 가장 중요, 실측 확인된 문제] 예전엔 "최소 1800자"를 강제해서, 소스가
    짧은 단신 기사 하나뿐일 때도 억지로 분량을 채우려고 같은 사실을 표현만 바꿔 3번씩 반복하거나
    ("핵심 지표" 표에 본문과 똑같은 문장 재활용), 원문과 무관한 일반론("글로벌 경제 양극화가..."
    같은 어느 기사에나 붙일 수 있는 문장)으로 채우는 문제가 실제로 확인됐습니다. 이제 분량은
    자유입니다 — 소스에 진짜 근거가 풍부하면 1800자 넘게 써도 되고, 단신 기사 하나뿐이면 600~900자로
    짧게 끝내도 됩니다. 분량을 채우기 위한 반복·일반론·속빈 전망보다, 짧더라도 읽을 가치가 있는
    글이 우선입니다.
    - **동일한 사실을 표현만 바꿔 반복 금지.** 표(table)는 본문에 이미 쓴 문장을 그대로 옮기는 용도가
      아닙니다 — 원문에 본문과는 별개로 정리할 만한 추가 수치/비교 데이터가 있을 때만 쓰고, 없으면
      표 자체를 생략하세요.
    - 아래 [글 구조] 중 "배경/경쟁구도"와 "향후 전망" 섹션은 **선택사항**입니다. 원문에 그 내용을
      뒷받침할 진짜 근거가 있을 때만 쓰고, 없으면 해당 섹션째로 생략하세요. 억지로 채운 티가 나는
      문장보다 그 섹션이 아예 없는 게 낫습니다.

    🚨 [쓰기 전에 먼저 할 것 — 핵심 인사이트 한 가지]
    본문을 쓰기 전에, 이 소스에서 독자가 "아, 그래서 이게 왜 중요하지?"라고 느낄 만한 가장 흥미롭고
    비자명한 포인트 딱 하나를 먼저 정하세요. 글 전체를 그 포인트를 향해 구성하고, 나머지 사실은 그
    포인트를 뒷받침하는 용도로만 배치하세요. 모든 소재를 나열식으로 훑는 글보다, 하나의 관점을 깊이
    파고드는 글이 목표입니다.

    🚨 [조회수/가독성을 위한 글쓰기 규칙]
    - 제목: 핵심 키워드(회사명/종목명/사건명/매장명)를 앞쪽에 배치하고, 숫자·의외성 중 하나의 후킹
      장치를 결합하되 원문 사실과 어긋나는 과장은 넣지 마세요.
    - 도입부(첫 2문단)에서 독자가 당장 겪고 있을 법한 상황이나 원문 속 숫자로 시작하세요.
    - 문단은 3~4문장을 넘기지 마세요.
    - 상투적 문구("주목받고 있습니다" 등)는 피하고 구체적 문장으로 쓰세요.

    🚨 [글 구조 및 이미지 템플릿 - 순서와 마커는 지키되, 위에서 말한 선택 섹션은 근거 없으면 생략]
    이미지가 들어갈 자리를 본문 사이에 [IMAGE_1], [IMAGE_2] 텍스트로 정확히 명시해야 합니다. 절대 빼먹지 마세요.
    {structure}
    """

    html_content = _call_gemini_text(
        system_prompt, f"주제: {topic}\n\n[최근 48시간 내 최신 특급 기사 팩트 원문]:\n{ref_content}",
        temperature=0.85, max_output_tokens=4096,
    )
    html_content = re.sub(r'^```[a-zA-Z]*\n', '', html_content)
    html_content = re.sub(r'```$', '', html_content).strip()
    if html_content.lower().startswith('markdown'): html_content = html_content[8:].strip()
    if html_content.lower().startswith('html'): html_content = html_content[4:].strip()
    html_content = html_content.replace('**', '')

    title = f"[{category.upper()}] 스페셜 브리핑"
    if h2_match := re.search(r'<h2>(.*?)</h2>', html_content):
        title = h2_match.group(1).strip()
        html_content = re.sub(r'<h2>.*?</h2>', '', html_content, count=1).strip()

    if base64_images:
        img_tags = [f'<div style="text-align:center; margin: 45px 0;"><img src="{b64}" style="max-width: 100%; border-radius: 12px; box-shadow: 0 10px 20px rgba(0,0,0,0.12);"></div>' for b64 in base64_images]

        # 1차: GPT가 프롬프트를 잘 지켜서 [IMAGE_X] 마커를 넣었을 경우 우선 치환
        for i, tag in enumerate(img_tags):
            marker = f"[IMAGE_{i+1}]"
            if marker in html_content:
                html_content = html_content.replace(marker, tag)

        # 2차: GPT가 마커를 빼먹어서 아직 치환 안된 이미지가 있다면, 인용구 위쪽으로 분배
        for i, tag in enumerate(img_tags):
            marker = f"[IMAGE_{i+1}]"
            if tag not in html_content:
                parts = html_content.rsplit('<blockquote', 1)
                if len(parts) == 2:
                    html_content = parts[0] + f"<br><br>{tag}<br><br><blockquote" + parts[1]
                else:
                    html_content += f"<br><br>{tag}"

    if is_life_info:
        html_content += build_faq_jsonld(html_content)

    return title, html_content


def build_faq_jsonld(html_content):
    """[NEW] life_info 구조의 <h3>Q. ...</h3><p>A. ...</p> 쌍을 파싱해서 FAQPage 구조화 데이터로
    변환 — AI 검색엔진(구글 AI Overview 등)이 이 글을 그대로 인용하기 쉽게 만드는 GEO 장치."""
    pairs = re.findall(r'<h3>\s*Q\.?\s*(.*?)</h3>\s*<p>\s*A\.?\s*(.*?)</p>', html_content, re.DOTALL)
    if not pairs:
        return ""
    entities = [
        {"@type": "Question", "name": re.sub(r'<[^>]+>', '', q).strip(),
         "acceptedAnswer": {"@type": "Answer", "text": re.sub(r'<[^>]+>', '', a).strip()}}
        for q, a in pairs if q.strip() and a.strip()
    ]
    if not entities:
        return ""
    ld = {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": entities}
    return f'\n<script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>'


# ==========================================
# 3.5 [NEW] 쿠팡 파트너스 — 관련 상품 링크 삽입
# ==========================================
def _coupang_signature(method, path, query=""):
    dt = datetime.datetime.now(datetime.timezone.utc).strftime("%y%m%d") + "T" + \
         datetime.datetime.now(datetime.timezone.utc).strftime("%H%M%S") + "Z"
    message = dt + method + path + query
    signature = hmac.new(COUPANG_SECRET_KEY.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"CEA algorithm=HmacSHA256, access-key={COUPANG_ACCESS_KEY}, signed-date={dt}, signature={signature}"


def coupang_search_products(keyword, limit=3):
    if not (COUPANG_ACCESS_KEY and COUPANG_SECRET_KEY):
        return []
    path = "/v2/providers/affiliate_open_api/apis/openapi/products/search"
    query = f"keyword={quote(keyword)}&limit={limit}"
    try:
        headers = {"Authorization": _coupang_signature("GET", path, query), "Content-Type": "application/json;charset=UTF-8"}
        res = requests.get(f"{COUPANG_DOMAIN}{path}?{query}", headers=headers, timeout=15)
        res.raise_for_status()
        return res.json().get("data", {}).get("productData", [])
    except Exception as e:
        print(f"⚠️ 쿠팡 상품 검색 실패({keyword}): {e}")
        return []


def extract_product_keyword(category, topic, ref_content):
    """[NEW] 생성된 소재에서 쿠팡 검색에 쓸 핵심 제품/브랜드 키워드를 GPT로 짧게 추출.
    🚨 [v2 개선] 예전 프롬프트는 "관련해서 검색하면 좋을 키워드"처럼 기준이 느슨해서, 광고시장
    분석 글에 햇반, AI 산업 글에 포스기/종이컵처럼 독자와 무관한 상품이 자주 붙었음(리뷰로 확인).
    "이 글을 읽은 사람이 하려는 행동에 이 상품이 실제로 도움이 되는가"를 명시적으로 묻고,
    애매하면 NONE을 적극 고르도록 기준을 훨씬 엄격하게 바꿈."""
    try:
        keyword = _call_gemini_text(
            None,
            f"다음은 '{category}' 카테고리 블로그 글의 소재야.\n\n"
            f"제목: {topic}\n내용: {ref_content[:800]}\n\n"
            "질문: 이 글을 읽은 독자가 지금 하려는 행동(구매/예약/방문 준비 등)에 실제로 "
            "도움이 되는 쿠팡 판매 상품이 있어? 단어가 본문에 등장한다는 이유만으로 "
            "고르지 말고, 독자에게 실질적으로 유용한 경우에만 답해.\n"
            "있으면 구체적인 제품/브랜드 키워드 1개를 한국어 2~4단어로만 답하고, "
            "조금이라도 애매하면 무조건 'NONE'이라고만 답해.",
            temperature=0.2, max_output_tokens=50,
        ).strip('"')
        return None if keyword.upper() == "NONE" else keyword
    except Exception as e:
        print(f"⚠️ 쿠팡 키워드 추출 실패: {e}")
        return None


def inject_coupang_section(html_content, category, topic, ref_content):
    """[NEW] 본문 내용과 관련된 쿠팡 상품을 찾아 하단에 '관련 상품' 섹션으로 삽입.
    🌟 [v3] 전 카테고리 수익화 대상(COUPANG_CATEGORIES). 본문과 진짜 관련된 상품이 있으면
    "이 글과 함께 보면 좋은 상품"으로 붙이고, stock/it/news처럼 관련 상품이 없다고 판단되면
    (extract_product_keyword가 NONE 반환) 카테고리별 무난한 생활템으로 대체해서 "요즘 많이
    찾는 생활템"이라는 다른 문구로 붙인다 — 관련 없는 상품을 "관련 상품"이라고 우기지 않기 위함."""
    if category not in COUPANG_CATEGORIES:
        return html_content
    keyword = extract_product_keyword(category, topic, ref_content)
    is_fallback = False
    if not keyword:
        is_fallback = True
        keyword = random.choice(FALLBACK_PRODUCT_KEYWORDS.get(category, ["생활용품 베스트"]))
    products = coupang_search_products(keyword, limit=3)
    if not products:
        return html_content

    items_html = ""
    for p in products:
        name = html.escape(p.get("productName", ""))
        # 🐛 [v2 버그수정] productPrice가 float(예: 13900.0)로 올 때가 있어서 "13,900.0원"처럼
        # 소수점이 그대로 노출되던 문제(리뷰로 확인) — int로 캐스팅해서 정리.
        price = int(p.get("productPrice", 0) or 0)
        url = p.get("productUrl", "")
        image = p.get("productImage", "")
        items_html += (
            # 🌟 [v2] 다른 블로그(soloitems)와 동일하게 sponsored 속성 추가 (구글 광고링크 권장 속성)
            '<a href="' + url + '" target="_blank" rel="nofollow sponsored" '
            'style="display:block;text-decoration:none;color:#222;border:1px solid #eee;border-radius:10px;'
            'padding:14px;margin-bottom:10px;">'
            f'<img src="{image}" style="width:70px;height:70px;object-fit:cover;border-radius:6px;vertical-align:middle;margin-right:12px;">'
            f'<span style="vertical-align:middle;font-weight:600;">{name}</span>'
            f'<div style="color:#d32f2f;font-weight:700;margin-top:4px;">{price:,}원</div>'
            '</a>'
        )

    heading = "🛒 요즘 많이 찾는 생활템" if is_fallback else "🛒 이 글과 함께 보면 좋은 상품"
    section = (
        '<br><br><hr><div style="margin-top:30px;">'
        f'<h3 style="font-size:1.1em;">{heading}</h3>'
        f'{items_html}'
        '<p style="font-size:0.8em;color:#999;">이 포스팅은 쿠팡 파트너스 활동의 일환으로, '
        '이에 따른 일정액의 수수료를 제공받습니다.</p>'
        '</div>'
    )
    return html_content + section


# ==========================================
# 3.6 [NEW] 같은 소재로 롱폼 대본 생성 + 텔레그램 전달
# ==========================================
def generate_longform_script(category, topic, ref_content):
    system_prompt = (
        "당신은 유튜브 롱폼(5~8분) 영상 대본 작가입니다. 주어진 소재로 씬 단위 나레이션 대본을 작성하세요. "
        "각 씬은 '씬 N: (화면 설명) / 대사: ...' 형식으로, 8~12개 씬으로 구성하고, "
        "도입부 후킹 → 본론 3~4개 포인트 → 마무리 요약 순서를 지키세요."
    )
    return _call_gemini_text(system_prompt, f"주제: {topic}\n\n참고 내용:\n{ref_content[:3000]}",
                              temperature=0.8, max_output_tokens=4096)


def send_longform_script_telegram(category, topic, script_text, source_note=""):
    header = f"🎬 [{category.upper()}] 오늘의 롱폼 대본 — {topic}\n{source_note}(로컬 롱폼 파이프라인에 넣어서 렌더링하세요)\n\n"
    body = header + script_text
    for i in range(0, len(body), 3800):
        send_telegram(body[i:i + 3800])


# ==========================================
# 3.7 [NEW] 분야별 지정 유튜버(슈카월드/삼프로TV 등) 영상 자막 → 재가공 롱폼
# ==========================================
CREATOR_CHANNELS = {
    "stock": [("슈카월드", "UCsJ6RuBiTVWRX156FVbeaGg"), ("삼프로TV", "UChlv4GSd7OQl3js-jkLOnFA")],
    "news": [("슈카월드", "UCsJ6RuBiTVWRX156FVbeaGg"), ("삼프로TV", "UChlv4GSd7OQl3js-jkLOnFA")],
}
CREATOR_HISTORY_FILE = "longform_creator_history.json"


def _load_creator_history():
    if not os.path.exists(CREATOR_HISTORY_FILE):
        return {"used_video_ids": []}
    try:
        with open(CREATOR_HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"used_video_ids": []}


def _save_creator_history(history):
    history["used_video_ids"] = history.get("used_video_ids", [])[-50:]
    with open(CREATOR_HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def fetch_creator_recent_videos(channel_id, max_results=5):
    if not YOUTUBE_API_KEY:
        return []
    try:
        youtube = build("youtube", "v3", developerKey=YOUTUBE_API_KEY)
        res = youtube.search().list(part="snippet", channelId=channel_id, order="date",
                                     type="video", maxResults=max_results).execute()
        return res.get("items", [])
    except Exception as e:
        print(f"⚠️ 채널 최신영상 조회 실패: {e}")
        return []


def pick_creator_source(category):
    """[NEW] 지정 채널들의 최신 영상 중 아직 안 쓴 것 하나를 골라 자막을 뽑는다."""
    channels = list(CREATOR_CHANNELS.get(category, []))
    if not channels:
        return None
    random.shuffle(channels)

    history = _load_creator_history()
    used_ids = set(history.get("used_video_ids", []))

    for creator_name, channel_id in channels:
        for item in fetch_creator_recent_videos(channel_id):
            video_id = item["id"]["videoId"]
            if video_id in used_ids:
                continue
            title = html.unescape(item["snippet"]["title"])
            try:
                transcript = YouTubeTranscriptApi().fetch(video_id, languages=["ko", "en"]).to_raw_data()
                text = " ".join(t["text"] for t in transcript)
            except Exception as e:
                print(f"⚠️ 자막 추출 실패({title}): {e}")
                continue
            if len(text) < 300:
                continue
            history.setdefault("used_video_ids", []).append(video_id)
            _save_creator_history(history)
            return {"creator": creator_name, "title": title, "transcript": text[:6000],
                    "url": f"https://www.youtube.com/watch?v={video_id}"}
    return None


def generate_longform_script_from_transcript(source):
    system_prompt = (
        "당신은 유튜브 롱폼(5~8분) 영상 대본 작가입니다. 아래는 다른 유튜버 영상의 자막 원문입니다. "
        "이 내용을 그대로 베끼지 말고, 핵심 정보/인사이트만 참고해서 완전히 새로운 관점과 표현, "
        "새로운 구성으로 재구성한 오리지널 대본을 작성하세요. 원문 문장을 그대로 가져오지 마세요(표절 금지). "
        "각 씬은 '씬 N: (화면 설명) / 대사: ...' 형식으로 8~12개 씬, 도입부 후킹 → 본론 3~4개 포인트 → 마무리 요약 순서."
    )
    return _call_gemini_text(
        system_prompt, f"참고 영상: {source['creator']} - {source['title']}\n\n자막 원문:\n{source['transcript']}",
        temperature=0.85, max_output_tokens=4096,
    )


# ==========================================
# 3.9 [v7] 에버그린 정보글 모드 (기본값)
# ==========================================
# 🚨 2026-09-28: 애드센스가 901(여행)·567(음식)을 '가치가 별로 없는 콘텐츠'로 거절. 전수 조사 결과
# 글 대부분이 "최근 48시간 뉴스 1건을 요약한 1,000~1,500자 단신"이었고, 여행 블로그에 날씨·운세·
# 음력 달력·정치 순방·금값·목표주가 글이 섞여 있었다. 며칠 지나면 가치가 사라지는 남의 기사 요약은
# 애드센스가 말하는 '독창적 가치'가 없다. 이제 기본 모드는 "블로그 주제 안에서 사람들이 실제로
# 검색하는 질문 하나를, 여러 자료를 교차 확인해 끝까지 답해주는 정보글"이다.
BLOG_NICHE = {
    "travel": {
        "topic": "국내·해외 여행 준비와 여행지 정보",
        "angles": ["지역별 코스·일정 짜기", "교통·이동 방법 비교", "숙소 고르는 법", "계절별 여행지",
                   "여행 준비물·서류·보험", "공항·출입국 절차", "예산·환전·결제 팁", "아이/부모님 동반 여행"],
        "reader": "여행을 계획 중인 사람",
    },
    "stock": {
        "topic": "주식·ETF 투자 기초와 재테크 지식",
        "angles": ["투자 용어·지표 해설(PER, PBR, 배당수익률 등)", "ETF 고르는 기준", "계좌·세금(ISA, 연금저축, 해외주식 양도세)",
                   "자산배분·리밸런싱", "투자 심리와 흔한 실수", "공시·재무제표 읽는 법", "금리·환율이 주가에 미치는 영향"],
        "reader": "투자를 시작했거나 배우는 중인 개인 투자자",
    },
    "food": {
        "topic": "요리·식재료·식생활 정보",
        "angles": ["제철 식재료 고르기·보관법", "기본 요리 레시피와 실패 원인", "조리도구 사용법", "영양·칼로리 상식",
                   "식품 표시·유통기한 읽는 법", "명절·계절 음식"],
        "reader": "집에서 요리하는 사람",
    },
    "it": {
        "topic": "스마트폰·PC·앱·AI 활용법",
        "angles": ["스마트폰 설정·문제 해결", "PC 성능·저장공간 관리", "보안·개인정보 보호", "AI 도구 활용법",
                   "생산성 앱 사용법", "기기 구매 가이드"],
        "reader": "기기를 더 잘 쓰고 싶은 일반 사용자",
    },
    "news": {
        "topic": "생활 제도·정책·행정 정보",
        "angles": ["정부 지원금·신청 방법", "세금·연말정산", "주거·전월세 제도", "교통·운전 제도", "건강보험·의료 제도",
                   "민원·서류 발급"],
        "reader": "생활 속 제도를 알아보는 사람",
    },
}
# 며칠만 지나도 가치가 없거나 블로그 신뢰를 떨어뜨리는 소재 — 주제 후보에서 걸러낸다.
BANNED_TOPIC_WORDS = ["날씨", "운세", "음력", "길시", "궁합", "띠별", "속보", "선거", "대통령", "전당대회",
                      "순방", "징역", "실형", "사망", "사고", "목표주가", "오늘의"]
BLOG_LABEL = {"travel": "여행", "stock": "주식·투자", "food": "음식·요리", "it": "IT·디지털", "news": "생활정보"}
TOPIC_HISTORY_FILE = "used_topics.json"
MIN_BODY_CHARS = 2500


def _load_topic_history():
    try:
        with open(TOPIC_HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_topic_history(category, topic):
    hist = _load_topic_history()
    hist.setdefault(category, []).append(topic)
    hist[category] = hist[category][-300:]
    with open(TOPIC_HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=2)


def pick_evergreen_topic(category, existing_titles):
    """블로그 주제 안에서, 이미 쓴 글과 겹치지 않는 '검색되는 질문' 하나를 고른다."""
    niche = BLOG_NICHE[category]
    kst = datetime.timezone(datetime.timedelta(hours=9))
    month = datetime.datetime.now(kst).month
    used = existing_titles + _load_topic_history().get(category, [])
    angle = random.choice(niche["angles"])
    raw = _call_gemini_text(
        None,
        f"블로그 주제: {niche['topic']}\n독자: {niche['reader']}\n이번 글의 방향: {angle}\n현재: {month}월(계절감 참고)\n\n"
        "이 독자가 네이버·구글에 실제로 검색할 법한 구체적인 질문형 글감 8개를 제안해. 조건:\n"
        "- 1년 뒤에 읽어도 쓸모 있는 정보(특정 날짜의 뉴스·행사·시세·날씨·운세 금지)\n"
        "- 하나의 글에서 끝까지 답할 수 있을 만큼 구체적 (예: '제주 2박3일 뚜벅이 코스 짜는 법', 'ETF 총보수 비교하는 법')\n"
        "- 아래 이미 쓴 글과 겹치지 않게\n"
        "JSON 배열로만 답해: [\"글감1\", ...]\n\n이미 쓴 글(일부):\n" + "\n".join(f"- {t}" for t in used[-80:]),
        temperature=0.9, max_output_tokens=1024,
    )
    try:
        cands = json.loads(re.search(r"\[.*\]", raw, re.DOTALL).group(0))
    except Exception:
        cands = []
    for c in cands:
        c = str(c).strip()
        if not c or any(w in c for w in BANNED_TOPIC_WORDS):
            continue
        if not is_recent_duplicate(c, used, threshold=0.3):
            return c
    return None


def research_topic(topic):
    """[2026-12-19] Tavily 월 한도 소진(432)으로 발행이 멈춰 제미나이 구글 검색으로 교체. (자료, [(제목, url)])"""
    prompt = (f"'{topic}'에 답하는 글을 쓰기 위한 자료를 웹에서 검색해 정리해줘.\n"
              "- 공식 기관·운영사·제도 안내 페이지를 우선하고, 서로 다른 곳 3곳 이상을 확인\n"
              "- 확인된 사실만 항목별로 자세히(요금·시간·조건·절차·예외·주의점). 수치에는 기준 시점을 같이\n"
              "- 출처끼리 다르거나 확인되지 않는 내용은 '확인 필요'로 표시\n- 한국어로 2,500자 이상, 개인 후기·추측 제외")
    for model in (GEMINI_MODEL_PRIMARY, GEMINI_MODEL_FALLBACK):
        try:
            res = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}",
                json={"contents": [{"parts": [{"text": prompt}]}], "tools": [{"google_search": {}}],
                      "generationConfig": {"temperature": 0.2, "maxOutputTokens": 8192}}, timeout=180)
            res.raise_for_status()
            cand = res.json()["candidates"][0]
            text = "".join(p.get("text", "") for p in cand["content"]["parts"]).strip()
            sources, seen = [], set()
            for c in cand.get("groundingMetadata", {}).get("groundingChunks", []):
                web = c.get("web") or {}
                try:  # 구글 중계 주소 → 실제 주소
                    url = requests.get(web.get("uri", ""), timeout=10, allow_redirects=False).headers.get("Location", "")
                except Exception:
                    continue
                if url.startswith("http") and url not in seen:
                    seen.add(url)
                    sources.append((web.get("title") or "참고 자료", url))
                if len(sources) >= 6:
                    break
            if len(text) >= 1500 and len(sources) >= 2:
                return text, sources
            print(f"⚠️ [{model}] 조사 자료 부족: {len(text)}자, 출처 {len(sources)}곳")
        except Exception as e:
            print(f"⚠️ [{model}] 자료 조사 실패: " + re.sub(r"key=[^&\s]+", "key=***", str(e)))
    return "", []


def write_evergreen_post(category, topic, research):
    niche = BLOG_NICHE[category]
    disclaimer = ("<p class=\"ad\">※ 이 글은 일반적인 정보 제공을 위한 것이며 투자 권유가 아닙니다. "
                  "투자 판단과 책임은 본인에게 있습니다.</p>") if category == "stock" else ""

    system_prompt = f"""
    당신은 '{niche['topic']}' 분야 블로그의 편집자입니다. 독자는 {niche['reader']}입니다.
    오늘 글의 질문: "{topic}"
    목표: 이 질문을 검색한 사람이 다른 글을 더 찾아볼 필요가 없을 만큼, 구체적이고 정리된 답을 주는 것.

    🚨 [반드시 지킬 것]
    1. 제공된 [조사 자료]의 사실만 근거로 쓰세요. 자료에 없는 가격·수치·날짜·규정은 만들지 말고,
       필요하면 "정확한 금액은 공식 사이트에서 확인" 식으로 확인 경로를 안내하세요.
    2. 직접 가보거나 써본 것처럼 쓰지 마세요("가보니", "먹어보니" 금지). 정리·비교·해설자의 시점으로 쓰세요.
    3. 자료 문장을 그대로 옮기지 말고, 독자 입장에서 다시 구성하세요(단계별 방법, 비교 기준, 선택 팁, 흔한 실수).
    4. 본문(태그 제외) 3,000자 이상. 같은 말 반복이나 어디에나 붙는 일반론으로 분량을 채우지 마세요.
    5. 마크다운 기호(```, **, #) 금지. 순수 HTML만.

    [글 구조 — 순서 유지]
    <h2>검색어가 앞에 오는 명확한 제목 (예: 제주 2박3일 뚜벅이 코스, 버스로 도는 법)</h2>
    <p>이 글이 누구에게, 무엇을 해결해주는지 2~3문장</p>
    <blockquote>핵심 답 3줄 요약 (바쁜 독자용)</blockquote>
    [IMAGE_1]
    <h2>소제목 1</h2> 본문 (필요하면 <h3>로 세분)
    <h2>소제목 2</h2> 본문
    <table><thead><tr><th>비교 항목</th><th>내용</th></tr></thead><tbody><tr><td>..</td><td>..</td></tr></tbody></table>
      (비교·정리할 데이터가 자료에 있을 때만. 없으면 표 생략)
    [IMAGE_2]
    <h2>소제목 3 (선택 팁 / 흔한 실수 / 체크리스트 중 글에 맞는 것)</h2> <ul><li>..</li></ul>
    <h2>자주 묻는 질문</h2>
    <h3>Q. 질문</h3><p>A. 2~4문장 답</p> (3~4개)
    <h2>정리</h2> <p>결론 2~3문장</p>
    """
    html_content = _call_gemini_text(system_prompt, f"[조사 자료]\n{research}", temperature=0.7,
                                     max_output_tokens=8192)
    html_content = re.sub(r'^```[a-zA-Z]*\n', '', html_content)
    html_content = re.sub(r'```$', '', html_content).strip().replace('**', '')

    title = topic
    if h2 := re.search(r'<h2>(.*?)</h2>', html_content, re.DOTALL):
        title = re.sub(r'<[^>]+>', '', h2.group(1)).strip()
        html_content = html_content.replace(h2.group(0), '', 1).strip()

    # 이미지 마커는 attach_images()가 채운다([IMAGE_1]은 비우고 대표 카드는 맨 위, 사진은 [IMAGE_2])
    html_content += build_faq_jsonld(html_content) + disclaimer
    return title, html_content


def attach_images(category, title, body):
    """[v8] 대표 정보 카드(맨 위) + 주제 사진 1장([IMAGE_2] 자리). 이미지 실패는 발행을 막지 않는다."""
    import blog_images as bi
    made = []  # (경로, 위치, alt, 캡션)
    try:  # [2026-12-19] 글자 카드를 없애고 한 번 생성한 2x2에서 대표·본문 사진을 고른다
        photos = bi.generate_photo_pair(xai_client, _call_gemini_text, category, title)
        made.append((photos[0], "top", title, None))
        made.append((photos[1], "mid", title, None))
    except Exception as e:
        print(f"⚠️ 사진 생성 실패: {e}")

    chart_label = None
    plain = re.sub(r"\s+", " ", re.sub(r"<script.*?</script>|<[^>]+>", " ", body, flags=re.DOTALL))
    try:
        spec = bi.extract_chart_spec(_call_gemini_text, title, plain)
        if spec:
            made.append((bi.render_chart(spec, category, "_chart.png"), "chart",
                         f"{spec.get('title', '')}: " + ", ".join(f"{l} {v:g}{spec.get('unit', '')}"
                                                               for l, v in zip(spec["labels"], spec["values"])),
                         None))
            chart_label = spec["labels"][0]
            print(f"📊 도표 생성: {spec.get('title')} ({spec['type']})")
    except Exception as e:
        print(f"⚠️ 도표 생성 실패: {e}")

    route_label = None
    if category == "travel":
        try:
            rspec = bi.extract_route_spec(_call_gemini_text, title, plain)
            if rspec:
                alt = (rspec.get("title") or "코스") + ": " + " / ".join(
                    f"{d.get('label', '')} " + " → ".join(d["stops"]) for d in rspec["days"])
                made.append((bi.render_route(rspec, category, "_route.png"), "route", alt, None))
                route_label = rspec["days"][0]["stops"][0]
                print(f"🗺️ 동선도 생성: {alt[:80]}")
        except Exception as e:
            print(f"⚠️ 동선도 생성 실패: {e}")

    urls = bi.publish_files([m[0] for m in made], category) if made else None
    srcs = urls or [bi.to_data_uri(m[0]) for m in made]
    top_html, mid_html, chart_html, route_html = "", "", "", ""
    for (path, where, alt, caption), src in zip(made, srcs):
        tag = (f'<figure{" class=" + chr(34) + "top" + chr(34) if where == "top" else ""}>'
               f'<img src="{src}" alt="{html.escape(alt)}"></figure>')
        if where == "top":
            top_html = tag
        elif where == "chart":
            chart_html = tag
        elif where == "route":
            route_html = tag
        else:
            mid_html = tag
    body = body.replace("[IMAGE_1]", "").replace("[IMAGE_2]", mid_html)
    body = re.sub(r"\[IMAGE_\d+\]", "", body)
    if mid_html and mid_html not in body:  # 마커가 빠졌으면 두 번째 소제목 앞에 넣는다
        h2s = [m.start() for m in re.finditer(r"<h2", body)]
        at = h2s[1] if len(h2s) > 1 else len(body)
        body = body[:at] + mid_html + body[at:]
    def _insert_after_mention(body, tag, label):
        """label이 처음 나온 목록/표/문단 바로 뒤에 넣고, 못 찾으면 '자주 묻는 질문' 앞에 넣는다."""
        at = -1
        first = body.find(label) if label else -1
        if first != -1:
            ends = [(body.find(t, first), t) for t in ("</ul>", "</ol>", "</table>", "</p>")]
            ends = [(i, t) for i, t in ends if i != -1]
            if ends:
                i, t = min(ends)
                at = i + len(t)
        if at == -1:
            faq = re.search(r"<h2[^>]*>[^<]*자주 묻는", body)
            at = faq.start() if faq else len(body)
        return body[:at] + tag + body[at:]

    if route_html:
        body = _insert_after_mention(body, route_html, route_label)
    if chart_html:
        body = _insert_after_mention(body, chart_html, chart_label)
    return top_html, body


def magazine_wrap(category, top, body, tail, has_photo, date=None):
    """본문을 잡지형 틀(.jm)에 담는다. 표는 휴대폰에서 옆으로 밀어 볼 수 있게 감싼다."""
    from solo_magazine import CSS
    kst = datetime.timezone(datetime.timedelta(hours=9))
    date = date or datetime.datetime.now(kst)
    name = {"travel": "여행 준비", "stock": "투자 공부", "food": "음식", "it": "디지털", "news": "생활"}.get(category, "가이드")
    body = re.sub(r"(<table.*?</table>)", r'<div class="tw">\1</div>', body, flags=re.DOTALL)
    note = '<p class="credit">본문의 분위기 사진은 AI로 만든 이미지예요. 실제 장소나 화면과 다를 수 있어요.</p>' if has_photo else ""
    return (f'{CSS}\n<div class="jm"><div class="mast"><span>{name}</span><span>{date:%Y. %m. %d}</span></div>'
            f'{top}{body}{tail}{note}</div>')


def body_chars(html_content):
    return len(re.sub(r"\s+", " ", re.sub(r"<script.*?</script>|<[^>]+>", " ", html_content, flags=re.DOTALL)).strip())


def sources_html(sources):
    if not sources:
        return ""
    items = "".join(f'<li><a href="{html.escape(u)}" target="_blank" rel="nofollow noopener">{html.escape(t)}</a></li>'
                    for t, u in sources if u)
    kst = datetime.timezone(datetime.timedelta(hours=9))
    stamp = datetime.datetime.now(kst).strftime("%Y년 %m월 %d일")
    return (f'<h2>참고 자료</h2><ul class="src">{items}</ul>'
            f'<p class="ad">{stamp} 기준 공개 자료를 정리한 글입니다. '
            f'가격·수수료·운영 정보는 바뀔 수 있으니 방문·가입 전 공식 채널에서 한 번 더 확인하세요.</p>')


def blog_info_footer(blog_id):
    """소개·문의·개인정보처리방침 링크 — 테마 상단 메뉴에 페이지 목록이 안 보여서, 심사자가 어느 글에서든
    운영자 정보에 닿을 수 있게 글 하단에 붙인다."""
    try:
        pages = _get_blogger_service().pages().list(blogId=blog_id, status="LIVE").execute().get("items", [])
    except Exception:
        return ""
    links = " · ".join(f'<a href="{p["url"]}">{html.escape(p["title"])}</a>'
                       for p in sorted(pages, key=lambda p: p["title"] != "소개"))
    return f'<p class="credit">블로그 안내: {links}</p>' if links else ""


def run_evergreen(category, blog_id):
    """주제 선정 → 자료 조사 → 작성 → 품질 검사 → 발행. 품질 기준을 못 넘으면 발행하지 않는다."""
    existing = get_recent_post_titles(blog_id, max_results=200)
    for attempt in range(3):
        topic = pick_evergreen_topic(category, existing)
        if not topic:
            continue
        research, sources = research_topic(topic)
        if len(research) < 1500:
            print(f"⚠️ 자료 부족 — 다른 주제로: {topic}")
            continue
        print(f"✅ 주제: {topic} (자료 {len(sources)}건)")
        title, body = write_evergreen_post(category, topic, research)
        n = body_chars(body)
        if n < MIN_BODY_CHARS or body.count("<h2") < 3:
            print(f"⚠️ 품질 미달({n}자, h2 {body.count('<h2')}개) — 재작성")
            title, body = write_evergreen_post(category, topic, research)
            n = body_chars(body)
        if n < MIN_BODY_CHARS or is_recent_duplicate(title, existing):
            print(f"⚠️ 품질/중복 기준 미달({n}자) — 다른 주제로")
            continue
        top, body = attach_images(category, title, body)
        body = magazine_wrap(category, top, body, sources_html(sources) + blog_info_footer(blog_id), bool(top))
        url = post_to_blogger(blog_id, title, body, labels=[BLOG_LABEL.get(category, category)])
        _save_topic_history(category, topic)
        send_telegram(f"📝 [{category.upper()}] 정보글 발행\n{title}\n{n:,}자 · 참고자료 {len(sources)}건\n👉 {url}")
        return True
    send_telegram(f"⏭️ [{category.upper()}] 품질 기준(본문 {MIN_BODY_CHARS}자·자료 확보)을 넘는 글을 못 만들어 오늘은 건너뜀")
    return False


# ==========================================
# 4. Blogger 발행 + 최근 포스트 조회(중복체크용)
# ==========================================
def _get_blogger_service():
    token_info = json.loads(GOOGLE_OAUTH_TOKEN_STR)
    creds = Credentials.from_authorized_user_info(token_info, SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return build('blogger', 'v3', credentials=creds)


def get_recent_post_titles(blog_id, max_results=5):
    """[NEW] 중복체크용 — 해당 블로그의 최근 발행 포스트 제목들을 가져온다."""
    try:
        service = _get_blogger_service()
        posts = service.posts().list(blogId=blog_id, maxResults=max_results, fetchBodies=False).execute()
        return [p.get("title", "") for p in posts.get("items", [])]
    except Exception as e:
        print(f"⚠️ 최근 포스트 조회 실패(중복체크 건너뜀): {e}")
        return []


def post_to_blogger(blog_id, title, content, labels=None):
    service = _get_blogger_service()
    body = {"title": title, "content": content}
    if labels:
        body["labels"] = labels
    request = service.posts().insert(blogId=blog_id, body=body, isDraft=False)
    return request.execute().get('url')

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--category", required=True)
    parser.add_argument("--reference_url", default="")
    parser.add_argument("--topic", default="")
    parser.add_argument("--with_longform", action="store_true", help="같은 소재로 롱폼 대본도 생성해서 텔레그램으로 보냄")
    parser.add_argument("--mode", choices=["evergreen", "news"], default="evergreen",
                        help="evergreen(기본, v7): 주제 안의 검색 질문을 여러 자료로 답하는 정보글 / news: 예전 뉴스 요약 방식")
    args = parser.parse_args()

    category = args.category
    if category == "auto":
        hour = (datetime.datetime.utcnow() + datetime.timedelta(hours=9)).hour
        mapping = {(7,12,17): "news", (8,13,18): "it", (9,14,19): "stock", (10,15,20): "travel", (11,16,21): "food"}
        category = next((v for k, v in mapping.items() if hour in k), "news")

    blog_id = BLOG_REGISTRY.get(category)
    if not blog_id: exit(1)

    # 🌟 [v7] 기본은 에버그린 정보글. 롱폼 대본(--with_longform)은 뉴스 모드에서만 쓰던 기능이라 건너뛴다.
    if args.mode == "evergreen" and not args.reference_url:
        run_evergreen(category, blog_id)
        exit(0)

    recent_titles = get_recent_post_titles(blog_id, max_results=5)
    # 🚨 [v6] 2026-09-19: AdSense가 brandnew901을 '가치 없는 콘텐츠'로 거절. 원인 조사 결과
    # 3~4월에 동일 제목 글이 블로그당 최대 81개까지 중복 발행돼 있었음(예: "✨ 막 찍어도 인생샷,
    # 핫플레이스 공간 투어 심층 리뷰" 81회). 기존 중복검사는 (1) '소재 제목'만 보고 (2) 최근 5개와만
    # 비교해서, 최종 발행 제목은 아무 검사도 받지 않고 나갔다. 발행 직전에 최종 제목을 넓은
    # 범위(60개)와 대조하는 안전장치를 둔다.
    recent_titles_wide = get_recent_post_titles(blog_id, max_results=60)

    ref_url = args.reference_url
    if ref_url:
        ref_content, topic, _ = fetch_reference_content(ref_url)
    else:
        ref_content, topic, ref_url = generate_auto_topic(category, recent_titles=recent_titles)
        if ref_content and ref_url:
            # 🚨 [v2] 같은 원문 기사가 다음날 또 소재로 뽑히지 않도록 채택 즉시 기록
            # (자동 선정된 경우만 — --reference_url로 수동 지정한 건 기록하지 않음)
            mark_source_url_used(category, ref_url)

    if not ref_content:
        print("❌ 유효한 기사 팩트를 찾지 못해 포스팅을 중단합니다.")
        send_telegram(f"⚠️ [{category.upper()}] 백업 엔진까지 가동했으나 최근 48시간 이내의 적합한 뉴스를 찾지 못했습니다.")
        exit(0)

    photo_prompt = create_photo_prompt(category, topic, ref_content)
    image_paths = generate_and_split_images_xai(photo_prompt, use_character=(category in CHARACTER_CATEGORIES))
    images = image_paths_to_b64(image_paths)
    title, html_output = write_blog_post(category, images, ref_content, topic)

    # 🚨 [v6] 최종 제목 중복 차단 — 겹치면 딱 한 번 다시 써보고, 그래도 겹치면 발행을 포기한다.
    # 하루 거르는 편이 같은 제목을 또 쌓는 것보다 낫다(AdSense 거절의 직접 원인이었음).
    if is_recent_duplicate(title, recent_titles_wide):
        print(f"⚠️ 최종 제목이 최근 글과 중복 — 재작성 시도: {title}")
        title, html_output = write_blog_post(category, images, ref_content, topic)
        if is_recent_duplicate(title, recent_titles_wide):
            print(f"❌ 재작성 후에도 중복 — 발행을 건너뜁니다: {title}")
            send_telegram(
                f"⏭️ [{category.upper()}] 최종 제목이 최근 60개 글과 중복이라 발행을 건너뛰었습니다.\n"
                f"📝 {title}\n(같은 제목 반복 발행을 막는 안전장치)")
            exit(0)

    # [NEW] 쿠팡 관련 상품 섹션 삽입 (본문 출처 링크보다 먼저)
    html_output = inject_coupang_section(html_output, category, topic, ref_content)

    if ref_url:
        html_output += f'<br><br><hr><div style="text-align:center; margin-top: 40px;"><p style="font-size: 1.15em; font-weight: bold;">🔗 <a href="{ref_url}" target="_blank" style="color: #d32f2f; text-decoration: none;">오늘의 최신 기사 원문 출처 보기</a></p></div>'

    try:
        post_url = post_to_blogger(blog_id, title, html_output)
        send_telegram(f"⚡ [{category.upper()}] 최신 심층 분석 칼럼 발행 완료!\n📝 {title}\n👉 {post_url}")
    except Exception as e:
        print(f"❌ 최종 업로드/알림 에러: {e}")
        exit(1)

    # [NEW] 롱폼 대본 생성 — 지정 유튜버 채널이 있는 카테고리는 그 채널 최신 영상을 재가공,
    # 없으면 기존처럼 블로그와 같은 소재로 생성
    if args.with_longform:
        try:
            creator_source = pick_creator_source(category)
            if creator_source:
                script = generate_longform_script_from_transcript(creator_source)
                send_longform_script_telegram(
                    category, creator_source["title"], script,
                    source_note=f"(출처: {creator_source['creator']} 영상 재가공 — {creator_source['url']})\n"
                )
            else:
                script = generate_longform_script(category, topic, ref_content)
                send_longform_script_telegram(category, topic, script, source_note="(블로그와 같은 소재로 자동 생성됨)\n")
        except Exception as e:
            print(f"⚠️ 롱폼 대본 생성/전송 실패: {e}")
