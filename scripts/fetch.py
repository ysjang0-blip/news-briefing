"""구글 뉴스 RSS에서 관심 키워드별 최신 기사를 수집해 data/raw/에 저장한다.

사용법: python scripts/fetch.py
설정: config.json 의 keywords 목록 사용.
      keywords_sheet_csv 에 구글 시트 주소가 있으면 시트의 키워드를 우선 사용한다.
"""
import csv
import html
import io
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RETRY_DELAY_SECONDS = 10 * 60

# 나라별 구글 뉴스 판: kr = 한국판(한국어), us = 미국판(영문)
_EDITIONS = {
    "kr": "hl=ko&gl=KR&ceid=KR:ko",
    "us": "hl=en-US&gl=US&ceid=US:en",
}


def rss_url(keyword, region="kr"):
    """키워드와 나라(kr/us)에 맞는 구글 뉴스 RSS 검색 주소를 만든다."""
    edition = _EDITIONS.get(region, _EDITIONS["kr"])
    return f"https://news.google.com/rss/search?q={urllib.parse.quote(keyword)}&{edition}"


def keyword_plan(config):
    """config 의 keywords(한국)와 keywords_us(미국)를 (키워드, 나라) 목록으로 합친다."""
    plan = [(kw, "kr") for kw in config.get("keywords", [])]
    plan += [(kw, "us") for kw in config.get("keywords_us", [])]
    return plan


def parse_sheet_keywords(csv_text):
    """구글 시트 CSV → {"keywords": A열, "keywords_us": B열}. 첫 줄(제목)과 빈 칸은 건너뛴다."""
    rows = list(csv.reader(io.StringIO(csv_text)))[1:]
    columns = {"keywords": 0, "keywords_us": 1}
    return {
        key: [row[i].strip() for row in rows if len(row) > i and row[i].strip()]
        for key, i in columns.items()
    }


def apply_sheet_keywords(config, sheet):
    """시트 키워드로 config 의 키워드를 바꾼다. 시트가 없거나 통째로 비어 있으면 config 그대로."""
    if not sheet or not (sheet["keywords"] or sheet["keywords_us"]):
        return config
    return {**config, **sheet}


def fetch_sheet_keywords(url):
    """구글 시트를 CSV로 받아 키워드를 읽는다. (네트워크 사용)"""
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (news-briefing-bot)"})
    with urllib.request.urlopen(request, timeout=30) as response:
        # 시트가 공개되어 있지 않으면 구글 로그인 페이지(HTML)가 오므로 CSV인지 확인한다
        content_type = response.headers.get("Content-Type", "")
        if "text/csv" not in content_type:
            raise ValueError(f"CSV가 아닌 응답({content_type}) — 시트 공유 설정을 확인하세요")
        return parse_sheet_keywords(response.read().decode("utf-8"))


def load_keywords(config):
    """keywords_sheet_csv 가 있으면 시트 키워드를 적용한다. 실패하면 config.json 키워드를 쓴다."""
    url = config.get("keywords_sheet_csv")
    if not url:
        return config
    try:
        sheet = fetch_sheet_keywords(url)
    except Exception as e:
        print(f"[warn] 구글 시트 읽기 실패, config.json 키워드 사용: {e}", file=sys.stderr)
        return config
    merged = apply_sheet_keywords(config, sheet)
    if merged is config:
        print("[warn] 구글 시트가 비어 있어 config.json 키워드 사용", file=sys.stderr)
    else:
        print(f"[info] 구글 시트 키워드 사용: 한국 {len(sheet['keywords'])}개, 미국 {len(sheet['keywords_us'])}개")
    return merged

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text):
    return html.unescape(_TAG_RE.sub(" ", text)).strip()


def parse_rss(xml_text):
    """RSS XML 문자열 → 기사 dict 목록 (title, link, published, source, description)."""
    root = ET.fromstring(xml_text)
    articles = []
    for item in root.iter("item"):
        published = None
        pub_date = item.findtext("pubDate")
        if pub_date:
            try:
                published = parsedate_to_datetime(pub_date).astimezone(timezone.utc).isoformat()
            except (ValueError, TypeError):
                published = None
        articles.append({
            "title": (item.findtext("title") or "").strip(),
            "link": (item.findtext("link") or "").strip(),
            "published": published,
            "source": (item.findtext("source") or "").strip(),
            "description": _strip_html(item.findtext("description") or ""),
        })
    return articles


