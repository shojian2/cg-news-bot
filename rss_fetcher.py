#!/usr/bin/env python3
"""Fetch and parse RSS 2.0 / Atom feeds using only the Python standard library."""

from __future__ import annotations

import email.utils
import html
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

JST = timezone(timedelta(hours=9))
BLOCK_TAG_RE = re.compile(r"</?(?:p|div|br|li|tr|h[1-6]|blockquote)\b[^>]*>", re.IGNORECASE)
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")


def _strip_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _clean_text(text: str | None, max_len: int = 240) -> str:
    if not text:
        return ""
    unescaped = html.unescape(text)
    spaced = BLOCK_TAG_RE.sub(" ", unescaped)
    stripped = HTML_TAG_RE.sub("", spaced)
    normalized = WHITESPACE_RE.sub(" ", stripped).strip()
    if len(normalized) > max_len:
        return normalized[: max_len - 1].rstrip() + "…"
    return normalized


def parse_datetime(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    value = raw.strip()
    # Try RFC 2822 (RSS pubDate)
    try:
        dt = email.utils.parsedate_to_datetime(value)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(JST)
    except (TypeError, ValueError):
        pass

    # Try ISO 8601 (Atom published/updated)
    iso_candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(JST)
    except ValueError:
        return None


def parse_feed_xml(xml_text: str, source_name: str = "") -> list[dict[str, Any]]:
    """Parse RSS 2.0 or Atom XML text into a normalized list of entries."""
    root = ET.fromstring(xml_text)
    root_name = _strip_tag(root.tag).lower()
    entries: list[dict[str, Any]] = []

    if root_name == "feed":
        # Atom feed
        for elem in root:
            if _strip_tag(elem.tag).lower() != "entry":
                continue
            title = ""
            url = ""
            published_raw = ""
            summary = ""
            for child in elem:
                cname = _strip_tag(child.tag).lower()
                if cname == "title" and not title:
                    title = _clean_text("".join(child.itertext()), max_len=200)
                elif cname == "link":
                    href = (child.attrib.get("href") or "").strip()
                    rel = (child.attrib.get("rel") or "alternate").strip()
                    if href and (not url or rel == "alternate"):
                        url = href
                elif cname in ("published", "updated"):
                    candidate = (child.text or "").strip()
                    if candidate and (not published_raw or cname == "published"):
                        published_raw = candidate
                elif cname in ("summary", "content") and not summary:
                    summary = _clean_text("".join(child.itertext()), max_len=240)
            if title and url:
                dt = parse_datetime(published_raw)
                entries.append(
                    {
                        "source": source_name,
                        "title": title,
                        "url": url,
                        "published_at": dt.strftime("%Y-%m-%d %H:%M JST") if dt else "",
                        "published_dt": dt,
                        "summary": summary,
                    }
                )
    else:
        # RSS 2.0 / RDF
        items = [elem for elem in root.iter() if _strip_tag(elem.tag).lower() == "item"]
        for item in items:
            title = ""
            url = ""
            published_raw = ""
            summary = ""
            for child in item:
                cname = _strip_tag(child.tag).lower()
                if cname == "title" and not title:
                    title = _clean_text("".join(child.itertext()), max_len=200)
                elif cname == "link" and not url:
                    url = (child.text or "").strip()
                elif cname in ("pubdate", "date", "published", "updated") and not published_raw:
                    published_raw = (child.text or "").strip()
                elif cname in ("description", "summary", "encoded") and not summary:
                    summary = _clean_text("".join(child.itertext()), max_len=240)
            if title and url:
                dt = parse_datetime(published_raw)
                entries.append(
                    {
                        "source": source_name,
                        "title": title,
                        "url": url,
                        "published_at": dt.strftime("%Y-%m-%d %H:%M JST") if dt else "",
                        "published_dt": dt,
                        "summary": summary,
                    }
                )

    return entries


def fetch_feed_xml(url: str, timeout: int = 20) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "cg-news-bot/2.0 (+https://github.com/shojian2/cg-news-bot)",
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        encoding = response.headers.get_content_charset() or "utf-8"
        return raw.decode(encoding, errors="replace")


def fetch_recent_rss_items(
    sites: list[dict[str, Any]],
    *,
    now: datetime,
    lookback_days: int = 7,
    max_items_per_feed: int = 8,
    exclude_urls: set[str] | None = None,
    exclude_keywords: list[str] | None = None,
    timeout: int = 20,
) -> list[dict[str, str]]:
    """Fetch recent RSS/Atom entries from configured sites, skipping failures gracefully."""
    cutoff = now - timedelta(days=lookback_days)
    excluded = exclude_urls or set()
    lower_keywords = [kw.strip().lower() for kw in (exclude_keywords or []) if kw.strip()]
    collected: list[dict[str, Any]] = []

    for site in sites:
        if site.get("enabled", True) is False:
            continue
        rss_url = str(site.get("rss", "")).strip()
        if not rss_url:
            continue
        source_name = str(site.get("name") or site.get("url") or rss_url).strip()
        try:
            xml_text = fetch_feed_xml(rss_url, timeout=timeout)
            entries = parse_feed_xml(xml_text, source_name=source_name)
        except Exception as exc:
            print(f"WARNING: Failed to fetch RSS feed {source_name} ({rss_url}): {exc}", file=sys.stderr)
            continue

        kept_for_feed: list[dict[str, Any]] = []
        for entry in entries:
            url = entry["url"]
            if url in excluded:
                continue
            dt = entry.get("published_dt")
            if dt is None or dt < cutoff:
                continue
            haystack = f"{entry['title']} {entry.get('summary', '')}".lower()
            if any(kw in haystack for kw in lower_keywords):
                continue
            kept_for_feed.append(entry)

        kept_for_feed.sort(key=lambda item: item["published_dt"], reverse=True)
        collected.extend(kept_for_feed[:max_items_per_feed])

    collected.sort(key=lambda item: item["published_dt"], reverse=True)
    return [
        {
            "source": item["source"],
            "title": item["title"],
            "url": item["url"],
            "published_at": item["published_at"],
            "summary": item["summary"],
        }
        for item in collected
    ]
