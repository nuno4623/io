#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
데일리 트렌드 뷰어 — 유튜브 / 쇼츠 / 틱톡 트렌드를 한 화면에서.

외부 라이브러리 없이 파이썬 표준 라이브러리만 사용합니다.

    python3 trend_viewer.py            # http://localhost:8765 실행
    python3 trend_viewer.py --port 9000

- 유튜브/쇼츠: YouTube 내부 API(InnerTube)를 사용 — API 키가 필요 없습니다.
  카테고리 키워드를 기간(오늘/이번 주/이번 달) 필터 + 조회수순 정렬로 검색합니다.
- 틱톡: TikTok Creative Center 공개 랭킹(인기 음악 / 인기 해시태그)을 사용합니다.
  지역/정책에 따라 막힐 수 있으며, 실패하면 화면에 사유가 표시됩니다.
- 릴스: 인스타그램은 로그인 없이는 데이터를 주지 않으므로, 본인 계정의 sessionid
  쿠키를 화면에서 한 번 등록하면 카테고리별 해시태그 인기 릴스를 보여줍니다.
  세션은 이 폴더의 ig_session.txt 에만 저장됩니다(외부 전송 없음).
- 결과는 1시간 동안 캐시됩니다(메모리 + trend_cache.json).
"""

import argparse
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------

CACHE_TTL = 3600  # 1시간
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trend_cache.json")
MAX_ITEMS = 60

# (id, 표시 이름, 유튜브 검색어) — 검색어는 취향에 맞게 바꿔도 됩니다.
CATEGORIES = [
    ("all", "전체", None),  # 전체는 아래 카테고리를 합산해서 조회수순으로 정렬
    ("music", "음악", "음악"),
    ("playlist", "🎧 플리", "플레이리스트"),
    ("game", "게임", "게임"),
    ("mukbang", "먹방", "먹방"),
    ("beauty", "뷰티/패션", "뷰티"),
    ("vlog", "브이로그", "브이로그"),
    ("sports", "스포츠", "스포츠"),
    ("comedy", "예능/코미디", "예능"),
    ("drama", "영화/드라마", "드라마"),
    ("tech", "테크/IT", "테크"),
    ("edu", "지식/교육", "지식"),
    ("travel", "여행", "여행"),
    ("animal", "동물", "동물"),
    ("news", "뉴스/이슈", "뉴스"),
]
CATEGORY_QUERY = {c[0]: c[2] for c in CATEGORIES}
CATEGORY_LABEL = {c[0]: c[1] for c in CATEGORIES}

# InnerTube 검색 필터(protobuf를 base64로 인코딩한 값).
# 정렬: 조회수순 / 종류: 동영상 / 업로드 날짜: 오늘·이번 주·이번 달
YT_PARAMS_VIDEO = {"today": "CAMSBAgCEAE=", "week": "CAMSBAgDEAE=", "month": "CAMSBAgEEAE="}
# 위와 동일 + 길이: 짧은 동영상 (쇼츠용)
YT_PARAMS_SHORT = {"today": "CAMSBggCEAEYAQ==", "week": "CAMSBggDEAEYAQ==", "month": "CAMSBggEEAEYAQ=="}

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# ---------------------------------------------------------------------------
# 공용 HTTP
# ---------------------------------------------------------------------------

def http_json(url, body=None, headers=None, timeout=20):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    h = {"User-Agent": USER_AGENT, "Accept-Language": "ko-KR,ko;q=0.9"}
    if body is not None:
        h["Content-Type"] = "application/json"
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))

# ---------------------------------------------------------------------------
# 유튜브 (InnerTube — API 키 불필요)
# ---------------------------------------------------------------------------

def parse_view_count(text):
    """'조회수 1.2만회', '조회수 1,234회', '1.2M views' 등을 숫자로 변환."""
    if not text:
        return 0
    text = text.replace(",", "")
    m = re.search(r"([\d.]+)\s*(억|만|천|B|M|K)?", text)
    if not m:
        return 0
    try:
        n = float(m.group(1))
    except ValueError:
        return 0
    mult = {"억": 100_000_000, "만": 10_000, "천": 1_000,
            "B": 1_000_000_000, "M": 1_000_000, "K": 1_000}.get(m.group(2), 1)
    return int(n * mult)


def format_views(n):
    if n >= 100_000_000:
        v = n / 100_000_000
        return f"{v:.1f}억회".replace(".0억", "억")
    if n >= 10_000:
        v = n / 10_000
        return f"{v:.1f}만회".replace(".0만", "만")
    return f"{n:,}회"


def _walk_video_renderers(obj):
    if isinstance(obj, dict):
        if "videoRenderer" in obj:
            yield obj["videoRenderer"]
        for v in obj.values():
            yield from _walk_video_renderers(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_video_renderers(v)


def _runs_text(node):
    if not node:
        return ""
    if "simpleText" in node:
        return node["simpleText"]
    return "".join(r.get("text", "") for r in node.get("runs", []))


def youtube_search(query, params, shorts=False):
    body = {
        "context": {"client": {"hl": "ko", "gl": "KR",
                               "clientName": "WEB", "clientVersion": "2.20250701.01.00"}},
        "query": query,
        "params": params,
    }
    data = http_json("https://www.youtube.com/youtubei/v1/search?prettyPrint=false", body=body,
                     headers={"Origin": "https://www.youtube.com",
                              "Referer": "https://www.youtube.com/"})
    items = []
    for v in _walk_video_renderers(data):
        vid = v.get("videoId")
        if not vid:
            continue
        views_text = _runs_text(v.get("viewCountText"))
        views = parse_view_count(views_text)
        url = (f"https://www.youtube.com/shorts/{vid}" if shorts
               else f"https://www.youtube.com/watch?v={vid}")
        items.append({
            "id": vid,
            "title": _runs_text(v.get("title")),
            "channel": _runs_text(v.get("ownerText")) or _runs_text(v.get("longBylineText")),
            "views": views,
            "viewsText": format_views(views) if views else (views_text or ""),
            "published": _runs_text(v.get("publishedTimeText")),
            "duration": _runs_text(v.get("lengthText")),
            "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "url": url,
        })
    return items


def fetch_youtube(category, period, shorts=False):
    params = (YT_PARAMS_SHORT if shorts else YT_PARAMS_VIDEO)[period]

    def one(cat_id):
        q = CATEGORY_QUERY[cat_id]
        if shorts:
            q = f"{q} #shorts"
        items = youtube_search(q, params, shorts=shorts)
        for it in items:
            it["category"] = CATEGORY_LABEL[cat_id]
        return items

    if category != "all":
        items = one(category)
    else:
        # 전체: 모든 카테고리를 병렬로 가져와 합산
        cat_ids = [c[0] for c in CATEGORIES if c[2]]
        items, errors = [], []
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(one, cid): cid for cid in cat_ids}
            for f in as_completed(futs):
                try:
                    items.extend(f.result())
                except Exception as e:  # 일부 카테고리 실패는 무시
                    errors.append(f"{futs[f]}: {e}")
        if not items and errors:
            raise RuntimeError("; ".join(errors[:3]))

    # 중복 제거 + 조회수순 정렬
    seen, out = set(), []
    for it in sorted(items, key=lambda x: x["views"], reverse=True):
        if it["id"] in seen:
            continue
        seen.add(it["id"])
        out.append(it)
    return out[:MAX_ITEMS]

# ---------------------------------------------------------------------------
# 틱톡 (Creative Center 공개 랭킹 — 지역에 따라 막힐 수 있음)
# ---------------------------------------------------------------------------

TIKTOK_HEADERS = {
    "Referer": "https://ads.tiktok.com/business/creativecenter/inspiration/popular/music/pc/ko",
    "Accept": "application/json, text/plain, */*",
}


def fetch_tiktok(period):
    days = {"today": 7, "week": 7, "month": 30}[period]  # 최소 단위가 7일
    items = []

    # 인기 음악 — 플리/음악 채널에 특히 유용
    try:
        url = ("https://ads.tiktok.com/creative_radar_api/v1/popular_trend/sound/rank_list"
               f"?period={days}&page=1&limit=20&rank_type=popular&country_code=KR")
        data = http_json(url, headers=TIKTOK_HEADERS)
        for i, s in enumerate(data.get("data", {}).get("sound_list", []) or [], 1):
            items.append({
                "id": f"sound-{s.get('clip_id', i)}",
                "title": f"🎵 {s.get('title', '(제목 없음)')}",
                "channel": s.get("author", ""),
                "views": 0,
                "viewsText": f"인기 음악 {i}위",
                "published": "",
                "duration": "",
                "thumbnail": s.get("cover", ""),
                "url": s.get("link") or
                       "https://ads.tiktok.com/business/creativecenter/inspiration/popular/music/pc/ko",
                "category": "인기 음악",
            })
    except Exception:
        pass

    # 인기 해시태그
    try:
        url = ("https://ads.tiktok.com/creative_radar_api/v1/popular_trend/hashtag/list"
               f"?page=1&limit=20&period={days}&country_code=KR&sort_by=popular")
        data = http_json(url, headers=TIKTOK_HEADERS)
        for h in data.get("data", {}).get("list", []) or []:
            name = h.get("hashtag_name", "")
            views = int(h.get("video_views", 0) or 0)
            items.append({
                "id": f"tag-{name}",
                "title": f"#{name}",
                "channel": f"게시물 {int(h.get('publish_cnt', 0) or 0):,}개",
                "views": views,
                "viewsText": format_views(views) if views else "",
                "published": "",
                "duration": "",
                "thumbnail": "",
                "url": f"https://www.tiktok.com/tag/{urllib.parse.quote(name)}",
                "category": "인기 해시태그",
            })
    except Exception:
        pass

    if not items:
        raise RuntimeError("TikTok Creative Center 응답 없음 — 지역/정책에 따라 접근이 막힐 수 있습니다. "
                           "https://ads.tiktok.com/business/creativecenter 에서 직접 확인해 보세요.")
    return items

# ---------------------------------------------------------------------------
# 인스타그램 릴스 (본인 sessionid 쿠키 필요 — ig_session.txt 에 로컬 저장)
# ---------------------------------------------------------------------------

IG_SESSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ig_session.txt")
IG_APP_ID = "936619743392459200"  # instagram.com 웹이 쓰는 공개 앱 ID


def load_ig_session():
    try:
        with open(IG_SESSION_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def save_ig_session(sessionid):
    sessionid = (sessionid or "").strip()
    if not sessionid:
        try:
            os.remove(IG_SESSION_FILE)
        except FileNotFoundError:
            pass
        return
    with open(IG_SESSION_FILE, "w", encoding="utf-8") as f:
        f.write(sessionid)
    try:
        os.chmod(IG_SESSION_FILE, 0o600)
    except Exception:
        pass


def _walk_ig_medias(obj):
    """응답 어디에 있든 릴스 미디어 오브젝트(code + 재생 지표 보유)를 수집."""
    if isinstance(obj, dict):
        if obj.get("code") and ("play_count" in obj or "view_count" in obj
                                or "like_count" in obj):
            yield obj
        for v in obj.values():
            yield from _walk_ig_medias(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_ig_medias(v)


def instagram_hashtag_reels(hashtag, sessionid):
    url = ("https://www.instagram.com/api/v1/tags/web_info/?tag_name="
           + urllib.parse.quote(hashtag))
    headers = {
        "Cookie": f"sessionid={sessionid}",
        "X-IG-App-ID": IG_APP_ID,
        "Referer": "https://www.instagram.com/",
        "Accept": "*/*",
    }
    try:
        data = http_json(url, headers=headers)
    except json.JSONDecodeError:
        raise RuntimeError("인스타그램이 로그인 페이지를 반환했습니다 — 세션이 만료됐거나 잘못된 값입니다. "
                           "릴스 탭에서 sessionid를 다시 등록해 주세요.")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("인스타그램 인증 실패(HTTP %d) — sessionid를 다시 등록해 주세요." % e.code)
        raise

    items, seen = [], set()
    for m in _walk_ig_medias(data):
        code = m.get("code")
        if code in seen:
            continue
        # 동영상(릴스)만: media_type 2 또는 product_type clips
        if m.get("media_type") != 2 and m.get("product_type") != "clips":
            continue
        seen.add(code)
        views = int(m.get("play_count") or m.get("view_count") or 0)
        likes = int(m.get("like_count") or 0)
        caption = ""
        cap = m.get("caption")
        if isinstance(cap, dict):
            caption = (cap.get("text") or "").split("\n")[0]
        user = (m.get("user") or {}).get("username", "")
        thumb = ""
        cands = (m.get("image_versions2") or {}).get("candidates") or []
        if cands:
            thumb = cands[0].get("url", "")
        items.append({
            "id": code,
            "title": caption or f"@{user}의 릴스",
            "channel": f"@{user}" if user else "",
            "views": views or likes,
            "viewsText": format_views(views) if views else (f"좋아요 {format_views(likes)[:-1]}" if likes else ""),
            "published": "",
            "duration": "",
            "thumbnail": thumb,
            "url": f"https://www.instagram.com/reel/{code}/",
            "category": f"#{hashtag}",
        })
    return items


def fetch_reels(category):
    sessionid = load_ig_session()
    if not sessionid:
        raise RuntimeError("인스타그램 세션이 등록되지 않았습니다. 릴스 탭에서 sessionid를 등록해 주세요.")

    def one(cat_id):
        return instagram_hashtag_reels(CATEGORY_QUERY[cat_id], sessionid)

    if category != "all":
        items = one(category)
    else:
        cat_ids = [c[0] for c in CATEGORIES if c[2]]
        items, errors = [], []
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(one, cid): cid for cid in cat_ids}
            for f in as_completed(futs):
                try:
                    items.extend(f.result())
                except Exception as e:
                    errors.append(f"{futs[f]}: {e}")
        if not items and errors:
            raise RuntimeError(errors[0].split(": ", 1)[-1])

    seen, out = set(), []
    for it in sorted(items, key=lambda x: x["views"], reverse=True):
        if it["id"] in seen:
            continue
        seen.add(it["id"])
        out.append(it)
    return out[:MAX_ITEMS]

# ---------------------------------------------------------------------------
# 캐시
# ---------------------------------------------------------------------------

_cache_lock = threading.Lock()
_cache = {}


def _load_cache():
    global _cache
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            _cache = json.load(f)
    except Exception:
        _cache = {}


def _save_cache():
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(_cache, f, ensure_ascii=False)
    except Exception:
        pass


def get_trends(tab, category, period, refresh=False):
    if tab == "reels":
        period = "-"  # 해시태그 인기 릴스에는 기간 필터가 없음
    key = f"{tab}|{category}|{period}"
    now = time.time()
    with _cache_lock:
        entry = _cache.get(key)
        if entry and not refresh and now - entry["at"] < CACHE_TTL:
            return {"items": entry["items"], "cachedAt": entry["at"], "fromCache": True}

    if tab == "tiktok":
        items = fetch_tiktok(period)
    elif tab == "reels":
        items = fetch_reels(category)
    else:
        items = fetch_youtube(category, period, shorts=(tab == "shorts"))

    with _cache_lock:
        _cache[key] = {"at": now, "items": items}
        _save_cache()
    return {"items": items, "cachedAt": now, "fromCache": False}

# ---------------------------------------------------------------------------
# 웹 서버
# ---------------------------------------------------------------------------

HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>데일리 트렌드 뷰어</title>
<style>
  :root {
    --bg: #0f1115; --panel: #171a21; --card: #1c2028; --line: #2a2f3a;
    --text: #e8eaf0; --muted: #9aa3b2; --accent: #ff4655; --gold: #ffb800;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: var(--bg); color: var(--text);
         font-family: "Pretendard", "Apple SD Gothic Neo", "Malgun Gothic", system-ui, sans-serif; }
  header { position: sticky; top: 0; z-index: 10; background: rgba(15,17,21,.92);
           backdrop-filter: blur(8px); border-bottom: 1px solid var(--line); }
  .head-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
              max-width: 1400px; margin: 0 auto; padding: 12px 20px 0; }
  h1 { font-size: 18px; font-weight: 800; white-space: nowrap; }
  h1 .hl { color: var(--accent); }
  #date { color: var(--muted); font-size: 13px; }
  #refresh { margin-left: auto; background: var(--card); color: var(--text);
             border: 1px solid var(--line); border-radius: 8px; padding: 6px 14px;
             font-size: 13px; cursor: pointer; }
  #refresh:hover { border-color: var(--muted); }
  .tabs { display: flex; gap: 4px; max-width: 1400px; margin: 8px auto 0; padding: 0 20px; }
  .tab { background: none; border: none; color: var(--muted); font-size: 15px; font-weight: 700;
         padding: 10px 14px; cursor: pointer; border-bottom: 2px solid transparent; }
  .tab.on { color: var(--text); border-color: var(--accent); }
  .filters { display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
             max-width: 1400px; margin: 0 auto; padding: 10px 20px 12px; }
  .chip { background: var(--card); border: 1px solid var(--line); color: var(--muted);
          border-radius: 999px; padding: 5px 13px; font-size: 13px; cursor: pointer; }
  .chip.on { background: var(--text); color: #12141a; border-color: var(--text); font-weight: 700; }
  .spacer { flex: 1; }
  .period { background: var(--card); border: 1px solid var(--line); color: var(--muted);
            border-radius: 8px; padding: 5px 12px; font-size: 13px; cursor: pointer; }
  .period.on { background: var(--accent); color: #fff; border-color: var(--accent); font-weight: 700; }
  main { max-width: 1400px; margin: 0 auto; padding: 18px 20px 60px; }
  #status { color: var(--muted); font-size: 14px; padding: 30px 0; text-align: center; }
  #status.error { color: #ff8a8a; white-space: pre-wrap; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 16px; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
          overflow: hidden; text-decoration: none; color: inherit; display: block;
          transition: transform .12s, border-color .12s; }
  .card:hover { transform: translateY(-3px); border-color: var(--muted); }
  .thumb { position: relative; aspect-ratio: 16/9; background: #10131a; }
  .thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .thumb .noimg { display: flex; align-items: center; justify-content: center;
                  height: 100%; font-size: 34px; }
  .rank { position: absolute; top: 8px; left: 8px; background: rgba(0,0,0,.75);
          color: #fff; font-size: 12px; font-weight: 800; border-radius: 6px;
          padding: 3px 8px; border-left: 3px solid var(--accent); }
  .rank.r1 { border-color: var(--gold); color: var(--gold); }
  .rank.r2 { border-color: #c9d1e0; color: #c9d1e0; }
  .rank.r3 { border-color: #d8a47f; color: #d8a47f; }
  .dur { position: absolute; bottom: 8px; right: 8px; background: rgba(0,0,0,.8);
         color: #fff; font-size: 11px; border-radius: 4px; padding: 2px 6px; }
  .cat { position: absolute; top: 8px; right: 8px; background: rgba(0,0,0,.7);
         color: var(--muted); font-size: 11px; border-radius: 4px; padding: 2px 7px; }
  .body { padding: 10px 12px 12px; }
  .title { font-size: 13.5px; font-weight: 600; line-height: 1.4; height: 2.8em;
           overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2;
           -webkit-box-orient: vertical; }
  .meta { margin-top: 7px; color: var(--muted); font-size: 12px;
          display: flex; justify-content: space-between; gap: 8px; }
  .views { color: var(--accent); font-weight: 700; white-space: nowrap; }
  .notice { background: var(--panel); border: 1px solid var(--line); border-radius: 12px;
            padding: 26px; line-height: 1.8; color: var(--muted); font-size: 14px; }
  .notice b { color: var(--text); }
  .notice ol { margin: 10px 0 14px 20px; }
  .notice input { width: 100%; max-width: 520px; background: var(--card);
                  border: 1px solid var(--line); border-radius: 8px; color: var(--text);
                  padding: 9px 12px; font-size: 13px; margin: 4px 0 10px; }
  .notice .btn { background: var(--accent); color: #fff; border: none; border-radius: 8px;
                 padding: 8px 18px; font-size: 13px; font-weight: 700; cursor: pointer; }
  .notice .btn.ghost { background: var(--card); color: var(--muted);
                       border: 1px solid var(--line); margin-left: 8px; }
  #cached { color: var(--muted); font-size: 12px; margin-bottom: 12px;
            display: flex; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
  #cached button { background: none; border: none; color: var(--muted); font-size: 12px;
                   cursor: pointer; text-decoration: underline; }
</style>
</head>
<body>
<header>
  <div class="head-row">
    <h1>데일리 <span class="hl">트렌드</span> 뷰어</h1>
    <span id="date"></span>
    <button id="refresh">⟳ 새로고침</button>
  </div>
  <div class="tabs" id="tabs"></div>
  <div class="filters" id="filters"></div>
</header>
<main>
  <div id="cached"></div>
  <div id="status"></div>
  <div class="grid" id="grid"></div>
  <div id="ig-setup" class="notice" style="display:none">
    <b>📸 인스타그램 연결하기</b><br>
    인스타그램은 로그인 없이는 데이터를 주지 않아서, <b>내 계정의 세션 쿠키(sessionid)</b>를 한 번 등록하면
    카테고리별 해시태그 인기 릴스를 볼 수 있습니다. 세션은 이 PC의 <b>ig_session.txt</b> 파일에만 저장되고
    인스타그램 외에는 어디에도 전송되지 않습니다.
    <ol>
      <li>크롬에서 <a href="https://www.instagram.com" target="_blank" style="color:#7ab7ff">instagram.com</a>에 로그인</li>
      <li><b>F12</b>(개발자 도구) → <b>Application</b> 탭 → 왼쪽 <b>Cookies</b> → <b>https://www.instagram.com</b></li>
      <li><b>sessionid</b> 행의 <b>Value</b>를 복사해서 아래에 붙여넣기</li>
    </ol>
    <input id="ig-input" type="password" placeholder="sessionid 값 붙여넣기" autocomplete="off">
    <br>
    <button class="btn" id="ig-save">연결</button>
    <span id="ig-msg" style="margin-left:10px"></span>
  </div>
</main>
<script>
const TABS = [
  ["youtube", "▶ 유튜브"], ["shorts", "⚡ 쇼츠"], ["tiktok", "🎵 틱톡"], ["reels", "📸 릴스"],
];
const CATEGORIES = __CATEGORIES__;
const PERIODS = [["today", "오늘"], ["week", "이번 주"], ["month", "이번 달"]];
let state = { tab: "youtube", category: "all", period: "week" };

const $ = (id) => document.getElementById(id);
$("date").textContent = new Date().toLocaleDateString("ko-KR",
  { year: "numeric", month: "long", day: "numeric", weekday: "long" });

function renderControls() {
  $("tabs").innerHTML = TABS.map(([id, label]) =>
    `<button class="tab ${state.tab === id ? "on" : ""}" data-tab="${id}">${label}</button>`).join("");
  let chips = "";
  if (state.tab !== "tiktok") {
    chips = CATEGORIES.map(([id, label]) =>
      `<span class="chip ${state.category === id ? "on" : ""}" data-cat="${id}">${label}</span>`).join("");
  }
  // 릴스(해시태그 인기)는 기간 필터가 적용되지 않음
  const periods = state.tab === "reels" ? "" : PERIODS.map(([id, label]) =>
    `<button class="period ${state.period === id ? "on" : ""}" data-period="${id}">${label}</button>`).join("");
  $("filters").innerHTML = chips + `<span class="spacer"></span>` + periods;
}

document.addEventListener("click", (e) => {
  const t = e.target;
  if (t.dataset.tab) { state.tab = t.dataset.tab; load(); }
  else if (t.dataset.cat) { state.category = t.dataset.cat; load(); }
  else if (t.dataset.period) { state.period = t.dataset.period; load(); }
});
$("refresh").onclick = () => load(true);

async function load(refresh = false) {
  renderControls();
  $("grid").innerHTML = "";
  $("cached").innerHTML = "";
  $("status").className = "";
  $("ig-setup").style.display = "none";

  if (state.tab === "reels") {
    const st = await fetch("/api/ig/status").then((r) => r.json()).catch(() => ({connected: false}));
    if (!st.connected) { $("status").textContent = ""; $("ig-setup").style.display = "block"; return; }
  }

  $("status").textContent = refresh ? "새로 불러오는 중…" : "불러오는 중… (전체 카테고리는 조금 걸릴 수 있어요)";
  const q = new URLSearchParams({ tab: state.tab, category: state.category,
                                  period: state.period, refresh: refresh ? "1" : "0" });
  try {
    const res = await fetch("/api/trends?" + q);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || res.statusText);
    $("status").textContent = data.items.length ? "" : "결과가 없습니다.";
    let info = "업데이트: " + new Date(data.cachedAt * 1000).toLocaleTimeString("ko-KR")
      + (data.fromCache ? " (1시간 캐시)" : "") + " · " + data.items.length + "개";
    if (state.tab === "reels") info += " · 해시태그 인기 릴스 기준";
    $("cached").innerHTML = `<span>${info}</span>` +
      (state.tab === "reels" ? `<button id="ig-disconnect">인스타 연결 해제</button>` : "");
    $("grid").innerHTML = data.items.map((it, i) => card(it, i + 1)).join("");
  } catch (err) {
    $("status").className = "error";
    $("status").textContent = "불러오기 실패\\n" + err.message;
    if (state.tab === "reels") $("ig-setup").style.display = "block";
  }
}

$("ig-save").onclick = async () => {
  const sessionid = $("ig-input").value.trim();
  if (!sessionid) { $("ig-msg").textContent = "sessionid를 붙여넣어 주세요."; return; }
  $("ig-msg").textContent = "저장 중…";
  await fetch("/api/ig/session", { method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sessionid }) });
  $("ig-input").value = "";
  $("ig-msg").textContent = "";
  load(true);
};

document.addEventListener("click", async (e) => {
  if (e.target.id === "ig-disconnect") {
    await fetch("/api/ig/session", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sessionid: "" }) });
    load();
  }
});

function esc(s) { return (s || "").replace(/[&<>"]/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

function card(it, rank) {
  const img = it.thumbnail
    ? `<img src="${esc(it.thumbnail)}" loading="lazy" alt="">`
    : `<div class="noimg">${it.title && it.title.startsWith("#") ? "#️⃣" : "🎵"}</div>`;
  return `<a class="card" href="${esc(it.url)}" target="_blank" rel="noopener">
    <div class="thumb">${img}
      <span class="rank r${Math.min(rank, 4)}">${rank}위</span>
      ${it.duration ? `<span class="dur">${esc(it.duration)}</span>` : ""}
      ${it.category ? `<span class="cat">${esc(it.category)}</span>` : ""}
    </div>
    <div class="body">
      <div class="title">${esc(it.title)}</div>
      <div class="meta"><span>${esc(it.channel)}${it.published ? " · " + esc(it.published) : ""}</span>
        <span class="views">${esc(it.viewsText)}</span></div>
    </div></a>`;
}

load();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # 콘솔 로그 최소화

    def _send(self, code, content_type, body):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            cats = json.dumps([[c[0], c[1]] for c in CATEGORIES], ensure_ascii=False)
            html = HTML.replace("__CATEGORIES__", cats)
            self._send(200, "text/html; charset=utf-8", html.encode("utf-8"))
        elif parsed.path == "/api/trends":
            q = urllib.parse.parse_qs(parsed.query)
            tab = q.get("tab", ["youtube"])[0]
            category = q.get("category", ["all"])[0]
            period = q.get("period", ["week"])[0]
            refresh = q.get("refresh", ["0"])[0] == "1"
            if tab not in ("youtube", "shorts", "tiktok", "reels") \
                    or period not in ("today", "week", "month") \
                    or category not in CATEGORY_QUERY:
                self._send(400, "application/json; charset=utf-8",
                           json.dumps({"error": "잘못된 요청"}).encode("utf-8"))
                return
            try:
                result = get_trends(tab, category, period, refresh)
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(result, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self._send(502, "application/json; charset=utf-8",
                           json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
        elif parsed.path == "/api/ig/status":
            body = json.dumps({"connected": bool(load_ig_session())}).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        else:
            self._send(404, "text/plain; charset=utf-8", b"not found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/ig/session":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                save_ig_session(data.get("sessionid", ""))
                # 세션이 바뀌었으니 릴스 캐시 무효화
                with _cache_lock:
                    for k in [k for k in _cache if k.startswith("reels|")]:
                        del _cache[k]
                    _save_cache()
                body = json.dumps({"connected": bool(load_ig_session())}).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            except Exception as e:
                self._send(400, "application/json; charset=utf-8",
                           json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
        else:
            self._send(404, "text/plain; charset=utf-8", b"not found")


def main():
    ap = argparse.ArgumentParser(description="데일리 트렌드 뷰어")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="브라우저 자동 열기 끄기")
    args = ap.parse_args()

    _load_cache()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://localhost:{args.port}"
    print(f"✅ 데일리 트렌드 뷰어 실행 중: {url}  (종료: Ctrl+C)")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n종료합니다.")


if __name__ == "__main__":
    main()
