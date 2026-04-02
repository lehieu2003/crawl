import asyncio
import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup
from crawl4ai import AsyncWebCrawler, CrawlerRunConfig, CacheMode

BASE_URL = "https://savourebakery.com/san-pham/"
DOMAIN = "https://savourebakery.com"
PRODUCT_PATH_RE = re.compile(r"/san-pham/[^/]*-\d+\.html$")
LISTING_PATH_RE = re.compile(r"/(cat|page|filter|type)-\d+/?$")
CATEGORY_PATH_RE = re.compile(r"/san-pham/[^/]+/cat-\d+/?$")


# =====================
# URL UTILS
# =====================
def normalize_url(url):
    p = urlparse(url)
    path = re.sub(r"/{2,}", "/", p.path or "/")

    # Keep detail URLs as *.html without forcing a trailing slash.
    if path.endswith(".html"):
        normalized_path = path
    elif path == "/":
        normalized_path = path
    else:
        normalized_path = path.rstrip("/") + "/"

    return urlunparse((p.scheme, p.netloc, normalized_path, "", "", ""))


def is_product_url(url):
    u = normalize_url(url)
    parsed = urlparse(u)
    path = parsed.path.lower()

    if parsed.scheme not in {"http", "https"}:
        return False

    if f"{parsed.scheme}://{parsed.netloc}" != DOMAIN:
        return False

    if not path.startswith("/san-pham/"):
        return False

    if path.rstrip("/") == "/san-pham":
        return False

    if any(x in path for x in [
        "/gio-hang", "/cua-hang", "/tin-tuc", "/thanh-vien",
        "/lien-he", "/tuyen-dung"
    ]):
        return False

    if LISTING_PATH_RE.search(path):
        return False

    return bool(PRODUCT_PATH_RE.search(path))


# =====================
# FETCH
# =====================
async def fetch_html(crawler, url):
    result = await crawler.arun(
        url=url,
        config=CrawlerRunConfig(cache_mode=CacheMode.BYPASS)
    )
    return getattr(result, "html", "") or ""


# =====================
# FILTER LINKS
# =====================
def extract_filter_links(html, base_url):
    soup = BeautifulSoup(html, "html.parser")
    links = set()

    for a in soup.find_all("a", href=True):
        full = normalize_url(urljoin(base_url, a["href"]))
        path = urlparse(full).path.lower()

        if "/san-pham/" not in path:
            continue

        if "/filter-" in path or "/type-" in path:
            links.add(full)

    return list(links)


# =====================
# CATEGORY LINKS
# =====================
def extract_category_links(html, base_url):
    soup = BeautifulSoup(html, "html.parser")
    links = set()

    for a in soup.find_all("a", href=True):
        full = normalize_url(urljoin(base_url, a["href"]))
        path = urlparse(full).path.lower()

        if CATEGORY_PATH_RE.search(path):
            links.add(full)

    return list(links)


# =====================
# PRODUCT LINKS
# =====================
def extract_product_links(html, base_url):
    soup = BeautifulSoup(html, "html.parser")
    links = set()

    for a in soup.find_all("a", href=True):
        href = a["href"]
        full = normalize_url(urljoin(base_url, href))

        if is_product_url(full):
            links.add(full)

    return list(links)


# =====================
# DESCRIPTION CLEAN
# =====================
def clean_text(text):
    return re.sub(r"\s+", " ", text).strip()


def is_bad_text(text):
    bad = [
        "Hotline", "Nguyễn Gia Trí", "sale@", "Đăng Ký",
        "Danh mục sản phẩm", "Thông Tin Thêm", "Chính sách",
        "Theo dõi chúng tôi"
    ]
    return any(x.lower() in text.lower() for x in bad)


def extract_description(soup):
    desc_chunks = []

    short_desc = soup.select_one(".product-single__short-desc")
    if short_desc:
        txt = clean_text(short_desc.get_text(" ", strip=True))
        if txt and txt.lower() not in {"updating"}:
            desc_chunks.append(txt)

    og_desc = soup.find("meta", attrs={"property": "og:description"})
    if og_desc and og_desc.get("content"):
        txt = clean_text(og_desc["content"])
        if txt and txt.lower() not in {"updating"}:
            desc_chunks.append(txt)

    return " | ".join(dict.fromkeys(desc_chunks)) if desc_chunks else None


