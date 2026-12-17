"""
IEEE Xplore database adapter, URL normalization, and lightweight JSON/HTTP helpers.
"""

from datetime import datetime
import html
import json
import os
import re
import socket
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlencode, urlsplit

from .base import BaseAdapter
from ..auth import build_cookie_header
from ..errors import ToolError
from ..registry import database_url

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

IEEE_CONTENT_TYPES: dict[str, str | None] = {
    "all": None,
    "journals": "ContentType:Journals",
    "conferences": "ContentType:Conferences",
    "magazines": "ContentType:Magazines",
    "early_access": "ContentType:Early Access Articles",
    "standards": "ContentType:Standards",
    "books": "ContentType:Books",
}

IEEE_SORT_TYPES: dict[str, str] = {
    "relevance": "relevance",
    "newest": "newest",
    "date": "newest",
    "oldest": "oldest",
    "citations": "paper-citations",
    "paper-citations": "paper-citations",
}

IEEE_OFFICIAL_CONTENT_TYPES: dict[str, str | None] = {
    "all": None,
    "journals": "Journals",
    "conferences": "Conferences",
    "magazines": "Magazines",
    "early_access": "Early Access",
    "standards": "Standards",
    "books": "Books",
}


def ieee_api_key() -> str:
    """Read optional official IEEE Developer API key from environment."""
    return os.environ.get("IEEE_API_KEY", "").strip()


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def extract_ieee_arnumber(url_or_id: str) -> str | None:
    """Extract numeric IEEE arnumber from a URL or bare digit ID."""
    if not isinstance(url_or_id, str):
        return None
    raw = url_or_id.strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+", raw):
        return raw
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    match = re.search(r"/(?:abstract/)?document/(\d+)", parsed.path)
    if match:
        return match.group(1)
    qs = parse_qs(parsed.query)
    arnumber = (qs.get("arnumber") or [""])[0].strip()
    if re.fullmatch(r"\d+", arnumber):
        return arnumber
    match = re.search(r"/iel\d+/\d+/\d+/0*(\d+)\.pdf", parsed.path, re.IGNORECASE)
    if match:
        return match.group(1)
    return None


def normalize_ieee_url(url_or_id: str) -> dict[str, str | None]:
    """Validate and normalize an IEEE URL (detail, stamp, getPDF, PDF, or numeric arnumber)."""
    if not isinstance(url_or_id, str) or not url_or_id.strip():
        raise ToolError("INVALID_URL", "Provide an IEEE Xplore URL or numeric arnumber.")
    raw = url_or_id.strip()
    if re.fullmatch(r"\d+", raw):
        arnumber = raw
        return {
            "arnumber": arnumber,
            "detail_url": f"https://ieeexplore.ieee.org/document/{arnumber}/",
            "pdf_url": f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}",
            "stamp_url": f"https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={arnumber}",
        }
    if not database_url("ieee", raw):
        raise ToolError("INVALID_URL", "Use an HTTPS URL belonging to IEEE Xplore (ieee.org) or a numeric arnumber.")
    arnumber = extract_ieee_arnumber(raw)
    if arnumber:
        return {
            "arnumber": arnumber,
            "detail_url": f"https://ieeexplore.ieee.org/document/{arnumber}/",
            "pdf_url": f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}",
            "stamp_url": f"https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={arnumber}",
        }
    if urlsplit(raw).path.lower().endswith(".pdf"):
        return {
            "arnumber": None,
            "detail_url": raw,
            "pdf_url": raw,
            "stamp_url": raw,
        }
    raise ToolError("INVALID_URL", "Could not extract an IEEE article number (arnumber) from the URL.")


