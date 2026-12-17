"""
CNKI (中国知网) database adapter — CDP mode only.

=== 为什么不用 Playwright 直接访问 CNKI？===
CNKI 的反爬系统会检测 Playwright 浏览器（无论 headless 还是有头模式），
直接跳转到滑块验证页（blockPuzzle）。验证无法自动完成。

=== 解决方案：CDP 连接用户的真实 Chrome/Edge ===
通过 CDP (Chrome DevTools Protocol) 连接用户已打开的 Chrome/Edge 浏览器：
- 用户在自己的浏览器中登录 CNKI（机构登录 → 校外访问）
- 代码通过 `playwright.chromium.connect_over_cdp("http://127.0.0.1:9222")` 连接
- 复用真实浏览器的登录状态，验证码仍需人工完成
"""

import asyncio
from datetime import datetime
import re
from .base import BaseAdapter
from ..errors import ToolError


# CNKI 搜索结果页的排序按钮 ID 映射
SORT_MAP = {
    "relevance": "FFD",    # 相关度排序
    "date": "PT",          # 发表时间
    "citations": "CF",     # 被引
    "downloads": "DFR",    # 下载
}

CNKI_DOC_TYPES: dict[str, str | None] = {
    "all": None,
    "journal": "学术期刊",
    "thesis": "学位论文",
    "doctoral": "博士",
    "master": "硕士",
    "conference": "会议",
}

CNKI_PAGE_SIZES: tuple[int, ...] = (10, 20, 50)


def build_cnki_expert_query(
    query: str,
    *,
    author: str | None = None,
    journal: str | None = None,
    year_start: str | None = None,
    year_end: str | None = None,
) -> str:
    """Build a high-recall CNKI professional search (专业检索) expression."""
    raw_query = (query or "").strip()
    parts: list[str] = []

    if raw_query:
        if re.search(r"\b(?:SU|SU%|TI|KY|AU|LY|FT|TKA|AB|AF|FI|RP)\s*%?=", raw_query, re.IGNORECASE):
            parts.append(f"({raw_query})" if (author or journal or year_start or year_end) else raw_query)
        else:
            tokens = [tok.replace("'", "").strip() for tok in raw_query.split() if tok.replace("'", "").strip()]
            if not tokens:
                tokens = [raw_query.replace("'", "")]
            parts.extend(f"SU%='{tok}'" for tok in tokens)

    if isinstance(author, str) and author.strip():
        clean_author = author.replace("'", "").strip()
        if clean_author:
            parts.append(f"AU='{clean_author}'")

    if isinstance(journal, str) and journal.strip():
        clean_journal = journal.replace("'", "").strip()
        if clean_journal:
            parts.append(f"LY='{clean_journal}'")

    if year_start or year_end:
        start = str(year_start or "1900").strip()
        end = str(year_end or datetime.now().year).strip()
        parts.append(f"YE BETWEEN ('{start}','{end}')")

    return " AND ".join(parts)