def extract_category(soup):
    breadcrumb = soup.select_one("div.breadcrumb")
    if not breadcrumb:
        return None

    anchors = breadcrumb.find_all("a")
    texts = [clean_text(a.get_text(" ", strip=True)) for a in anchors]
    texts = [t for t in texts if t and t not in {"Trang Chủ", "Sản Phẩm"}]
    return texts[-1] if texts else None


# =====================
# IMAGE CLEAN
# =====================
def extract_images(soup, url):
    imgs = []

    # Prefer high-res detail gallery images.
    for a in soup.select(".product-single__media a[data-fancybox][href]"):
        imgs.append(urljoin(url, a["href"]))

    if not imgs:
        for img in soup.select(".product-single__media img[src]"):
            imgs.append(urljoin(url, img["src"]))

    return list(dict.fromkeys(imgs))[:8]


# =====================
# PARSE PRODUCT
# =====================
def parse_product(html, url):
    soup = BeautifulSoup(html, "html.parser")

    name = soup.find("h1")
    name = clean_text(name.text) if name else None

    price_match = re.search(
        r"Giá bán:\s*([0-9]{1,3}(?:\.[0-9]{3})+\s*VNĐ)",
        soup.get_text(" ", strip=True),
        flags=re.IGNORECASE,
    )
    price = clean_text(price_match.group(1)) if price_match else None

    if not price_match:
        price_node = soup.select_one("#sevenCartDataProPriceShow, .current-price")
        price_text = clean_text(price_node.get_text(" ", strip=True)) if price_node else ""
        price_match = re.search(r"[0-9]{1,3}(?:\.[0-9]{3})+\s*VNĐ", price_text)
        price = clean_text(price_match.group(0)) if price_match else None

    return {
        "url": url,
        "name": name,
        "category": extract_category(soup),
        "price": price,
        "description": extract_description(soup),
        "images": extract_images(soup, url)
    }


# =====================
# CRAWL FILTER
# =====================
async def crawl_filter(crawler, filter_url):
    all_links = set()
    page = 1

    while True:
        url = filter_url if page == 1 else f"{filter_url}page-{page}/"

        html = await fetch_html(crawler, url)
        if not html:
            break

        links = extract_product_links(html, url)

        before = len(all_links)
        all_links.update(links)

        if len(all_links) == before:
            break

        print(f"{url} -> {len(links)} items")

        page += 1

    return list(all_links)


def slugify(text):
    if not text:
        return "uncategorized"
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return text or "uncategorized"


# =====================
# MAIN
# =====================
async def main():
    async with AsyncWebCrawler() as crawler:
        html = await fetch_html(crawler, BASE_URL)
        category_links = sorted(extract_category_links(html, BASE_URL))
        print("Categories:", len(category_links))

        all_filters = set()
        all_products = set()

        # crawl each category page and collect related listing links
        for category_url in category_links:
            print("Category:", category_url)

            category_html = await fetch_html(crawler, category_url)
            all_filters.update(extract_filter_links(category_html, category_url))

            category_products = await crawl_filter(crawler, category_url)
            all_products.update(category_products)

        # crawl filters
        filter_links = sorted(all_filters)
        print("Filters:", len(filter_links))
        for f in filter_links:
            print("Filter:", f)
            products = await crawl_filter(crawler, f)
            all_products.update(products)

        product_urls = sorted(all_products)
        print("Total unique products:", len(product_urls))

        with open("product_urls.json", "w", encoding="utf-8") as f:
            json.dump(product_urls, f, ensure_ascii=False, indent=2)

        # crawl detail
        results = []
        for i, url in enumerate(product_urls):
            try:
                html = await fetch_html(crawler, url)
                item = parse_product(html, url)
                results.append(item)

                print(f"[{i}] OK:", item["name"])
            except Exception as e:
                print("FAIL:", url, e)

        with open("product_details.json", "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)

        # grouped output by category
        by_category = {}
        for item in results:
            category = item.get("category") or "Uncategorized"
            by_category.setdefault(category, []).append(item)

        output_dir = Path("category_exports")
        output_dir.mkdir(parents=True, exist_ok=True)

        for category, items in sorted(by_category.items(), key=lambda x: x[0]):
            slug = slugify(category)
            details_path = output_dir / f"{slug}_details.json"
            urls_path = output_dir / f"{slug}_urls.json"

            with open(details_path, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False, indent=2)

            with open(urls_path, "w", encoding="utf-8") as f:
                json.dump(sorted(i["url"] for i in items), f, ensure_ascii=False, indent=2)

        print("Category groups:", len(by_category))

        # Keep old output name for backward compatibility
        with open("savoure_full.json", "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    asyncio.run(main())