def build_ieee_bibtex(meta: dict) -> str:
    """Build a standard BibTeX entry from structured paper metadata."""
    title = _clean_text(meta.get("title") or "")
    if not title:
        return ""
    arnumber = str(meta.get("arnumber") or "").strip()
    raw_authors = meta.get("authors") or []
    if isinstance(raw_authors, str):
        authors = [a.strip() for a in raw_authors.split(";") if a.strip()]
    else:
        authors = [_clean_text(a) for a in raw_authors if _clean_text(a)]
    venue = _clean_text(meta.get("venue") or meta.get("journal") or "")
    year = str(meta.get("year") or "").strip()
    volume = str(meta.get("volume") or "").strip()
    issue = str(meta.get("issue") or "").strip()
    pages = str(meta.get("pages") or "").strip()
    doi = str(meta.get("doi") or "").strip()
    issn = str(meta.get("issn") or "").strip()
    content_type = str(meta.get("content_type") or "").lower()

    is_conf = "conference" in content_type or "proceedings" in venue.lower()
    entry_type = "INPROCEEDINGS" if is_conf else "ARTICLE"
    cite_key = arnumber or "ieee_paper"
    if not arnumber and authors and year:
        last = re.sub(r"[^A-Za-z0-9]", "", authors[0].split()[-1]) or "author"
        cite_key = f"{last}{year}"

    lines = [f"@{entry_type}{{{cite_key},"]
    if authors:
        lines.append(f"  author={{{' and '.join(authors)}}},")
    lines.append(f"  title={{{title}}},")
    if venue:
        venue_field = "booktitle" if is_conf else "journal"
        lines.append(f"  {venue_field}={{{venue}}},")
    if year:
        lines.append(f"  year={{{year}}},")
    if volume:
        lines.append(f"  volume={{{volume}}},")
    if issue:
        lines.append(f"  number={{{issue}}},")
    if pages:
        lines.append(f"  pages={{{pages}}},")
    if doi:
        lines.append(f"  doi={{{doi}}},")
    if issn:
        lines.append(f"  issn={{{issn}}},")
    lines.append("}")
    return "\n".join(lines)


def _format_pages(start_page: object, end_page: object) -> str:
    sp = str(start_page or "").strip()
    ep = str(end_page or "").strip()
    if sp and ep and sp != ep:
        return f"{sp}-{ep}"
    return sp or ep


def _http_json_request(url: str, *, payload: dict | None = None, referer: str, timeout: float) -> dict:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://ieeexplore.ieee.org",
        "Referer": referer,
        "User-Agent": _USER_AGENT,
    }
    data = None
    method = "GET"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}")
        parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(parsed, dict):
            raise ValueError("Unexpected non-object JSON response")
        return parsed