def parse_cnki_pub_info(top_tip: str, journal: str = "") -> dict[str, str]:
    """Parse CNKI kns8s .top-tip / .doc-top string into structured publication fields."""
    cleaned_journal = re.sub(r"查看该刊数据库收录来源.*$", "", journal or "").strip().rstrip(" .·。").strip()
    raw = re.sub(r"查看该刊数据库收录来源.*$", "", top_tip or "").strip()
    raw = re.sub(r"\s+", " ", raw).strip()

    year = ""
    volume = ""
    issue = ""
    pages = ""

    # Strip leading journal prefix like "国防科技大学学报 ."
    rest = raw
    if "." in rest:
        prefix, tail = rest.split(".", 1)
        if not cleaned_journal and prefix.strip():
            cleaned_journal = prefix.strip()
        rest = tail.strip()
    elif cleaned_journal and rest.startswith(cleaned_journal):
        rest = rest[len(cleaned_journal):].strip()

    # Match patterns like: "2026 ,48 (02) : 349-366" or "2025 ,(11) : 12-18" or "2026"
    m_full = re.search(
        r"\b((?:19|20)\d{2})\b(?:\s*,\s*(\d+))?(?:\s*\(\s*([^)]+?)\s*\))?(?:\s*[:：]\s*([A-Za-z0-9\-+]+))?",
        rest,
    )
    if m_full:
        year = m_full.group(1) or ""
        volume = (m_full.group(2) or "").strip()
        issue = (m_full.group(3) or "").strip()
        pages = (m_full.group(4) or "").strip()
    else:
        m_year = re.search(r"\b((?:19|20)\d{2})\b", raw)
        if m_year:
            year = m_year.group(1)

    pub_parts = []
    if year:
        vol_issue = year
        if volume and issue:
            vol_issue += f", {volume}({issue})"
        elif volume:
            vol_issue += f", {volume}"
        elif issue:
            vol_issue += f"({issue})"
        if pages:
            vol_issue += f": {pages}"
        pub_parts.append(vol_issue)
    pub_info = " ".join(pub_parts) if pub_parts else rest

    return {
        "journal": cleaned_journal,
        "pubInfo": pub_info,
        "year": year,
        "volume": volume,
        "issue": issue,
        "pages": pages,
    }


def build_cnki_gbt7714(meta: dict) -> str:
    """Build a standard GB/T 7714 citation string from CNKI metadata."""
    title = (meta.get("title") or "").strip()
    if not title:
        return ""
    raw_authors = meta.get("authors") or []
    authors = [a.strip() for a in raw_authors if isinstance(a, str) and a.strip()]
    if len(authors) > 3:
        author_str = ", ".join(authors[:3]) + ", 等"
    else:
        author_str = ", ".join(authors)

    journal = (meta.get("journal") or "").strip()
    year = (meta.get("year") or "").strip()
    volume = (meta.get("volume") or "").strip()
    issue = (meta.get("issue") or "").strip()
    pages = (meta.get("pages") or "").strip()
    doc_type = (meta.get("doc_type") or "") + (meta.get("degree") or "")

    prefix = f"{author_str}. " if author_str else ""
    if any(k in doc_type for k in ("博士", "硕士", "学位")) or meta.get("advisor"):
        loc = f": {journal}" if journal else ""
        yr = f", {year}" if year else ""
        return f"{prefix}{title}[D]{loc}{yr}."
    if "会议" in doc_type:
        venue = f"//{journal}" if journal else ""
        yr = f", {year}" if year else ""
        pg = f": {pages}" if pages else ""
        return f"{prefix}{title}[C]{venue}{yr}{pg}."

    pub = f". {journal}" if journal else ""
    if year:
        pub += f", {year}"
    if volume:
        pub += f", {volume}"
    if issue:
        pub += f"({issue})"
    if pages:
        pub += f": {pages}"
    return f"{prefix}{title}[J]{pub}."


def build_cnki_bibtex(meta: dict) -> str:
    """Build a standard BibTeX entry from CNKI metadata."""
    title = (meta.get("title") or "").strip()
    if not title:
        return ""
    raw_authors = meta.get("authors") or []
    authors = [a.strip() for a in raw_authors if isinstance(a, str) and a.strip()]
    journal = (meta.get("journal") or "").strip()
    year = (meta.get("year") or "").strip()
    volume = (meta.get("volume") or "").strip()
    issue = (meta.get("issue") or "").strip()
    pages = (meta.get("pages") or "").strip()
    doi = (meta.get("doi") or "").strip()
    doc_type = (meta.get("doc_type") or "") + (meta.get("degree") or "")

    if "博士" in doc_type:
        entry_type = "phdthesis"
        venue_key = "school"
    elif "硕士" in doc_type or "学位" in doc_type or meta.get("advisor"):
        entry_type = "mastersthesis"
        venue_key = "school"
    elif "会议" in doc_type:
        entry_type = "inproceedings"
        venue_key = "booktitle"
    else:
        entry_type = "article"
        venue_key = "journal"

    cite_key = f"cnki_{year}" if year else "cnki_paper"
    lines = [f"@{entry_type}{{{cite_key},"]
    if authors:
        lines.append(f"  author = {{{' and '.join(authors)}}},")
    lines.append(f"  title = {{{title}}},")
    if journal:
        lines.append(f"  {venue_key} = {{{journal}}},")
    if year:
        lines.append(f"  year = {{{year}}},")
    if volume:
        lines.append(f"  volume = {{{volume}}},")
    if issue:
        lines.append(f"  number = {{{issue}}},")
    if pages:
        lines.append(f"  pages = {{{pages}}},")
    if doi:
        lines.append(f"  doi = {{{doi}}},")
    lines.append("}")
    return "\n".join(lines)


