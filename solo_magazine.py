# -*- coding: utf-8 -*-
"""[2026-12-19] 자취템 블로그 — 잡지형 비교 가이드.

예전 방식: 상품 1개를 '솔직 후기'처럼 쓰고 같은 인물 사진을 4등분해 줄줄이 넣음(써 보지 않은 상품이라 문제).
새 방식: 한 주제로 실제 판매 상품 3개를 가격·스펙으로 비교하고 고르는 기준을 정리한다.
  - 이미지는 여전히 1회 생성(2x2) → 사람 없는 정물 장면 4컷을 원본 해상도로 잘라 크기를 달리해 배치
  - 이미지 파일은 저장소에 올려 주소로 연결(base64로 글이 무거워지지 않게)
  - 자료에 없는 숫자, 써 본 척하는 표현은 발행 전에 걸러낸다
"""
import datetime
import html
import json
import os
import random
import re

import requests

import auto_soloitems as solo

MODELS = ("gemini-3.8-flash", "gemini-3.5-flash-lite")

# 검색어: (분류, 화면에 쓸 분류명)
TOPICS = [
    ("1구 인덕션", "주방"), ("미니 전기밥솥", "주방"), ("1인용 전자레인지", "주방"), ("소형 에어프라이어", "주방"),
    ("전기포트", "주방"), ("미니 냉장고", "주방"), ("틈새 수납장", "수납"), ("이동식 트롤리 선반", "수납"),
    ("접이식 테이블", "가구"), ("협탁", "가구"), ("행거", "수납"), ("언더베드 수납함", "수납"),
    ("미니 건조기", "세탁"), ("소형 세탁기", "세탁"), ("접이식 빨래건조대", "세탁"), ("스팀다리미", "세탁"),
    ("무선 청소기", "청소"), ("핸디 청소기", "청소"), ("돌돌이 테이프클리너", "청소"), ("제습기 원룸", "계절"),
    ("가습기", "계절"), ("전기요", "계절"), ("미니 온풍기", "계절"), ("문풍지", "계절"), ("암막커튼", "침실"),
    ("토퍼 매트리스", "침실"), ("무드등", "침실"), ("멀티탭", "생활"), ("샤워기 필터", "욕실"), ("욕실 선반", "욕실"),
]

EXPERIENCE = re.compile(r"후기|리뷰|내돈내산|써\s?봤|써\s?보니|써\s?본|사용해\s?(보니|봤)|체험|인생템|구원템|강추|최저가|1위|100%|완벽|자료에|자료상")

PROMPT = """당신은 1인 가구 생활 잡지의 에디터입니다. 아래 '판매 상품 3개'를 비교하는 구매 가이드를 씁니다.
독자는 원룸에 사는 20~30대. 문장은 짧고 담백한 존댓말("~해요" 체). 광고 문구, 느낌표, 이모지 금지.

[반드시 지킬 것]
- 우리는 이 상품들을 써 보지 않았습니다. 후기·리뷰·써 보니·체험·인생템 같은 말과 사용감 평가를 쓰지 마세요.
- 숫자는 [자료]에 적힌 것만 그대로 쓰세요. 자료에 없는 소비전력·크기·시간·온도는 쓰지 말고, 상품 페이지에서 확인하라고 안내하세요.
- 최저가·1위·완벽 같은 단정 금지. 특정 상품이 무조건 좋다고 하지 말고 '어떤 사람에게 맞는지'로 쓰세요.
- specs에는 [자료]의 그 상품 항목만. 세 상품에 공통으로 있는 항목을 우선하고, 모르면 빼세요.
- 독자에게 '자료'라는 말을 하지 마세요. 모르는 내용은 질문으로도 꺼내지 마세요. FAQ는 답할 수 있는 것만.
- 상품 text에는 specs에 적은 수치를 반복하지 말고, 그 특징이 어떤 생활에 맞는지 쓰세요.
- 소비전력이 큰 전열 제품은 멀티탭보다 벽면 콘센트를 권하세요.
- short_name은 상품명에 있는 단어만으로 18자 이내.

JSON으로만 답하세요:
{"title":"검색어가 앞에 오는 정보형 제목 32자 이내",
 "deck":"이 글의 핵심을 담은 한 문장 38자 이내",
 "lead":"무엇을 해결하는 글인지 2~3문장",
 "summary":["핵심 1 (35자 이내)","핵심 2","핵심 3"],
 "criteria":[{"name":"기준 이름 8자 이내","text":"왜 중요하고 어떻게 확인하는지 2~3문장"},{...},{...}],
 "quote":"본문을 대표하는 짧은 문장 30자 이내",
 "products":[{"i":상품번호,"short_name":"","fit":"이런 분께 맞아요: 25자 이내","text":"특징 2문장","specs":[{"label":"","value":""}]}, 3개],
 "checks":[{"name":"확인할 것 12자 이내","text":"1~2문장"},{...},{...}],
 "faq":[{"q":"","a":"2문장"},{"q":"","a":""}],
 "closing":"마무리 2문장",
 "labels":["태그","태그","태그"],
 "scenes":["영어 장면 묘사 4개. 이 주제와 어울리는 사람 없는 정물/공간. 1:방 전체가 보이는 넓은 구도 2:소품 클로즈업 3:위에서 내려다본 구도 4:창가 빛이 드는 구도"]}
"""