def ieee_api_search(
    query: str,
    *,
    page: int = 1,
    page_size: int = 25,
    year_from: int | None = None,
    year_to: int | None = None,
    content_type: str | None = None,
    sort_by: str | None = None,
    author: str | None = None,
    publication_title: str | None = None,
    affiliation: str | None = None,
    open_access: bool | None = None,
    timeout: float = 15.0,
) -> dict:
    """Search IEEE Xplore directly via /rest/search without full browser rendering."""
    clauses = []
    q_text = query.strip()
    if q_text:
        clauses.append(q_text)
    for field_label, val in (
        ("Authors", author),
        ("Publication Title", publication_title),
        ("Author Affiliations", affiliation),
    ):
        if isinstance(val, str) and val.strip():
            safe_val = val.replace('"', "").strip()
            if safe_val:
                clauses.append(f'("{field_label}":"{safe_val}")')
    combined_query = " AND ".join(clauses) if len(clauses) > 1 else (clauses[0] if clauses else "")

    payload: dict = {
        "queryText": combined_query,
        "newsearch": True,
        "pageNumber": str(page),
        "rowsPerPage": str(min(page_size, 100)),
    }
    if year_from is not None or year_to is not None:
        y_from = int(year_from) if year_from is not None else 1884
        y_to = int(year_to) if year_to is not None else datetime.now().year + 1
        payload["ranges"] = [f"{y_from}_{y_to}_Year"]
    if content_type:
        refinement = IEEE_CONTENT_TYPES.get(content_type)
        if refinement:
            payload["refinements"] = [refinement]
    if open_access is True:
        payload["openAccess"] = True
    if sort_by:
        sort_val = IEEE_SORT_TYPES.get(sort_by)
        if sort_val:
            payload["sortType"] = sort_val

    try:
        data = _http_json_request(
            "https://ieeexplore.ieee.org/rest/search",
            payload=payload,
            referer="https://ieeexplore.ieee.org/search/searchresult.jsp",
            timeout=timeout,
        )
    except urllib.error.HTTPError as error:
        return {"success": False, "error": f"HTTP {error.code}"}
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, ValueError, RuntimeError) as error:
        return {"success": False, "error": f"API request failed ({type(error).__name__})"}

    total_raw = data.get("totalRecords", 0)
    total_str = f"{total_raw:,}" if isinstance(total_raw, int) else str(total_raw or "")

    papers = []
    for rec in data.get("records") or ():
        if not isinstance(rec, dict):
            continue
        arnumber = str(rec.get("articleNumber") or "").strip()
        title = _clean_text(rec.get("articleTitle") or rec.get("highlightedTitle") or "")
        if not title:
            continue
        author_names = [
            _clean_text(a.get("preferredName") or a.get("normalizedName") or "")
            for a in (rec.get("authors") or ())
            if isinstance(a, dict)
        ]
        access_type = rec.get("accessType") if isinstance(rec.get("accessType"), dict) else {}
        is_oa = bool(rec.get("isOpenAccess") or access_type.get("type") == "open-access")
        doc_link = rec.get("documentLink") or (f"/document/{arnumber}/" if arnumber else "")
        url = (
            f"https://ieeexplore.ieee.org{doc_link}"
            if isinstance(doc_link, str) and doc_link.startswith("/")
            else (doc_link if isinstance(doc_link, str) else "")
        )
        pdf_url = f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}" if arnumber else ""
        paper = {
            "title": title,
            "arnumber": arnumber,
            "url": url,
            "authors": "; ".join(name for name in author_names if name),
            "year": str(rec.get("publicationYear") or "").strip(),
            "venue": _clean_text(rec.get("publicationTitle") or rec.get("displayPublicationTitle") or ""),
            "content_type": _clean_text(rec.get("contentType") or rec.get("displayContentType") or ""),
            "doi": str(rec.get("doi") or "").strip(),
            "is_open_access": is_oa,
            "volume": str(rec.get("volume") or "").strip(),
            "issue": str(rec.get("issue") or "").strip(),
            "pages": _format_pages(rec.get("startPage"), rec.get("endPage")),
            "abstract": _clean_text(rec.get("abstract") or "")[:300],
            "pdfUrl": pdf_url,
        }
        if isinstance(rec.get("citationCount"), int):
            paper["citations"] = rec["citationCount"]
        papers.append(paper)

    return {
        "success": True,
        "total": total_str,
        "page": page,
        "page_size": page_size,
        "papers": papers,
        "source": "api",
    }


def ieee_api_bibtex(arnumber: str, *, timeout: float = 10.0) -> str:
    """Fetch official BibTeX from IEEE citation endpoint; return empty string on failure."""
    if not re.fullmatch(r"\d+", str(arnumber or "").strip()):
        return ""
    try:
        data = _http_json_request(
            "https://ieeexplore.ieee.org/rest/search/citation/format",
            payload={
                "recordIds": [str(arnumber).strip()],
                "download-format": "download-bibtex",
                "lite": True,
            },
            referer=f"https://ieeexplore.ieee.org/document/{arnumber}",
            timeout=timeout,
        )
        bib = data.get("data")
        return bib.replace("\r\n", "\n").strip() if isinstance(bib, str) else ""
    except Exception:
        return ""