class CnkiAdapter(BaseAdapter):
    name = "cnki"
    home_url = "https://kns.cnki.net/kns8s/search"
    pro_search_url = "https://kns.cnki.net/kns8s/AdvSearch?type=expert&classid=WD0FTY92&rlang=CHINESE"

    # ── 搜索 ──────────────────────────────────────────────────────

    async def search(self, query: str, **kwargs) -> dict:
        """基础关键词搜索，支持文献类型、每页条数、排序与分页。"""
        page_num = self._page_number(kwargs)
        sort = kwargs.get("sort")
        author = kwargs.get("author")
        journal = kwargs.get("journal")
        year_start = kwargs.get("year_start")
        year_end = kwargs.get("year_end")
        doc_type = kwargs.get("doc_type")
        page_size = kwargs.get("page_size")

        if author or journal or year_start or year_end:
            return await self._advanced_search(
                query, author=author, journal=journal,
                year_start=year_start, year_end=year_end,
                sort=sort, page_num=page_num,
                doc_type=doc_type, page_size=page_size,
            )

        await self._navigate(self.home_url)

        try:
            await self.page.wait_for_selector('input.search-input', timeout=20000)
        except Exception:
            if await self._check_captcha():
                return {"success": False, "error": "captcha"}
            return {"success": False, "error": "timeout — CNKI 可能显示了验证码，请在浏览器中完成后重试"}

        if await self._check_captcha():
            return {"success": False, "error": "captcha"}

        await self.page.fill('input.search-input', query)
        await self.page.click('input.search-btn')

        try:
            await self.page.wait_for_function(
                "document.body.innerText.includes('条结果') || document.body.innerText.includes('没有找到')",
                timeout=30000,
            )
        except Exception:
            return {"success": False, "error": "timeout waiting for results"}

        await asyncio.sleep(0.4)

        if await self._check_captcha():
            return {"success": False, "error": "captcha"}

        if doc_type and doc_type != "all":
            await self._apply_doc_type(doc_type)

        if page_size and page_size in CNKI_PAGE_SIZES:
            await self._apply_page_size(page_size)

        if sort and sort in SORT_MAP:
            await self._apply_sort(SORT_MAP[sort])

        if page_num > 1:
            await self._go_to_page(page_num)

        return await self._extract_results()

    async def _advanced_search(self, query, author=None, journal=None,
                               year_start=None, year_end=None, sort=None,
                               page_num=1, doc_type=None, page_size=None) -> dict:
        """专业检索 — 使用 CNKI 专业检索页面的文本查询语法。"""
        pro_query = build_cnki_expert_query(
            query,
            author=author,
            journal=journal,
            year_start=year_start,
            year_end=year_end,
        )

        await self._navigate(self.pro_search_url)

        try:
            await self.page.wait_for_selector('textarea.search-input, #expert-search-input, textarea', timeout=30000)
        except Exception:
            return {"success": False, "error": "timeout loading professional search page"}

        if await self._check_captcha():
            return {"success": False, "error": "captcha"}

        try:
            textarea = await self.page.query_selector('textarea.search-input, #expert-search-input, textarea')
            if textarea:
                await textarea.click()
                await textarea.fill(pro_query)
            else:
                return {"success": False, "error": "professional search textarea not found"}
        except Exception as e:
            return {"success": False, "error": f"failed to fill search query: {e}"}

        try:
            btn = await self.page.query_selector('input.search-btn, button.search-btn, input[value="检索"], button:has-text("检索")')
            if btn:
                await btn.click()
            else:
                await self.page.keyboard.press('Enter')
        except Exception as e:
            return {"success": False, "error": f"failed to click search: {e}"}

        try:
            await self.page.wait_for_function(
                "document.body.innerText.includes('条结果') || document.body.innerText.includes('找到') || document.body.innerText.includes('没有找到')",
                timeout=30000,
            )
        except Exception:
            return {"success": False, "error": "timeout waiting for results"}

        await asyncio.sleep(0.4)

        if await self._check_captcha():
            return {"success": False, "error": "captcha"}

        if doc_type and doc_type != "all":
            await self._apply_doc_type(doc_type)

        if page_size and page_size in CNKI_PAGE_SIZES:
            await self._apply_page_size(page_size)

        if sort and sort in SORT_MAP:
            await self._apply_sort(SORT_MAP[sort])

        if page_num > 1:
            await self._go_to_page(page_num)

        return await self._extract_results()

    async def _result_fingerprint(self) -> str:
        return await self.page.evaluate(
            """() => {
                const links = Array.from(document.querySelectorAll('.result-table-list td.name a.fz14')).map(a => a.href);
                const total = document.querySelector('.pagerTitleCell')?.innerText?.trim() || '';
                return total + '|' + links.join('\\n');
            }"""
        )

    async def _apply_doc_type(self, doc_type: str):
        """按文献类型标签筛选（学术期刊 / 学位论文 / 博士 / 硕士 / 会议）。"""
        label = CNKI_DOC_TYPES.get(doc_type)
        if not label:
            return
        try:
            before = await self._result_fingerprint()
            clicked = await self.page.evaluate(
                """target => {
                    const links = Array.from(document.querySelectorAll('a[name="classify"], .doctype-menus a'));
                    for (const a of links) {
                        const text = (a.innerText || '').replace(/\\s+/g, '');
                        if (text.startsWith(target)) {
                            a.click();
                            return true;
                        }
                    }
                    return false;
                }""",
                label,
            )
            if not clicked:
                raise ToolError("FILTER_FAILED", f"CNKI document type filter '{label}' was not found.")
            await self.page.wait_for_function(
                """before => {
                    const links = Array.from(document.querySelectorAll('.result-table-list td.name a.fz14')).map(a => a.href);
                    const total = document.querySelector('.pagerTitleCell')?.innerText?.trim() || '';
                    const empty = /没有找到|0\\s*条结果/.test(document.body?.innerText || '');
                    return empty || (total + '|' + links.join('\\n')) !== before;
                }""",
                arg=before, timeout=15000,
            )
            await asyncio.sleep(0.3)
        except ToolError:
            raise
        except Exception:
            raise ToolError("FILTER_FAILED", f"CNKI document type filtering for '{label}' did not complete.") from None

    async def _apply_page_size(self, page_size: int):
        """切换每页显示条数 (10 / 20 / 50)。"""
        try:
            before = await self._result_fingerprint()
            action = await self.page.evaluate(
                """size => {
                    const cur = document.querySelector('#perPageDiv li.cur');
                    if (cur && cur.getAttribute('data-val') === String(size)) return 'already';
                    const item = document.querySelector(`#perPageDiv li[data-val="${size}"] a, #perPageDiv li[data-val="${size}"]`);
                    if (!item) return 'missing';
                    item.click();
                    return 'clicked';
                }""",
                page_size,
            )
            if action != 'clicked':
                return
            await self.page.wait_for_function(
                """before => {
                    const links = Array.from(document.querySelectorAll('.result-table-list td.name a.fz14')).map(a => a.href);
                    const total = document.querySelector('.pagerTitleCell')?.innerText?.trim() || '';
                    return links.length > 0 && (total + '|' + links.join('\\n')) !== before;
                }""",
                arg=before, timeout=15000,
            )
            await asyncio.sleep(0.3)
        except Exception:
            pass

    async def _apply_sort(self, sort_id: str):
        """点击排序按钮并等待结果刷新（兼容新版 li#CF 与旧版 a#CF）。"""
        try:
            before = await self._result_fingerprint()
            el = await self.page.query_selector(f'#orderList li#{sort_id}, li#{sort_id}, a#{sort_id}')
            if not el:
                raise ToolError("SORT_FAILED", f"CNKI sort control #{sort_id} was not found.")
            cls = (await el.get_attribute("class")) or ""
            if "cur" in cls.split() and "ASC" not in cls.upper():
                return
            await el.click()
            try:
                await self.page.wait_for_function(
                    """([before, sid]) => {
                        const links = Array.from(document.querySelectorAll('.result-table-list td.name a.fz14')).map(a => a.href);
                        const total = document.querySelector('.pagerTitleCell')?.innerText?.trim() || '';
                        const fp = total + '|' + links.join('\\n');
                        if (fp !== before && links.length > 0) return true;
                        const active = document.querySelector(`#orderList li#${sid}.cur, li#${sid}.cur`);
                        return !!active && links.length <= 1;
                    }""",
                    arg=[before, sort_id], timeout=15000,
                )
            except Exception:
                # If total results <= 1 or top order didn't change, verify sort tab became active.
                active = await self.page.query_selector(f'#orderList li#{sort_id}.cur, li#{sort_id}.cur')
                if not active:
                    raise
            await asyncio.sleep(0.3)
        except ToolError:
            raise
        except Exception:
            raise ToolError("SORT_FAILED", "CNKI sorting did not complete; results were not reported as sorted.") from None

    async def _go_to_page(self, page_num: int):
        """跳转到指定页码（兼容旧版 input.countPageMark 与新版 a[data-curpage] / #PageNext）。"""
        try:
            before = await self.page.evaluate(
                "() => Array.from(document.querySelectorAll('.result-table-list td.name a.fz14')).map(a => a.href).join('\\n')"
            )
            page_input = await self.page.query_selector('input.countPageMark')
            if page_input:
                await page_input.fill(str(page_num))
                await page_input.press('Enter')
                await self.page.wait_for_function(
                    """before => {
                        const links = Array.from(document.querySelectorAll('.result-table-list td.name a.fz14'));
                        return links.length > 0 && links.map(a => a.href).join('\\n') !== before;
                    }""",
                    arg=before, timeout=15000,
                )
                return

            direct = await self.page.query_selector(f'a[data-curpage="{page_num}"]')
            if direct:
                await direct.click()
                await self.page.wait_for_function(
                    """before => {
                        const links = Array.from(document.querySelectorAll('.result-table-list td.name a.fz14'));
                        return links.length > 0 && links.map(a => a.href).join('\\n') !== before;
                    }""",
                    arg=before, timeout=15000,
                )
                await asyncio.sleep(0.3)
                return

            next_btn = await self.page.query_selector('#PageNext')
            if not next_btn:
                raise ToolError("PAGINATION_FAILED", "CNKI pagination control was not found.")

            for _ in range(page_num):
                direct = await self.page.query_selector(f'a[data-curpage="{page_num}"]')
                if direct:
                    cur_cls = (await direct.get_attribute("class")) or ""
                    if "cur" in cur_cls.split():
                        return
                    step_before = await self.page.evaluate(
                        "() => Array.from(document.querySelectorAll('.result-table-list td.name a.fz14')).map(a => a.href).join('\\n')"
                    )
                    await direct.click()
                    await self.page.wait_for_function(
                        """before => {
                            const links = Array.from(document.querySelectorAll('.result-table-list td.name a.fz14'));
                            return links.length > 0 && links.map(a => a.href).join('\\n') !== before;
                        }""",
                        arg=step_before, timeout=15000,
                    )
                    await asyncio.sleep(0.3)
                    return

                step_btn = await self.page.query_selector('#PageNext')
                if not step_btn:
                    raise ToolError("PAGINATION_FAILED", f"CNKI target page {page_num} is out of range.")
                step_before = await self.page.evaluate(
                    "() => Array.from(document.querySelectorAll('.result-table-list td.name a.fz14')).map(a => a.href).join('\\n')"
                )
                await step_btn.click()
                await self.page.wait_for_function(
                    """before => {
                        const links = Array.from(document.querySelectorAll('.result-table-list td.name a.fz14'));
                        return links.length > 0 && links.map(a => a.href).join('\\n') !== before;
                    }""",
                    arg=step_before, timeout=15000,
                )
                await asyncio.sleep(0.3)
        except ToolError:
            raise
        except Exception:
            raise ToolError("PAGINATION_FAILED", "CNKI did not load the requested page; previous results were not reused.") from None

    async def _extract_results(self) -> dict:
        """从搜索结果页提取论文列表。"""
        result = await self.page.evaluate("""
            () => {
                const rows = document.querySelectorAll('.result-table-list tbody tr');
                const results = Array.from(rows).map(row => {
                    const titleLink = row.querySelector('td.name a.fz14');
                    const authors = Array.from(
                        row.querySelectorAll('td.author a.KnowledgeNetLink') || []
                    ).map(a => a.innerText?.trim());
                    return {
                        title: titleLink?.innerText?.trim() || '',
                        url: titleLink?.href || '',
                        authors: authors.join('; '),
                        journal: row.querySelector('td.source a')?.innerText?.trim() || '',
                        date: row.querySelector('td.date')?.innerText?.trim() || '',
                        doc_type: row.querySelector('td.data')?.innerText?.trim() || '',
                        citations: row.querySelector('td.quote')?.innerText?.trim() || '',
                        downloads: row.querySelector('td.download')?.innerText?.trim() || '',
                    };
                }).filter(p => p.title);
                return {
                    success: true,
                    total: document.querySelector('.pagerTitleCell')?.innerText?.match(/([\\d,]+)/)?.[1] || '0',
                    page: document.querySelector('input.countPageMark')?.value
                        || document.querySelector('.countPageMark')?.innerText?.trim() || '1',
                    papers: results,
                };
            }
        """)
        return result

    # ── 详情 ──────────────────────────────────────────────────────

    async def detail(self, url: str, **kwargs) -> dict:
        """获取论文详情页完整元数据，自动展开长摘要并解析卷期页码与引用格式。"""
        await self._navigate(url)

        try:
            await self.page.wait_for_selector('.brief', timeout=15000)
        except Exception:
            pass
        await asyncio.sleep(0.4)

        if await self._check_captcha():
            return {"success": False, "error": "captcha"}

        try:
            more_btn = await self.page.query_selector('#ChDivSummaryMore')
            if more_btn and await more_btn.is_visible():
                await more_btn.click()
                await asyncio.sleep(0.3)
        except Exception:
            pass

        result = await self.page.evaluate("""
            () => {
                const brief = document.querySelector('.brief');
                if (!brief) return { success: false, error: 'Paper detail section not found' };

                const title = (brief.querySelector('h1')?.innerText?.trim() || '')
                    .replace(/\\s*附视频\\s*$/, '')
                    .replace(/\\s*网络首发\\s*$/, '');

                const authorH3s = brief.querySelectorAll('h3.author');
                const authors = [];
                if (authorH3s[0]) {
                    authorH3s[0].querySelectorAll('a').forEach(a => {
                        authors.push(a.innerText?.replace(/\\d+$/, '').trim());
                    });
                }
                const affiliations = [];
                if (authorH3s.length > 1) {
                    authorH3s[1].querySelectorAll('a').forEach(a => {
                        affiliations.push(a.innerText?.trim());
                    });
                }

                const abstract = (
                    document.querySelector('#ChDivSummary')?.innerText
                    || document.querySelector('.abstract-text')?.innerText
                    || ''
                ).trim();
                const keywordsP = document.querySelector('p.keywords');
                const keywords = keywordsP
                    ? Array.from(keywordsP.querySelectorAll('a')).map(a => a.innerText?.replace(/;$/, '').trim())
                    : [];
                const fund = document.querySelector('p.funds')?.innerText?.trim() || '';
                const classification = document.querySelector('.clc-code')?.innerText?.trim() || '';
                const journalRaw = document.querySelector('.doc-top a, .top-tip a')?.innerText?.trim() || '';
                const topTip = (
                    document.querySelector('.top-tip')?.innerText
                    || document.querySelector('.doc-top')?.innerText
                    || document.querySelector('.head-time')?.innerText
                    || ''
                ).trim();

                let doi = document.querySelector('.top-tip span a[href*="doi.org"]')?.innerText?.trim() || '';
                let onlineDate = '';
                let advisor = '';
                let degree = '';

                const rows = Array.from(document.querySelectorAll('.row, .top-space .row, li.top-space'));
                for (const row of rows) {
                    const txt = (row.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (!doi) {
                        const mDoi = txt.match(/DOI\\s*[:：]\\s*(10\\.\\d{4,9}\\/\\S+)/i);
                        if (mDoi) doi = mDoi[1].trim();
                    }
                    if (!onlineDate && txt.includes('在线公开时间')) {
                        const mDate = txt.match(/(\\d{4}-\\d{2}-\\d{2}(?:\\s+\\d{2}:\\d{2})?)/);
                        if (mDate) onlineDate = mDate[1];
                    }
                    if (!advisor && /^导师\\s*[:：]/.test(txt)) {
                        advisor = txt.replace(/^导师\\s*[:：]\\s*/, '').trim();
                    }
                    if (!degree && /^(?:学位级别|论文级别)\\s*[:：]/.test(txt)) {
                        degree = txt.replace(/^(?:学位级别|论文级别)\\s*[:：]\\s*/, '').trim();
                    }
                }

                const isOnlineFirst = !!brief.querySelector('.icon-shoufa');

                return {
                    success: true, title, authors, affiliations, abstract, keywords,
                    fund, classification, journalRaw, topTip, doi, onlineDate,
                    advisor, degree, isOnlineFirst,
                };
            }
        """)
        if not result.get("success"):
            return result

        parsed_pub = parse_cnki_pub_info(result.pop("topTip", ""), result.pop("journalRaw", ""))
        result.update(parsed_pub)
        if result.get("advisor") or result.get("degree"):
            result["doc_type"] = result.get("degree") or "学位论文"
        elif result.get("volume") or result.get("issue") or result.get("pages"):
            result["doc_type"] = "学术期刊"
        elif result.get("journal") and re.search(r"(大学|学院|研究院)$", result["journal"]):
            result["doc_type"] = "学位论文"
        else:
            result["doc_type"] = "学术期刊"

        result["citation_gbt7714"] = build_cnki_gbt7714(result)
        result["bibtex"] = build_cnki_bibtex(result)
        return result

    # ── 辅助方法 ──────────────────────────────────────────────────

    async def _check_captcha(self) -> bool:
        """检查腾讯滑块验证码是否显示。"""
        try:
            el = await self.page.query_selector('#tcaptcha_transform_dy')
            if el:
                box = await el.bounding_box()
                if box and box["y"] >= 0:
                    return True
        except Exception:
            pass
        return False
