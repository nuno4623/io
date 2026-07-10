#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
데일리 트렌드 뷰어 — 유튜브 / 쇼츠 / 틱톡 트렌드를 한 화면에서.

외부 라이브러리 없이 파이썬 표준 라이브러리만 사용합니다.

    python3 trend_viewer.py            # http://localhost:8765 실행
    python3 trend_viewer.py --port 9000

- 유튜브/쇼츠: YouTube 내부 API(InnerTube)를 사용 — API 키가 필요 없습니다.
  카테고리 키워드를 기간(오늘/이번 주/이번 달/날짜 직접 지정) 필터 + 조회수순 정렬로 검색합니다.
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
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from html import unescape
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------

CACHE_TTL = 3600  # 1시간
SUBS_TTL = 86400  # 구독자 수는 자주 안 바뀌므로 24시간 캐시 (떡상 지표용)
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
    ("romfan", "로판/웹소설", "로맨스판타지"),
    ("tech", "테크/IT", "테크"),  # AI 스킬·교육 영상도 이 카테고리에 포함
    ("ai", "🤖 AI", "AI"),
    ("edu", "지식/교육", "지식"),
    ("travel", "여행", "여행"),
    ("animal", "동물", "동물"),
    ("news", "뉴스/이슈", "뉴스"),
]
CATEGORY_QUERY = {c[0]: c[2] for c in CATEGORIES}
CATEGORY_LABEL = {c[0]: c[1] for c in CATEGORIES}

# InnerTube 검색 필터(protobuf를 base64로 인코딩한 값).
# 정렬: 조회수순 / 종류: 동영상 / 업로드 날짜: 오늘·이번 주·이번 달·올해·전체
YT_PARAMS_VIDEO = {"today": "CAMSBAgCEAE=", "week": "CAMSBAgDEAE=", "month": "CAMSBAgEEAE=",
                   "year": "CAMSBAgFEAE=", "any": "CAMSAhAB"}
# 위와 동일 + 길이: 짧은 동영상 (쇼츠용)
YT_PARAMS_SHORT = {"today": "CAMSBggCEAEYAQ==", "week": "CAMSBggDEAEYAQ==", "month": "CAMSBggEEAEYAQ==",
                   "year": "CAMSBggFEAEYAQ==", "any": "CAMSBBABGAE="}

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