def ieee_api_detail(url_or_id: str, *, timeout: float = 15.0, include_bibtex: bool = True) -> dict:
    """Fetch structured IEEE paper metadata and BibTeX via /rest/document/{id}/abstract."""
    normalized = normalize_ieee_url(url_or_id)
    arnumber = normalized.get("arnumber")
    if not arnumber:
        return {"success": False, "error": "missing arnumber for metadata lookup"}
    referer = normalized["detail_url"] or f"https://ieeexplore.ieee.org/document/{arnumber}/"
    try:
        meta = _http_json_request(
            f"https://ieeexplore.ieee.org/rest/document/{arnumber}/abstract",
            referer=referer,
            timeout=timeout,
        )
    except urllib.error.HTTPError as error:
        return {"success": False, "error": f"HTTP {error.code}"}
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, ValueError, RuntimeError) as error:
        return {"success": False, "error": f"API request failed ({type(error).__name__})"}

    title = _clean_text(meta.get("formulaStrippedArticleTitle") or meta.get("title") or "")
    if not title:
        return {"success": False, "error": "Paper title not found in API metadata"}

    authors: list[str] = []
    affiliations: list[str] = []
    for item in meta.get("authors") or ():
        if not isinstance(item, dict):
            continue
        name = _clean_text(item.get("name"))
        if name:
            authors.append(name)
        aff = item.get("affiliation")
        if isinstance(aff, list):
            for entry in aff:
                cleaned = _clean_text(entry)
                if cleaned and cleaned not in affiliations:
                    affiliations.append(cleaned)
        elif isinstance(aff, str):
            cleaned = _clean_text(aff)
            if cleaned and cleaned not in affiliations:
                affiliations.append(cleaned)

    keywords: list[str] = []
    for group in meta.get("keywords") or ():
        if isinstance(group, dict):
            for kw in group.get("kwd") or ():
                cleaned = _clean_text(kw)
                if cleaned and cleaned not in keywords:
                    keywords.append(cleaned)

    raw_issn = meta.get("issn")
    if isinstance(raw_issn, list):
        issn_vals = [
            _clean_text(item.get("value"))
            for item in raw_issn
            if isinstance(item, dict) and item.get("value")
        ]
        issn = ", ".join(dict.fromkeys(v for v in issn_vals if v))
    else:
        issn = _clean_text(raw_issn or "")

    venue = _clean_text(meta.get("publicationTitle") or meta.get("displayPublicationTitle") or "")
    start_page = str(meta.get("startPage") or "").strip()
    end_page = str(meta.get("endPage") or "").strip()
    pages = _format_pages(start_page, end_page)
    year = str(meta.get("publicationYear") or "").strip()
    if not year:
        m_year = re.search(r"\b(19|20)\d{2}\b", str(meta.get("publicationDate") or ""))
        if m_year:
            year = m_year.group(0)

    content_type = _clean_text(
        meta.get("contentTypeDisplay") or meta.get("xploreDocumentType") or meta.get("contentType") or ""
    )
    is_oa = bool(meta.get("isOpenAccess") or meta.get("openAccessFlag") == "1" or meta.get("isFreeDocument"))

    result: dict = {
        "success": True,
        "arnumber": arnumber,
        "title": title,
        "authors": authors,
        "affiliation": "; ".join(affiliations),
        "abstract": _clean_text(meta.get("abstract") or ""),
        "venue": venue,
        "journal": venue,
        "year": year,
        "pubDate": _clean_text(meta.get("publicationDate") or meta.get("displayPublicationDate") or ""),
        "volume": str(meta.get("volume") or "").strip(),
        "issue": str(meta.get("issue") or "").strip(),
        "start_page": start_page,
        "end_page": end_page,
        "pages": pages,
        "doi": str(meta.get("doi") or "").strip(),
        "issn": issn,
        "keywords": keywords,
        "content_type": content_type,
        "is_open_access": is_oa,
        "pdfUrl": f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}",
        "source": "api",
    }
    citations = meta.get("citationCount") or meta.get("citationCountPaper")
    if isinstance(citations, int):
        result["citations"] = citations

    bibtex = ieee_api_bibtex(arnumber, timeout=min(timeout, 10.0)) if include_bibtex else ""
    result["bibtex"] = bibtex or build_ieee_bibtex(result)
    return result


def _official_api_request(params: dict, *, api_key: str, timeout: float = 15.0) -> dict:
    """Call IEEE Xplore official Metadata API v1 without ever exposing api_key in errors."""
    query_params = {**params, "apikey": api_key}
    url = "https://ieeexploreapi.ieee.org/api/v1/search/articles?" + urlencode(query_params)
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
            if not isinstance(parsed, dict):
                raise ValueError("Unexpected non-object JSON response")
            return parsed
    except urllib.error.HTTPError as error:
        raise urllib.error.HTTPError(
            "https://ieeexploreapi.ieee.org/api/v1/search/articles",
            error.code,
            error.reason,
            error.headers,
            None,
        ) from None
    except urllib.error.URLError as error:
        raise RuntimeError(f"URLError ({type(error.reason).__name__})") from None