def ask(prompt, search=False, as_json=False, temperature=0.6):
    cfg = {"temperature": temperature, "maxOutputTokens": 8192}
    if as_json:
        cfg["response_mime_type"] = "application/json"
    last = None
    for model in MODELS:
        payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg}
        if search:
            payload["tools"] = [{"google_search": {}}]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={solo.GEMINI_API_KEY}"
        try:
            res = solo.post_with_retry(url, payload, timeout=120)
            text = "".join(p.get("text", "") for p in res.json()["candidates"][0]["content"]["parts"])
            if not as_json:
                return text.strip()
            data = solo.extract_pure_json(text)
            if data:
                return data
            last = "JSON 해석 실패"
        except Exception as e:
            last = re.sub(r"key=[^&\s]+", "key=***", str(e))
        print(f"⚠️ [{model}] {last}")
    raise RuntimeError(f"글 생성 실패: {last}")


# ------------------------------------------------------------------ 상품 고르기
def choose_topic(recent_titles):
    recent = " ".join(recent_titles).replace(" ", "")
    fresh = [t for t in TOPICS if not any(w in recent for w in [t[0].split()[-1]])]
    return random.choice(fresh or TOPICS)


def choose_products(keyword):
    found = [p for p in solo.coupang_search_products(keyword, limit=10)
             if p.get("productImage") and p.get("productUrl") and p.get("productPrice")]
    if len(found) < 3:
        return []
    listing = "\n".join(f"{i}. {p['productName']} / {p['productPrice']}원" for i, p in enumerate(found))
    got = ask(f"'{keyword}' 비교 글에 넣을 상품 3개를 골라줘. 같은 종류여야 하고(부속품·업소용·세트 묶음 제외), "
              f"제조사나 가격대가 서로 다르게. 같은 상품의 색상 차이는 하나만.\n{listing}\n"
              'JSON으로만: {"pick":[번호,번호,번호]}', as_json=True, temperature=0.1)
    idx = [i for i in dict.fromkeys(got.get("pick", [])) if isinstance(i, int) and 0 <= i < len(found)][:3]
    return [found[i] for i in idx] if len(idx) == 3 else []


def research(products):
    """상품별로 따로 검색해 스펙이 서로 섞이지 않게 한다."""
    out = []
    for p in products:
        try:
            t = ask(f"'{p['productName']}' 판매 상품의 스펙을 웹에서 검색해 확인되는 것만 4~6개 '항목: 값'으로 한 줄씩 적어줘. "
                    "이 모델의 정보가 아니거나 확실하지 않으면 빼고, 하나도 없으면 '없음'이라고만 답해.", search=True, temperature=0.1)
        except Exception as e:
            print(f"⚠️ 스펙 검색 실패: {e}")
            t = "없음"
        out.append(t)
    return out


# ------------------------------------------------------------------ 글쓰기와 검사
def _nums(t):
    return set(re.findall(r"\d+(?:\.\d+)?", str(t).replace(",", "")))


def _walk(obj, fn):
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [_walk(x, fn) for x in obj]
    if isinstance(obj, dict):
        return {k: (v if k in ("i", "scenes") else _walk(v, fn)) for k, v in obj.items()}
    return obj


def problems(d, allowed):
    bad = []
    _walk(d, lambda s: bad.append(s) if (EXPERIENCE.search(s) or _nums(s) - allowed) else s)
    return bad