def http_text(url, headers=None, timeout=20):
    h = {"User-Agent": USER_AGENT, "Accept-Language": "ko-KR,ko;q=0.9"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")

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


def _parse_date(s):
    """'YYYY-MM-DD' → 그날 0시 타임스탬프. 실패하면 None."""
    try:
        return time.mktime(time.strptime((s or "").strip(), "%Y-%m-%d"))
    except (ValueError, OverflowError):
        return None


_REL_UNITS = {"분": 60, "시간": 3600, "일": 86400, "주": 604800,
              "개월": 2592000, "달": 2592000, "년": 31536000}


def parse_relative_time(text):
    """'3일 전', '2주 전' 같은 상대 표기를 근사 타임스탬프로 변환. 실패하면 None."""
    if not text:
        return None
    m = re.search(r"(\d+)\s*(분|시간|일|주|개월|달|년)\s*전", text)
    if not m:
        return None
    return time.time() - int(m.group(1)) * _REL_UNITS[m.group(2)]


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


def _runs_browse_id(node):
    """runs 안의 navigationEndpoint에서 채널 ID(UC...)를 찾는다."""
    if not node:
        return ""
    for r in node.get("runs", []):
        bid = (r.get("navigationEndpoint", {}) or {}).get("browseEndpoint", {}).get("browseId")
        if bid:
            return bid
    return ""


def _find_first(obj, key):
    """중첩된 dict/list 어디에 있든 key의 첫 값을 반환. 없으면 None."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_first(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_first(v, key)
            if r is not None:
                return r
    return None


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
            "channelId": _runs_browse_id(v.get("ownerText")) or _runs_browse_id(v.get("longBylineText")),
            "views": views,
            "viewsText": format_views(views) if views else (views_text or ""),
            "published": _runs_text(v.get("publishedTimeText")),
            "duration": _runs_text(v.get("lengthText")),
            "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "url": url,
        })
    return items


def fetch_youtube(category, period, shorts=False, start=None, end=None, query=None):
    table = YT_PARAMS_SHORT if shorts else YT_PARAMS_VIDEO
    start_ts = end_ts = None
    if period == "custom":
        # 날짜 직접 지정: InnerTube에 임의 기간 필터가 없으므로,
        # 시작일을 덮는 가장 좁은 프리셋으로 검색한 뒤 업로드 시각(근사치)으로 거릅니다.
        start_ts, end_ts = _parse_date(start), _parse_date(end)
        if start_ts is None or end_ts is None:
            raise RuntimeError("잘못된 날짜 범위입니다.")
        end_ts += 86400  # 종료일 그날까지 포함
        age = time.time() - start_ts
        if age <= 86400:
            params = table["today"]
        elif age <= 7 * 86400:
            params = table["week"]
        elif age <= 31 * 86400:
            params = table["month"]
        elif age <= 366 * 86400:
            params = table["year"]
        else:
            params = table["any"]
    else:
        params = table[period]

    def one(cat_id):
        q = CATEGORY_QUERY[cat_id]
        if shorts:
            q = f"{q} #shorts"
        items = youtube_search(q, params, shorts=shorts)
        for it in items:
            it["category"] = CATEGORY_LABEL[cat_id]
        return items

    if query:
        # 키워드 직접 검색: 카테고리 대신 입력한 검색어로 조회
        q = f"{query} #shorts" if shorts else query
        items = youtube_search(q, params, shorts=shorts)
        for it in items:
            it["category"] = "🔍 검색"
    elif category != "all":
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

    if period == "custom":
        # 업로드 시각이 '3일 전' 같은 상대 표기뿐이라 근사치로 필터링
        items = [it for it in items
                 if (ts := parse_relative_time(it.get("published"))) is not None
                 and start_ts <= ts <= end_ts]

    # 중복 제거 + 조회수순 정렬
    seen, out = set(), []
    for it in sorted(items, key=lambda x: x["views"], reverse=True):
        if it["id"] in seen:
            continue
        seen.add(it["id"])
        out.append(it)
    return out[:MAX_ITEMS]


def youtube_channel_subs(channel_id):
    """채널의 구독자 수를 반환(모르면 0). 24시간 캐시."""
    if not channel_id:
        return 0
    now = time.time()
    with _cache_lock:
        store = _cache.setdefault("__subs__", {})
        e = store.get(channel_id)
        if e and now - e["at"] < SUBS_TTL:
            return e["n"]
    n = 0
    try:
        body = {"context": {"client": {"hl": "ko", "gl": "KR",
                                       "clientName": "WEB", "clientVersion": "2.20250701.01.00"}},
                "browseId": channel_id}
        data = http_json("https://www.youtube.com/youtubei/v1/browse?prettyPrint=false", body=body,
                         headers={"Origin": "https://www.youtube.com",
                                  "Referer": "https://www.youtube.com/"})
        node = _find_first(data, "subscriberCountText")
        if node:
            n = parse_view_count(_runs_text(node) if isinstance(node, dict) else str(node))
    except Exception:
        n = 0
    with _cache_lock:
        _cache.setdefault("__subs__", {})[channel_id] = {"n": n, "at": now}
    return n


def fetch_viral(category, period, start=None, end=None, query=None):
    """🚀 떡상: 구독자 수 대비 조회수가 높은 영상 = '작은 채널인데 터진' 영상."""
    items = fetch_youtube(category, period, shorts=False, start=start, end=end, query=query)
    cids = {it["channelId"] for it in items if it.get("channelId")}
    subs = {}
    if cids:
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(youtube_channel_subs, cid): cid for cid in cids}
            for f in as_completed(futs):
                try:
                    subs[futs[f]] = f.result() or 0
                except Exception:
                    subs[futs[f]] = 0
    for it in items:
        s = subs.get(it.get("channelId"), 0)
        it["subs"] = s
        it["subsText"] = (format_views(s).replace("회", "명")) if s else ""
        it["viralScore"] = round(it["views"] / s, 1) if s > 0 else 0

    # 구독자 수를 알고, 조회수가 구독자 수 이상인(=터진 신호) 영상만 배수순으로
    ranked = [it for it in items if it["subs"] > 0 and it["viralScore"] >= 1.0]
    ranked.sort(key=lambda x: x["viralScore"], reverse=True)
    if not ranked:  # 조건을 만족하는 게 없으면 배수순으로라도 보여준다
        ranked = sorted(items, key=lambda x: x["viralScore"], reverse=True)
    return ranked[:MAX_ITEMS]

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
        raise RuntimeError(
            "틱톡이 익명 접근을 차단했습니다(no permission). "
            "TikTok Creative Center가 이제 서명된 로그인 요청만 허용하도록 바뀌어서, "
            "API 키 없이 자동으로 가져오는 것은 불가능합니다. "
            "https://ads.tiktok.com/business/creativecenter/inspiration/popular/hashtag/pc/ko "
            "에서 직접 확인하시거나, 대신 🐦 트위터 탭의 실시간 트렌드를 이용해 주세요.")
    return items


# ---------------------------------------------------------------------------
# 트위터(X) 실시간 트렌드 — trends24.in 공개 페이지(한국) 파싱
# ---------------------------------------------------------------------------

TRENDS24_KR = "https://trends24.in/korea/"
_TREND_RE = re.compile(
    r'<a href="([^"]+)"\s+class=trend-link>([^<]+)</a>'
    r'<span class=tweet-count data-count="([^"]*)"')


def fetch_twitter(period=None):
    """트위터(X) 한국 실시간 트렌드. trends24.in의 최신 스냅샷을 사용합니다."""
    try:
        html = http_text(TRENDS24_KR)
    except Exception as e:
        raise RuntimeError(f"트위터 트렌드 페이지를 불러오지 못했습니다: {e}")

    start = html.find("trend-card__list", html.find("</style>") if "</style>" in html else 0)
    if start == -1:
        raise RuntimeError("트위터 트렌드 목록을 찾지 못했습니다 — trends24.in 구조가 바뀌었을 수 있습니다.")
    end = html.find("</ol>", start)
    block = html[start:end if end != -1 else len(html)]

    items = []
    for rank, (href, text, count) in enumerate(_TREND_RE.findall(block), 1):
        text = unescape(text).strip()
        if not text:
            continue
        cnt = count.strip()
        items.append({
            "id": f"tw-{rank}-{text}",
            "title": text,
            "channel": "",
            "views": 0,
            "viewsText": (f"트윗 {cnt}" if cnt else f"실시간 {rank}위"),
            "published": "",
            "duration": "",
            "thumbnail": "",
            "icon": "🐦",
            "url": href,
            "category": "🐦 실시간 트렌드",
        })
    if not items:
        raise RuntimeError("현재 트위터 트렌드를 가져오지 못했습니다 — 잠시 후 다시 시도해 주세요.")
    return items[:MAX_ITEMS]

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


def get_trends(tab, category, period, refresh=False, start="", end="", query=""):
    if tab in ("reels", "twitter"):
        period = "-"  # 인기 릴스·실시간 트렌드에는 기간 필터가 없음
    if period != "custom":
        start = end = ""
    query = (query or "").strip()
    if query:
        category = "all"  # 키워드 검색 시 카테고리는 무시
    key = f"{tab}|{category}|{period}|{start}|{end}|{query}"
    now = time.time()
    with _cache_lock:
        entry = _cache.get(key)
        if entry and not refresh and now - entry["at"] < CACHE_TTL:
            return {"items": entry["items"], "cachedAt": entry["at"], "fromCache": True}

    if tab == "tiktok":
        items = fetch_tiktok(period)
    elif tab == "twitter":
        items = fetch_twitter()
    elif tab == "reels":
        items = fetch_reels(category)
    elif tab == "viral":
        items = fetch_viral(category, period, start=start, end=end, query=query or None)
    else:
        items = fetch_youtube(category, period, shorts=(tab == "shorts"),
                              start=start, end=end, query=query or None)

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
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Jua&family=Gowun+Dodum&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #fdf6f2; --panel: #fffdfb; --card: #ffffff; --line: #f3e2e4;
    --text: #5c4a55; --muted: #ab93a0; --accent: #ec7fa3; --accent-soft: #fdeaf1;
    --lav: #8f7fd8; --lav-soft: #efeafb; --gold: #f0a94b;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: var(--bg); color: var(--text);
         font-family: "Gowun Dodum", "Pretendard", "Apple SD Gothic Neo", "Malgun Gothic", system-ui, sans-serif; }
  header { position: sticky; top: 0; z-index: 10; background: rgba(253,246,242,.94);
           backdrop-filter: blur(8px); border-bottom: 1px solid var(--line); }
  .head-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
              max-width: 1400px; margin: 0 auto; padding: 12px 20px 0; }
  h1 { font-family: "Jua", sans-serif; font-size: 22px; font-weight: 400;
       white-space: nowrap; letter-spacing: .5px; }
  h1 .hl { color: var(--accent); }
  #date { color: var(--muted); font-size: 13px; }
  #refresh { margin-left: auto; background: var(--card); color: var(--text);
             border: 1px solid var(--line); border-radius: 999px; padding: 6px 14px;
             font-size: 13px; cursor: pointer; box-shadow: 0 1px 4px rgba(190,150,170,.15); }
  #refresh:hover { border-color: var(--accent); color: var(--accent); }
  .tabs { display: flex; gap: 4px; max-width: 1400px; margin: 8px auto 0; padding: 0 20px; }
  .tab { font-family: "Jua", sans-serif; background: none; border: none; color: var(--muted);
         font-size: 16px; padding: 10px 14px; cursor: pointer; border-bottom: 3px solid transparent; }
  .tab.on { color: var(--accent); border-color: var(--accent); }
  .filters { display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
             max-width: 1400px; margin: 0 auto; padding: 10px 20px 4px; }
  .chip { background: var(--card); border: 1px solid var(--line); color: var(--muted);
          border-radius: 999px; padding: 5px 13px; font-size: 13px; cursor: pointer; }
  .chip:hover { border-color: var(--accent); color: var(--accent); }
  .chip.on { background: var(--accent); color: #fff; border-color: var(--accent); font-weight: 700; }
  .periodbar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
               max-width: 1400px; margin: 0 auto; padding: 8px 20px 12px; }
  .plabel { font-size: 13px; color: var(--muted); }
  .period { background: var(--lav-soft); border: 1px solid transparent; color: var(--lav);
            border-radius: 8px; padding: 5px 14px; font-size: 13px; cursor: pointer; }
  .period.on { background: var(--lav); color: #fff; font-weight: 700; }
  .range { display: inline-flex; align-items: center; gap: 6px; margin-left: 10px;
           padding: 4px 10px; border-radius: 10px; border: 1px dashed var(--lav);
           color: var(--muted); font-size: 13px; }
  .range.on { border-style: solid; background: var(--lav-soft); }
  .range input { background: var(--card); border: 1px solid var(--line); color: var(--text);
                 border-radius: 6px; padding: 4px 8px; font-size: 12px; font-family: inherit; }
  .range .apply { background: var(--lav); color: #fff; border: none; border-radius: 6px;
                  padding: 5px 12px; font-size: 12px; font-weight: 700; cursor: pointer; }
  main { max-width: 1400px; margin: 0 auto; padding: 18px 20px 60px; }
  #status { color: var(--muted); font-size: 14px; padding: 30px 0; text-align: center; }
  #status.error { color: #e05d6f; white-space: pre-wrap; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 16px; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 14px;
          overflow: hidden; text-decoration: none; color: inherit; display: block;
          box-shadow: 0 2px 8px rgba(190,150,170,.08);
          transition: transform .12s, border-color .12s, box-shadow .12s; }
  .card:hover { transform: translateY(-3px); border-color: var(--accent);
                box-shadow: 0 6px 16px rgba(190,150,170,.18); }
  .thumb { position: relative; aspect-ratio: 16/9; background: #f6edf0; }
  .thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .thumb .noimg { display: flex; align-items: center; justify-content: center;
                  height: 100%; font-size: 34px; }
  .rank { position: absolute; top: 8px; left: 8px; background: rgba(255,255,255,.92);
          color: var(--text); font-size: 12px; font-weight: 800; border-radius: 6px;
          padding: 3px 8px; border-left: 3px solid var(--accent); }
  .rank.r1 { border-color: var(--gold); color: var(--gold); }
  .rank.r2 { border-color: #9aa7c0; color: #7c8aa5; }
  .rank.r3 { border-color: #cf9067; color: #bd7f56; }
  .dur { position: absolute; bottom: 8px; right: 8px; background: rgba(0,0,0,.7);
         color: #fff; font-size: 11px; border-radius: 4px; padding: 2px 6px; }
  .cat { position: absolute; bottom: 8px; left: 8px; background: rgba(255,255,255,.88);
         color: var(--accent); font-size: 11px; border-radius: 4px; padding: 2px 7px; }
  .viral { position: absolute; bottom: 8px; left: 8px; background: var(--gold); color: #fff;
           font-size: 11px; font-weight: 800; border-radius: 5px; padding: 2px 8px;
           box-shadow: 0 1px 4px rgba(240,169,75,.5); }
  .fav-btn { position: absolute; top: 6px; right: 6px; width: 30px; height: 30px; border: none;
             border-radius: 50%; background: rgba(255,255,255,.92); color: #d7b3c1;
             font-size: 16px; line-height: 1; cursor: pointer; display: flex;
             align-items: center; justify-content: center; padding: 0;
             box-shadow: 0 1px 4px rgba(120,90,110,.25); transition: transform .1s, color .1s; }
  .fav-btn:hover { color: var(--accent); transform: scale(1.12); }
  .fav-btn.on { color: var(--gold); }
  #searchbar { display: none; align-items: center; gap: 6px; margin-left: auto; }
  #searchbar input { background: var(--card); border: 1px solid var(--line); color: var(--text);
                     border-radius: 999px; padding: 6px 14px; font-size: 13px; width: 200px;
                     font-family: inherit; }
  #searchbar input:focus { outline: none; border-color: var(--accent); }
  #searchbar .qgo { background: var(--accent); color: #fff; border: none; border-radius: 999px;
                    padding: 6px 14px; font-size: 13px; font-weight: 700; cursor: pointer; }
  #searchbar #qclear { background: none; border: none; color: var(--muted); font-size: 15px;
                       cursor: pointer; padding: 2px 6px; }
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
    <form id="searchbar">
      <input id="q" type="search" placeholder="검색어 (예: 회귀 로판)" autocomplete="off">
      <button type="submit" class="qgo">검색</button>
      <button type="button" id="qclear" title="검색 지우기">✕</button>
    </form>
    <button id="refresh">⟳ 새로고침</button>
  </div>
  <div class="tabs" id="tabs"></div>
  <div class="filters" id="filters"></div>
  <div class="periodbar" id="periodbar"></div>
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
      <li>크롬에서 <a href="https://www.instagram.com" target="_blank" style="color:#8f7fd8">instagram.com</a>에 로그인</li>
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
  ["youtube", "▶ 유튜브"], ["shorts", "⚡ 쇼츠"], ["viral", "🚀 떡상"],
  ["tiktok", "🎵 틱톡"], ["reels", "📸 릴스"], ["twitter", "🐦 트위터"],
  ["fav", "⭐ 즐겨찾기"],
];
const CATEGORIES = __CATEGORIES__;
const PERIODS = [["today", "오늘"], ["week", "이번 주"], ["month", "이번 달"]];
let state = { tab: "youtube", category: "all", period: "week", start: "", end: "", query: "" };
// 즐겨찾기: 이 브라우저(localStorage)에만 저장됩니다.
let favs = {};
try { favs = JSON.parse(localStorage.getItem("trend_favs") || "{}"); } catch (e) { favs = {}; }
let itemIndex = {};  // 현재 화면에 그린 항목 id→객체 (즐겨찾기 저장용)

const $ = (id) => document.getElementById(id);
$("date").textContent = new Date().toLocaleDateString("ko-KR",
  { year: "numeric", month: "long", day: "numeric", weekday: "long" });

function renderControls() {
  $("tabs").innerHTML = TABS.map(([id, label]) =>
    `<button class="tab ${state.tab === id ? "on" : ""}" data-tab="${id}">${label}</button>`).join("");
  // 검색바는 유튜브/쇼츠/떡상 탭에서만
  const showSearch = ["youtube", "shorts", "viral"].includes(state.tab);
  $("searchbar").style.display = showSearch ? "flex" : "none";
  if (showSearch) $("q").value = state.query;
  // 즐겨찾기 탭은 카테고리·기간 필터가 없음
  if (state.tab === "fav") {
    $("filters").style.display = "none";
    $("periodbar").style.display = "none";
    return;
  }
  let chips = "";
  if (state.tab !== "tiktok" && state.tab !== "twitter") {
    chips = CATEGORIES.map(([id, label]) =>
      `<span class="chip ${state.category === id ? "on" : ""}" data-cat="${id}">${label}</span>`).join("");
  }
  $("filters").innerHTML = chips;
  $("filters").style.display = chips ? "" : "none";
  // 릴스(해시태그 인기)·트위터(실시간 트렌드)는 기간 필터가 적용되지 않음
  let periods = "";
  if (state.tab !== "reels" && state.tab !== "twitter") {
    periods = `<span class="plabel">기간</span>` + PERIODS.map(([id, label]) =>
      `<button class="period ${state.period === id ? "on" : ""}" data-period="${id}">${label}</button>`).join("");
    if (state.tab !== "tiktok") {  // 날짜 직접 지정은 유튜브/쇼츠만 지원
      periods += `<span class="range ${state.period === "custom" ? "on" : ""}">
        <input type="date" id="d-start" value="${state.start}"> ~
        <input type="date" id="d-end" value="${state.end}">
        <button class="apply" id="d-apply">직접 지정</button></span>`;
    }
  }
  $("periodbar").innerHTML = periods;
  $("periodbar").style.display = periods ? "" : "none";
}

document.addEventListener("click", (e) => {
  const t = e.target;
  const favBtn = t.closest ? t.closest(".fav-btn") : null;
  if (favBtn) { e.preventDefault(); toggleFav(favBtn.dataset.fav); return; }
  if (t.id === "fav-clear") {
    if (confirm("즐겨찾기를 모두 비울까요?")) { favs = {}; saveFavs(); load(); }
    return;
  }
  if (t.dataset.tab) {
    state.tab = t.dataset.tab;
    if (state.tab === "tiktok" && state.period === "custom") state.period = "week";
    load();
  }
  else if (t.dataset.cat) { state.category = t.dataset.cat; state.query = ""; load(); }
  else if (t.dataset.period) { state.period = t.dataset.period; load(); }
  else if (t.id === "d-apply") {
    const s = $("d-start").value, en = $("d-end").value;
    if (!s || !en) { alert("시작일과 종료일을 모두 선택해 주세요."); return; }
    if (s > en) { alert("시작일이 종료일보다 늦을 수 없습니다."); return; }
    state.start = s; state.end = en; state.period = "custom"; load();
  }
});
$("refresh").onclick = () => load(true);

$("searchbar").addEventListener("submit", (e) => {
  e.preventDefault();
  state.query = $("q").value.trim();
  load();
});
$("qclear").onclick = () => { state.query = ""; $("q").value = ""; load(); };

function saveFavs() {
  try { localStorage.setItem("trend_favs", JSON.stringify(favs)); } catch (e) {}
}

function toggleFav(id) {
  if (favs[id]) {
    delete favs[id];
  } else {
    const it = itemIndex[id] || favs[id];
    if (it) favs[id] = it;
  }
  saveFavs();
  if (state.tab === "fav") { load(); return; }
  const on = !!favs[id];
  document.querySelectorAll(".fav-btn").forEach((b) => {
    if (b.dataset.fav === id) { b.classList.toggle("on", on); b.textContent = on ? "★" : "☆"; }
  });
}

async function load(refresh = false) {
  renderControls();
  $("grid").innerHTML = "";
  $("cached").innerHTML = "";
  $("status").className = "";
  $("ig-setup").style.display = "none";
  itemIndex = {};

  if (state.tab === "fav") {
    const items = Object.values(favs);
    $("status").textContent = items.length
      ? "" : "아직 즐겨찾기한 영상이 없어요. 카드 오른쪽 위의 ☆를 누르면 여기에 모입니다.";
    if (items.length) {
      $("cached").innerHTML = `<span>⭐ 즐겨찾기 ${items.length}개 · 이 브라우저에 저장됨</span>`
        + `<button id="fav-clear">전체 비우기</button>`;
    }
    $("grid").innerHTML = items.map((it, i) => card(it, i + 1)).join("");
    return;
  }

  if (state.tab === "reels") {
    const st = await fetch("/api/ig/status").then((r) => r.json()).catch(() => ({connected: false}));
    if (!st.connected) { $("status").textContent = ""; $("ig-setup").style.display = "block"; return; }
  }

  $("status").textContent = state.tab === "viral"
    ? "불러오는 중… (떡상은 채널 구독자 수까지 조회해서 조금 더 걸려요)"
    : (refresh ? "새로 불러오는 중…" : "불러오는 중… (전체 카테고리는 조금 걸릴 수 있어요)");
  const q = new URLSearchParams({ tab: state.tab, category: state.category,
                                  period: state.period, refresh: refresh ? "1" : "0" });
  if (state.period === "custom") { q.set("start", state.start); q.set("end", state.end); }
  if (state.query) q.set("q", state.query);
  try {
    const res = await fetch("/api/trends?" + q);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || res.statusText);
    $("status").textContent = data.items.length ? "" : "결과가 없습니다.";
    let info = "업데이트: " + new Date(data.cachedAt * 1000).toLocaleTimeString("ko-KR")
      + (data.fromCache ? " (1시간 캐시)" : "") + " · " + data.items.length + "개";
    if (state.tab === "reels") info += " · 해시태그 인기 릴스 기준";
    if (state.tab === "twitter") info += " · 🐦 한국 실시간 트렌드 (trends24.in)";
    if (state.tab === "viral") info += " · 🚀 구독자 수 대비 조회수 배수순";
    if (state.query) info += ` · 🔍 "${esc(state.query)}"`;
    if (state.period === "custom") info += ` · ${state.start} ~ ${state.end} (업로드 시점은 근사치)`;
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
  itemIndex[it.id] = it;  // 즐겨찾기 저장용으로 기억
  const faved = !!favs[it.id];
  const img = it.thumbnail
    ? `<img src="${esc(it.thumbnail)}" loading="lazy" alt="">`
    : `<div class="noimg">${it.title && it.title.startsWith("#") ? "#️⃣" : (it.icon || "🎵")}</div>`;
  const badge = it.viralScore
    ? `<span class="viral">🚀 ×${it.viralScore}</span>`
    : (it.category ? `<span class="cat">${esc(it.category)}</span>` : "");
  const left = (it.viralScore && it.subsText)
    ? `구독자 ${esc(it.subsText)}`
    : `${esc(it.channel)}${it.published ? " · " + esc(it.published) : ""}`;
  return `<a class="card" href="${esc(it.url)}" target="_blank" rel="noopener">
    <div class="thumb">${img}
      <span class="rank r${Math.min(rank, 4)}">${rank}위</span>
      <button class="fav-btn ${faved ? "on" : ""}" data-fav="${esc(it.id)}"
              title="즐겨찾기">${faved ? "★" : "☆"}</button>
      ${it.duration ? `<span class="dur">${esc(it.duration)}</span>` : ""}
      ${badge}
    </div>
    <div class="body">
      <div class="title">${esc(it.title)}</div>
      <div class="meta"><span>${left}</span>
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
            start = q.get("start", [""])[0]
            end = q.get("end", [""])[0]
            query = q.get("q", [""])[0].strip()
            # 키워드 검색 시에는 카테고리 검증을 건너뛴다
            ok = tab in ("youtube", "shorts", "tiktok", "reels", "viral", "twitter") \
                and (bool(query) or category in CATEGORY_QUERY)
            if period == "custom":
                # 날짜 직접 지정은 유튜브/쇼츠/떡상에서만 지원
                st_, en_ = _parse_date(start), _parse_date(end)
                ok = ok and tab in ("youtube", "shorts", "viral") \
                    and st_ is not None and en_ is not None and st_ <= en_
            else:
                ok = ok and period in ("today", "week", "month")
            if not ok:
                self._send(400, "application/json; charset=utf-8",
                           json.dumps({"error": "잘못된 요청"}).encode("utf-8"))
                return
            try:
                result = get_trends(tab, category, period, refresh, start, end, query)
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
    # 윈도우 콘솔이 cp949일 때 이모지/한글 출력으로 죽지 않도록
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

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