def _parse_official_article(article: dict) -> dict:
    arnumber = str(article.get("article_number") or "").strip()
    title = _clean_text(article.get("title") or "")
    abstract = _clean_text(article.get("abstract") or "")
    venue = _clean_text(article.get("publication_title") or "")
    year = str(article.get("publication_year") or "").strip()
    pub_date = _clean_text(article.get("publication_date") or "")
    content_type = _clean_text(article.get("content_type") or "")
    doi = str(article.get("doi") or "").strip()
    volume = str(article.get("volume") or "").strip()
    issue = str(article.get("issue") or "").strip()
    start_page = str(article.get("start_page") or "").strip()
    end_page = str(article.get("end_page") or "").strip()
    pages = _format_pages(start_page, end_page)
    issn = _clean_text(article.get("issn") or "")

    raw_authors_obj = article.get("authors")
    if isinstance(raw_authors_obj, dict):
        author_items = raw_authors_obj.get("authors") or ()
    elif isinstance(raw_authors_obj, list):
        author_items = raw_authors_obj
    else:
        author_items = ()

    authors: list[str] = []
    affiliations: list[str] = []
    for item in author_items:
        if not isinstance(item, dict):
            continue
        name = _clean_text(item.get("full_name") or item.get("preferredName") or "")
        if name:
            authors.append(name)
        aff = _clean_text(item.get("affiliation") or "")
        if aff and aff not in affiliations:
            affiliations.append(aff)

    keywords: list[str] = []
    index_terms = article.get("index_terms")
    if isinstance(index_terms, dict):
        for group_key in ("ieee_terms", "author_terms", "mesh_terms"):
            group = index_terms.get(group_key)
            if isinstance(group, dict):
                for term in group.get("terms") or ():
                    cleaned = _clean_text(term)
                    if cleaned and cleaned not in keywords:
                        keywords.append(cleaned)

    access_type = str(article.get("access_type") or "").upper()
    is_oa = access_type in ("OPEN_ACCESS", "EPHEMERA") or bool(article.get("open_access"))

    doc_url = f"https://ieeexplore.ieee.org/document/{arnumber}/" if arnumber else str(article.get("html_url") or "")
    pdf_url = f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}" if arnumber else ""

    parsed: dict = {
        "arnumber": arnumber,
        "title": title,
        "url": doc_url,
        "authors": authors,
        "affiliation": "; ".join(affiliations),
        "abstract": abstract,
        "venue": venue,
        "journal": venue,
        "year": year,
        "pubDate": pub_date,
        "content_type": content_type,
        "doi": doi,
        "volume": volume,
        "issue": issue,
        "start_page": start_page,
        "end_page": end_page,
        "pages": pages,
        "issn": issn,
        "keywords": keywords,
        "is_open_access": is_oa,
        "pdfUrl": pdf_url,
    }
    citations = article.get("citing_paper_count")
    if isinstance(citations, int):
        parsed["citations"] = citations
    return parsed


def ieee_official_search(
    query: str,
    *,
    api_key: str | None = None,
    page: int = 1,
    page_size: int = 25,
    year_from: int | None = None,
    year_to: int | None = None,
    content_type: str | None = None,
    sort_by: str | None = None,
    author: str | None = None,
    publication_title: str | None = None,
    affiliation: str | None = None,
    open_access: bool | None = None,
    timeout: float = 15.0,
) -> dict:
    """Search IEEE Xplore via the official Metadata API v1 using IEEE_API_KEY."""
    key = (api_key if api_key is not None else ieee_api_key()).strip()
    if not key:
        return {"success": False, "error": "IEEE_API_KEY not configured"}

    capped_size = min(max(int(page_size), 1), 200)
    params: dict[str, object] = {
        "start_record": (page - 1) * capped_size + 1,
        "max_records": capped_size,
    }
    if query and query.strip():
        params["querytext"] = query.strip()
    if year_from is not None:
        params["start_year"] = int(year_from)
    if year_to is not None:
        params["end_year"] = int(year_to)
    if content_type:
        ct_val = IEEE_OFFICIAL_CONTENT_TYPES.get(content_type)
        if ct_val:
            params["content_type"] = ct_val
    if isinstance(author, str) and author.strip():
        params["author"] = author.strip()
    if isinstance(publication_title, str) and publication_title.strip():
        params["publication_title"] = publication_title.strip()
    if isinstance(affiliation, str) and affiliation.strip():
        params["affiliation"] = affiliation.strip()
    if open_access is True:
        params["open_access"] = "true"
    elif open_access is False:
        params["open_access"] = "false"

    if sort_by in ("newest", "date"):
        params["sort_field"] = "publication_year"
        params["sort_order"] = "desc"
    elif sort_by == "oldest":
        params["sort_field"] = "publication_year"
        params["sort_order"] = "asc"

    try:
        data = _official_api_request(params, api_key=key, timeout=timeout)
    except urllib.error.HTTPError as error:
        return {"success": False, "error": f"HTTP {error.code}", "status": error.code}
    except (TimeoutError, socket.timeout, OSError, ValueError, RuntimeError) as error:
        return {"success": False, "error": f"Official API request failed ({type(error).__name__})"}

    total_raw = data.get("total_records", 0)
    total_str = f"{total_raw:,}" if isinstance(total_raw, int) else str(total_raw or "")

    papers = []
    for article in data.get("articles") or ():
        if not isinstance(article, dict):
            continue
        parsed = _parse_official_article(article)
        if not parsed["title"]:
            continue
        paper = {
            "title": parsed["title"],
            "arnumber": parsed["arnumber"],
            "url": parsed["url"],
            "authors": "; ".join(parsed["authors"]),
            "year": parsed["year"],
            "venue": parsed["venue"],
            "content_type": parsed["content_type"],
            "doi": parsed["doi"],
            "is_open_access": parsed["is_open_access"],
            "volume": parsed["volume"],
            "issue": parsed["issue"],
            "pages": parsed["pages"],
            "abstract": parsed["abstract"][:300],
            "pdfUrl": parsed["pdfUrl"],
        }
        if "citations" in parsed:
            paper["citations"] = parsed["citations"]
        papers.append(paper)

    return {
        "success": True,
        "total": total_str,
        "page": page,
        "page_size": capped_size,
        "papers": papers,
        "source": "official_api",
    }