def write(keyword, products, specs):
    source = "\n\n".join(f"[상품 {i}] {p['productName']}\n가격: {p['productPrice']:,}원\n{s}"
                         for i, (p, s) in enumerate(zip(products, specs)))
    allowed = _nums(source) | _nums(keyword) | {"1", "2", "3"}
    prompt = f"{PROMPT}\n[주제] {keyword} 고르는 법\n[자료]\n{source}"
    best = None
    for n in range(3):
        d = ask(prompt, as_json=True)
        if len(d.get("products") or []) != 3 or len(d.get("criteria") or []) < 3 or len(d.get("scenes") or []) < 4 \
                or sorted(x.get("i") for x in d["products"]) != [0, 1, 2]:
            print("⚠️ 구성이 모자라 다시 씀")
            continue
        bad = problems(d, allowed)
        if best is None or len(bad) < len(best[1]):
            best = (d, bad)
        if not bad:
            break
        print(f"⚠️ 걸러야 할 문장 {len(bad)}개: {bad[:4]}")
        prompt += "\n\n다음 문장은 자료에 없는 숫자나 금지 표현이 있어 다시 쓰세요:\n" + "\n".join(f"- {b}" for b in bad[:12])
    if best is None:
        raise RuntimeError("글 구성을 만들지 못함")
    d = best[0]

    def clean(s):  # 끝까지 남은 문제 문장은 빼고 발행한다
        keep = [x for x in re.split(r"(?<=[.?])\s+", s) if not EXPERIENCE.search(x) and not (_nums(x) - allowed)]
        return solo.sanitize_text(" ".join(keep))
    d = _walk(d, clean)
    for x in d["products"]:
        own = _nums(specs[x["i"]]) | _nums(products[x["i"]]["productName"])
        x["specs"] = [s for s in (x.get("specs") or []) if s.get("label") and s.get("value")
                      and not (_nums(s["value"]) - own)][:4]
        full = products[x["i"]]["productName"]
        if not x.get("short_name") or any(w not in full for w in x["short_name"].split()):
            x["short_name"] = " ".join(full.split(",")[0].split()[:4])
    if len(d.get("title") or "") < 8:
        d["title"] = f"{keyword} 고르는 법, 세 가지 제품 비교"
    for k in ("deck", "lead", "closing"):
        if not d.get(k):
            raise RuntimeError(f"검사 후 '{k}'가 비어 발행하지 않음")
    return d