def filter_recent(articles, now, hours=24):
    """published 가 now 기준 최근 hours 이내인 기사만 남긴다. 날짜 없는 기사는 버린다."""
    cutoff = now - timedelta(hours=hours)
    recent = []
    for article in articles:
        if not article.get("published"):
            continue
        published = datetime.fromisoformat(article["published"])
        if published >= cutoff:
            recent.append(article)
    return recent


def dedupe(articles):
    """같은 링크 또는 같은 (제목, 언론사) 조합의 기사를 한 번만 남긴다."""
    seen_links = set()
    seen_title_source = set()
    result = []
    for article in articles:
        link = article.get("link")
        title_source = (article.get("title"), article.get("source"))
        if link in seen_links or title_source in seen_title_source:
            continue
        seen_links.add(link)
        seen_title_source.add(title_source)
        result.append(article)
    return result


def serialize_raw(date, collected_at, articles):
    """수집 결과를 '기사 1건 = 1줄' JSON 문자열로 만든다 (AI가 한 번에 읽기 쉽도록)."""
    article_lines = ",\n    ".join(json.dumps(a, ensure_ascii=False) for a in articles)
    return (
        "{\n"
        f'  "date": {json.dumps(date)},\n'
        f'  "collected_at": {json.dumps(collected_at)},\n'
        '  "articles": [\n'
        f"    {article_lines}\n"
        "  ]\n"
        "}\n"
    ) if articles else json.dumps(
        {"date": date, "collected_at": collected_at, "articles": []}, ensure_ascii=False, indent=2
    )


def fetch_keyword(keyword, region="kr"):
    """키워드 하나에 대한 구글 뉴스 RSS를 받아 기사 목록으로 반환한다. (네트워크 사용)"""
    url = rss_url(keyword, region)
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (news-briefing-bot)"})
    with urllib.request.urlopen(request, timeout=30) as response:
        xml_text = response.read().decode("utf-8")
    articles = parse_rss(xml_text)
    for article in articles:
        article["keyword"] = keyword
    return articles


def collect_articles(config, now):
    """한 차례 수집. 일부 키워드 실패 시에도 성공한 기사는 유지한다."""
    all_articles = []
    failed = 0
    for keyword, region in keyword_plan(config):
        try:
            articles = fetch_keyword(keyword, region)
        except Exception as e:  # 키워드 하나가 실패해도 나머지는 계속
            print(f"[warn] '{keyword}' 수집 실패: {e}", file=sys.stderr)
            failed += 1
            continue
        recent = filter_recent(articles, now=now, hours=config.get("hours", 24))
        print(f"[info] '{keyword}'({region}): {len(recent)}건 (최근 {config.get('hours', 24)}시간)")
        all_articles.extend(recent)

    all_articles = dedupe(all_articles)
    all_articles.sort(key=lambda a: a["published"], reverse=True)
    return all_articles, failed


def main():
    config = load_keywords(json.loads((ROOT / "config.json").read_text(encoding="utf-8")))
    now = datetime.now(timezone.utc)
    planned = len(keyword_plan(config))
    if not planned:
        print("[error] 수집 키워드가 없습니다.", file=sys.stderr)
        return 1
    all_articles, failed = collect_articles(config, now)
    if not all_articles:
        print(f"[warn] 기사 0건 (실패 {failed}/{planned}): 10분 후 수집만 1회 재시도합니다.", flush=True)
        time.sleep(RETRY_DELAY_SECONDS)
        all_articles, failed = collect_articles(config, now)
        if not all_articles:
            print(
                f"::error::재시도 후 기사 0건 (실패 {failed}/{planned}). Claude 요약 및 배포를 중단합니다.",
                file=sys.stderr,
            )
            return 1
    if failed:
        print(f"[warn] 일부 키워드 수집 실패 ({failed}/{planned}); 확보한 기사로 진행합니다.", file=sys.stderr)

    kst = now.astimezone(timezone(timedelta(hours=9)))
    out_path = ROOT / "data" / "raw" / f"{kst:%Y-%m-%d}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        serialize_raw(f"{kst:%Y-%m-%d}", now.isoformat(), all_articles),
        encoding="utf-8",
    )
    print(f"[info] 총 {len(all_articles)}건 저장 → {out_path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