def ieee_official_detail(
    url_or_id: str,
    *,
    api_key: str | None = None,
    timeout: float = 15.0,
    include_bibtex: bool = True,
) -> dict:
    """Fetch structured IEEE paper metadata via official Metadata API v1 using IEEE_API_KEY."""
    key = (api_key if api_key is not None else ieee_api_key()).strip()
    if not key:
        return {"success": False, "error": "IEEE_API_KEY not configured"}

    normalized = normalize_ieee_url(url_or_id)
    arnumber = normalized.get("arnumber")
    if not arnumber:
        return {"success": False, "error": "missing arnumber for metadata lookup"}

    try:
        data = _official_api_request(
            {"article_number": arnumber},
            api_key=key,
            timeout=timeout,
        )
    except urllib.error.HTTPError as error:
        return {"success": False, "error": f"HTTP {error.code}", "status": error.code}
    except (TimeoutError, socket.timeout, OSError, ValueError, RuntimeError) as error:
        return {"success": False, "error": f"Official API request failed ({type(error).__name__})"}

    articles = data.get("articles")
    if isinstance(articles, list):
        first = next((item for item in articles if isinstance(item, dict)), None)
    elif isinstance(data, dict) and data.get("article_number"):
        first = data
    else:
        first = None
    if not first or not _clean_text(first.get("title") or ""):
        return {"success": False, "error": "Paper not found in official API"}

    parsed = _parse_official_article(first)
    result = {
        "success": True,
        **{k: v for k, v in parsed.items() if k != "url"},
        "source": "official_api",
    }
    bibtex = ieee_api_bibtex(arnumber, timeout=min(timeout, 10.0)) if include_bibtex else ""
    result["bibtex"] = bibtex or build_ieee_bibtex(result)
    return result