# ------------------------------------------------------------------ 사진
def make_photos(scenes, tag):
    """한 번만 생성해서 4컷으로 자른다. 컷마다 쓰임에 맞는 비율로 다듬는다."""
    from PIL import Image, ImageOps
    pos = ("Top-left", "Top-right", "Bottom-left", "Bottom-right")
    prompt = ("A 2x2 contact sheet of four separate interior magazine photographs, equal panels, no borders. "
              + " ".join(f"{p}: {s.strip().rstrip('.')}." for p, s in zip(pos, scenes[:4]))
              + " Same small modern Korean studio apartment and same color palette in all four: warm white walls, pale oak, "
                "one muted green accent. Soft daylight, real camera look, 50mm, gentle film tones, lots of negative space, tidy. "
                "No people, no hands, no text, no letters, no logos, no numbers.")
    raw = f"_mag_{tag}.jpg"
    if not solo.generate_xai_image(prompt, raw, aspect_ratio="16:9"):
        return []
    img = Image.open(raw).convert("RGB")
    w, h = img.width // 2, img.height // 2
    m = int(w * 0.02)
    outs = []
    for n, ratio in enumerate(((16, 9), (4, 5), (4, 5), (21, 9))):
        x, y = (n % 2) * w, (n // 2) * h
        c = img.crop((x + m, y + m, x + w - m, y + h - m))
        k = min(c.width / ratio[0], c.height / ratio[1])
        c = ImageOps.fit(c, (int(ratio[0] * k), int(ratio[1] * k)), Image.Resampling.LANCZOS)
        out = f"_mag_{tag}_{n}.jpg"
        c.save(out, "JPEG", quality=88, optimize=True, progressive=True)
        outs.append(out)
    os.remove(raw)
    return outs


def photo_urls(paths):
    import blog_images
    data = [blog_images.to_data_uri(p) for p in paths]
    return (blog_images.publish_files(paths, "solo") or data) if paths else []


# ------------------------------------------------------------------ 화면
CSS = """<style>
@import url('https://fonts.googleapis.com/css2?family=Noto+Serif+KR:wght@500;700&family=Noto+Sans+KR:wght@400;500;700&display=swap');
.jm,.jm *{box-sizing:border-box}
.jm{--ink:#17191c;--sub:#62676d;--line:#dcdfe1;--green:#2f5a47;font-family:'Noto Sans KR',sans-serif;color:var(--ink);font-size:17px;line-height:1.85;word-break:keep-all;overflow-wrap:break-word;letter-spacing:-.01em}
.jm p{margin:0 0 1em;color:inherit;font-size:inherit;line-height:inherit}
.jm img{display:block;width:100%;height:auto;max-width:100%;border:0;padding:0;margin:0}
.jm a{color:inherit;text-decoration:none}
.jm .ad{font-size:13px;color:var(--sub);margin-bottom:20px}
.jm .mast{display:flex;justify-content:space-between;gap:12px;border-top:3px solid var(--ink);border-bottom:1px solid var(--line);padding:10px 0;font-size:13px;font-weight:700;margin-bottom:20px}
.jm .mast span:last-child{font-weight:400;color:var(--sub)}
.jm .deck{font-family:'Noto Serif KR',serif;font-weight:700;font-size:30px;line-height:1.45;letter-spacing:-.03em;margin:30px 0 18px}
.jm h2{font-family:'Noto Serif KR',serif;font-weight:700;font-size:26px;line-height:1.4;letter-spacing:-.03em;color:var(--ink);margin:72px 0 24px;padding-top:16px;border-top:1px solid var(--ink)}
.jm h3{font-size:18px;font-weight:700;line-height:1.5;color:var(--ink);margin:0 0 6px}
.jm .sum{margin:32px 0 0;padding:22px 24px;background:#f1f4f2;list-style:none}
.jm .sum li{margin:0;padding:9px 0;font-weight:500;line-height:1.6;border-top:1px solid #d9e0dc}
.jm .sum li:first-child{border-top:0}
.jm .row{display:grid;grid-template-columns:140px 1fr;gap:20px;padding:20px 0;border-top:1px solid var(--line)}
.jm h2+.row,.jm h2+.item{border-top:0;padding-top:0}
.jm .row p{margin:0}
.jm .row h3{color:var(--green)}
.jm .pair{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:40px 0}
.jm .pair>div:last-child{margin-top:44px}
.jm .q{font-family:'Noto Serif KR',serif;font-weight:500;font-size:25px;line-height:1.6;letter-spacing:-.03em;text-align:center;color:var(--green);margin:56px auto;max-width:18em}
.jm .item{display:grid;grid-template-columns:240px 1fr;gap:28px;padding:30px 0;border-top:1px solid var(--line);align-items:start}
.jm .pic{background:#fff;border:1px solid var(--line);aspect-ratio:1/1;display:flex;align-items:center;justify-content:center;padding:14px}
.jm .pic img{max-height:100%;object-fit:contain}
.jm .fit{font-size:14px;color:var(--green);font-weight:700;margin:0 0 4px}
.jm .item h3{font-size:20px;margin-top:0}
.jm .price{font-size:20px;font-weight:700;margin:0 0 10px}
.jm dl{display:grid;grid-template-columns:auto 1fr;gap:4px 16px;margin:0 0 16px;font-size:15px;line-height:1.6}
.jm dt{color:var(--sub);margin:0}.jm dd{margin:0}
.jm .go{display:inline-block;border:1px solid var(--ink);padding:9px 18px;font-size:15px;font-weight:700;line-height:1.5}
.jm .go:hover{background:var(--ink);color:#fff}
.jm .wide{margin:64px 0 0}
.jm blockquote{margin:32px 0;padding:22px 24px;background:#f1f4f2;border:0;font-size:inherit;font-style:normal;font-weight:500;line-height:1.75;text-align:left;color:var(--ink);quotes:none}
.jm blockquote::before,.jm blockquote::after{content:none}
.jm .tw{overflow-x:auto;margin:28px 0}
.jm table{width:100%;min-width:460px;border-collapse:collapse;font-size:15px;line-height:1.6;border-top:2px solid var(--ink)}
.jm th,.jm td{padding:12px 14px 12px 0;border:0;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;background:none;color:var(--ink)}
.jm th{font-weight:700;color:var(--green)}
.jm ul:not(.sum),.jm ol{margin:0 0 1.4em;padding-left:1.2em}.jm ul:not(.sum) li,.jm ol li{margin:0 0 .5em}
.jm p+h3,.jm ul+h3,.jm .tw+h3{margin-top:34px}
.jm figure{margin:40px 0}.jm figure.top{margin:0 0 28px}
.jm .src a{border-bottom:1px solid var(--line)}
.jm .credit{margin-top:56px;padding-top:16px;border-top:1px solid var(--line);font-size:13px;color:var(--sub);line-height:1.7}
@media(max-width:600px){.jm{font-size:16px}.jm .deck{font-size:25px}.jm h2{font-size:23px;margin-top:56px}.jm .q{font-size:21px;margin:44px auto}
.jm .row{grid-template-columns:1fr;gap:4px}.jm .item{grid-template-columns:112px 1fr;gap:16px}.jm .pic{padding:8px}.jm .item h3,.jm .price{font-size:17px}.jm .pair>div:last-child{margin-top:28px}.jm .sum{padding:16px 18px}}
</style>"""


def build(d, products, photos, section, keyword):
    e = lambda s: html.escape(str(s or ""), quote=True)
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))
    pic = lambda n, alt: f'<img src="{photos[n]}" alt="{e(alt)}">' if len(photos) > n else ""
    rows = lambda xs: "".join(f'<div class="row"><h3>{e(x["name"])}</h3><p>{e(x["text"])}</p></div>'
                              for x in xs if x.get("name") and x.get("text"))
    ld = [{"@context": "https://schema.org", "@type": "Article", "headline": d["title"], "description": d["deck"],
           "image": photos[0] if photos and photos[0].startswith("http") else products[0]["productImage"],
           "datePublished": now.isoformat(), "author": {"@type": "Organization", "name": "자취템"}}]
    out = [CSS, f'<script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>',
           '<div class="jm">',
           '<p class="ad">이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다.</p>',
           f'<div class="mast"><span>{e(section)} 가이드</span><span>{now:%Y. %m. %d}</span></div>',
           pic(0, f"{keyword} 가이드 대표 사진"),
           f'<p class="deck">{e(d["deck"])}</p><p>{e(d["lead"])}</p>',
           '<ul class="sum">' + "".join(f"<li>{e(s)}</li>" for s in d["summary"] if s) + "</ul>",
           "<h2>고르기 전에 볼 기준</h2>", rows(d["criteria"])]
    if len(photos) >= 3:
        out.append(f'<div class="pair"><div>{pic(1, keyword + " 관련 소품")}</div><div>{pic(2, keyword + " 관련 공간")}</div></div>')
    if d.get("quote"):
        out.append(f'<p class="q">{e(d["quote"])}</p>')
    out.append("<h2>세 가지 제품 비교</h2>")
    for x in d["products"]:
        p = products[x["i"]]
        link = f'href="{e(p["productUrl"])}" target="_blank" rel="nofollow noopener sponsored"'
        specs = "".join(f'<dt>{e(s["label"])}</dt><dd>{e(s["value"])}</dd>' for s in x["specs"])
        fit = re.sub(r"^이런 분께( 맞아요)?\s*:?\s*", "", x.get("fit") or "")
        out.append(f'<div class="item"><a class="pic" {link}><img src="{e(p["productImage"])}" alt="{e(x["short_name"])}"></a><div>'
                   + (f'<p class="fit">{e(fit)}</p>' if fit else "")
                   + f'<h3>{e(x["short_name"])}</h3><p class="price">{p["productPrice"]:,}원</p><p>{e(x["text"])}</p>'
                   + (f"<dl>{specs}</dl>" if specs else "") + f'<a class="go" {link}>쿠팡에서 보기</a></div></div>')
    if len(photos) > 3:
        out.append(f'<div class="wide">{pic(3, keyword + "를 둔 원룸 분위기")}</div>')
    out += ["<h2>주문 전에 확인할 것</h2>", rows(d["checks"])]
    faq = [f for f in d.get("faq", []) if f.get("q") and f.get("a")]
    if faq:
        out.append("<h2>자주 묻는 질문</h2>" + "".join(f'<h3>{e(f["q"])}</h3><p>{e(f["a"])}</p>' for f in faq))
    out.append(f'<h2>정리</h2><p>{e(d["closing"])}</p>')
    credit = f"가격은 {now:%Y년 %m월 %d일} 쿠팡 기준이며 바뀔 수 있어요. 직접 써 본 글이 아니라 공개된 상품 정보를 비교해 정리했어요."
    if photos:
        credit += " 분위기 사진은 AI로 만든 연출 이미지이고, 제품 사진은 쿠팡에서 제공한 것이에요."
    out.append(f'<p class="credit">{credit}</p></div>')
    return "\n".join(out)


def make(recent_titles, topic=None):
    """(제목, 본문, 라벨, 상품 이름들)"""
    for _ in range(4):
        keyword, section = next((t for t in TOPICS if t[0] == topic), None) or choose_topic(recent_titles)
        products = choose_products(keyword)
        if products:
            break
        print(f"⚠️ '{keyword}' 상품이 모자라 다른 주제로")
    else:
        raise RuntimeError("비교할 상품 3개를 찾지 못함")
    print(f"✅ 주제: {keyword} / " + " | ".join(p["productName"][:30] for p in products))
    d = write(keyword, products, research(products))
    tag = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    photos = photo_urls(make_photos(d["scenes"], tag))
    labels = [section] + [x for x in (d.get("labels") or []) if x][:3]
    return d["title"], build(d, products, photos, section, keyword), list(dict.fromkeys(labels)), products