def ieee_http_download_pdf(
    pdf_url: str,
    *,
    cookies: list[dict] | None = None,
    referer: str = "",
    timeout: float = 45.0,
    max_bytes: int = 104_857_600,
) -> tuple[bytes | None, str]:
    """Download an IEEE PDF over HTTP using browser cookies without opening/switching tabs."""
    if not database_url("ieee", pdf_url):
        raise ToolError("INVALID_URL", "Use an HTTPS URL belonging to IEEE Xplore (ieee.org).")
    target_host = urlsplit(pdf_url).hostname or "ieeexplore.ieee.org"
    headers = {
        "Accept": "application/pdf,*/*;q=0.8",
        "Referer": referer or "https://ieeexplore.ieee.org/",
        "User-Agent": _USER_AGENT,
    }
    cookie_header = build_cookie_header(cookies or [], target_host, "/")
    if cookie_header:
        headers["Cookie"] = cookie_header

    req = urllib.request.Request(pdf_url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_length = resp.headers.get("Content-Length")
            if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                return None, "PDF_TOO_LARGE"
            chunks = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return None, "PDF_TOO_LARGE"
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data.startswith(b"%PDF-"):
                return None, "NOT_PDF"
            return data, "OK"
    except urllib.error.HTTPError as error:
        return None, f"HTTP {error.code}"
    except (TimeoutError, socket.timeout):
        return None, "TIMEOUT"
    except Exception:
        return None, "NETWORK_ERROR"


class IeeeAdapter(BaseAdapter):
    name = "ieee"
    home_url = "https://ieeexplore.ieee.org/"

    async def search(self, query: str, **kwargs) -> dict:
        page_num = self._page_number(kwargs)
        page_size = kwargs.get("page_size", 25)
        params: dict[str, object] = {
            "newsearch": "true",
            "queryText": query,
            "pageNumber": page_num,
            "rowsPerPage": page_size,
        }
        year_from = kwargs.get("year_from")
        year_to = kwargs.get("year_to")
        if year_from is not None or year_to is not None:
            y_from = int(year_from) if year_from is not None else 1884
            y_to = int(year_to) if year_to is not None else datetime.now().year + 1
            params["ranges"] = f"{y_from}_{y_to}_Year"
        content_type = kwargs.get("content_type")
        if content_type and IEEE_CONTENT_TYPES.get(content_type):
            params["refinements"] = IEEE_CONTENT_TYPES[content_type]
        sort_by = kwargs.get("sort_by")
        if sort_by and IEEE_SORT_TYPES.get(sort_by):
            params["sortType"] = IEEE_SORT_TYPES[sort_by]

        search_url = "https://ieeexplore.ieee.org/search/searchresult.jsp?" + urlencode(params)
        await self._navigate(search_url)

        try:
            consent = self.page.locator(
                'button:has-text("Accept All"), button:has-text("Accept all"), button:has-text("全部接受")'
            ).first
            if await consent.is_visible(timeout=400):
                await consent.click()
        except Exception:
            pass

        try:
            await self.page.wait_for_function(
                """() => document.querySelector('.List-results-items .result-item')
                    || /no results|no documents|0 results/i.test(document.body?.innerText || '')""",
                timeout=20000,
            )
        except Exception:
            return {"success": False, "error": "timeout waiting for search results"}
        result = await self.page.evaluate("""
            () => {
                const items = document.querySelectorAll('.List-results-items .result-item');
                const papers = Array.from(items).slice(0, 50).map(item => {
                    const a = item.querySelector('h3 a, h2 a, [class*="title"] a');
                    const au = item.querySelector('[class*="author"]');
                    const yr = item.querySelector('[class*="year"]');
                    const ab = item.querySelector('[class*="abstract"]');
                    const desc = item.querySelector('.description');
                    const descText = (desc?.textContent || '').replace(/\\s+/g, ' ').trim();
                    const pubA = desc?.querySelector('a') || item.querySelector('.description a, [class*="publication"] a');
                    const venue = (pubA?.textContent || '').replace(/\\s+/g, ' ').trim();
                    const year = (yr?.textContent?.match(/\\d{4}/)
                        || (item.innerText || '').match(/\\bYear:\\s*(\\d{4})/));
                    const typeMatch = descText.match(/\\b(Journal|Conference Paper|Magazine|Early Access Article|Standard|Book)\\b/i);
                    const oa = /open\\s*access/i.test(item.innerText || '');
                    const url = a?.href || '';
                    const arnumber = (url.match(/document\\/(\\d+)/) || [])[1] || '';
                    return {
                        title: a?.textContent?.trim() || '',
                        arnumber,
                        url,
                        authors: (au?.textContent || '').trim().replace(/\\s+/g, ' '),
                        year: year ? (year[1] || year[0]) : '',
                        venue,
                        content_type: typeMatch ? typeMatch[1] : '',
                        doi: '',
                        is_open_access: oa,
                        abstract: (ab?.textContent || '').trim().substring(0, 300),
                        pdfUrl: arnumber ? 'https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=' + arnumber : '',
                    };
                }).filter(p => p.title);

                const body = document.body?.innerText || '';
                const totalMatch = body.match(/([\\d,]+)\\s*[Rr]esults/);
                const total = totalMatch ? totalMatch[1] : '';

                return { success: true, total, papers };
            }
        """)

        result["page"] = page_num
        result["page_size"] = page_size
        return result

    async def detail(self, url: str, **kwargs) -> dict:
        await self._navigate(url)

        # IEEE renders article content after DOMContentLoaded.
        try:
            await self.page.wait_for_function(
                "() => !!document.querySelector('.document-title')?.textContent?.trim()",
                timeout=20000,
            )
        except Exception:
            return {"success": False, "error": "timeout waiting for paper title"}

        try:
            show_more = await self.page.query_selector(
                'button.more-less-btn, button[data-testid="abstract-more"], '
                '[class*="abstract"] button, [class*="show-more"], '
                'button:has-text("Show More Metadata"), button:has-text("Show More")'
            )
            if show_more:
                await show_more.click()
                await self.page.wait_for_timeout(500)
        except Exception:
            pass

        data = await self.page.evaluate("""
            () => {
                const norm = s => (s || '').replace(/\\s+/g, ' ').trim();

                const title = norm(document.querySelector('.document-title')?.textContent);

                const authors = Array.from(
                    document.querySelectorAll('.authors-info a, .author a, [class*="author"] a')
                ).map(a => norm(a.textContent)).filter(Boolean);

                const abstractEl = document.querySelector('div.abstract-text-content')
                    || document.querySelector('.abstract-text, .article-abstract');
                let abstract = '';
                if (abstractEl) {
                    const clone = abstractEl.cloneNode(true);
                    clone.querySelectorAll('.MathJax, .MathJax_Display, script, .mjx-math, .katex-html').forEach(el => el.remove());
                    abstract = norm(clone.textContent);
                }

                const doi = norm(
                    document.querySelector('.stats-document-abstract-doi, [class*="doi"] a')?.textContent
                ).replace(/^DOI:\\s*/i, '');

                const keywords = Array.from(
                    document.querySelectorAll('.keyword a, .keywords a, [class*="keyword"] a')
                ).map(a => norm(a.textContent)).filter(Boolean);

                // 期刊/会议名
                const venue = norm(
                    document.querySelector('.publication-title a, [class*="publication-title"], .stats-document-abstract-publishedIn, [class*="stats-document"] a[href*="publication"]')?.textContent
                ).replace(/^Published in:\\s*/i, '');

                // 卷号、期号、页码
                const statsText = norm(document.querySelector('.abstract-stats, [class*="doc-abstract"]')?.textContent || '');
                const volume = (statsText.match(/[Vv]olume[:\\s]*(\\S+)/) || [])[1] || '';
                const issue = (statsText.match(/[Ii]ssue[:\\s]*(\\S+)/) || [])[1] || '';
                const pages = (statsText.match(/[Pp]ages?[:\\s]*([\\w\\-]+(?:\\s*-\\s*[\\w\\-]+)?)/) || [])[1]?.replace(/\\s+/g, '') || '';

                // ISSN
                const issn = norm(
                    document.querySelector('a[href*="issn"], [class*="issn"]')?.textContent
                );

                // 发表日期 & 年份
                const pubDate = norm(
                    document.querySelector('[class*="doc-abstract"] .u-pb-1, .published-date, [class*="date"]')?.textContent
                );
                const yearMatch = (pubDate + ' ' + statsText).match(/\\b(19|20)\\d{2}\\b/);
                const year = yearMatch ? yearMatch[0] : '';

                const pdfLink = document.querySelector('a[href*="stamp.jsp"], a[href*="pdf"], .pdf-link a');
                const pdfUrl = pdfLink?.href || '';

                return { title, authors, abstract, doi, keywords, pdfUrl, venue, journal: venue, volume, issue, pages, issn, pubDate, year };
            }
        """)

        if not data.get("title"):
            return {"success": False, "error": "Paper title not found"}
        arnumber = extract_ieee_arnumber(url) or extract_ieee_arnumber(data.get("pdfUrl", ""))
        if arnumber:
            data["arnumber"] = arnumber
        if data.get("pages") and "-" in data["pages"]:
            parts = data["pages"].split("-", 1)
            data["start_page"] = parts[0]
            data["end_page"] = parts[1]
        data["bibtex"] = build_ieee_bibtex(data)
        return {"success": True, **data}
