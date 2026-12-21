"""Check the generated Pages bundle without opening any third-party games."""

import functools
import json
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def check(browser, base, repos, featured):
    page = browser.new_page()
    requests = []
    page.context.on(
        "request", lambda request: requests.append(urlsplit(request.url).path)
    )
    page.goto(base)
    expect(page.locator("#random-button")).to_be_enabled()
    expect(page.locator("#commit-filter")).to_have_value("1000")
    expect(page.locator("#star-filter")).to_have_value("low")
    expect(page.locator(".card-repo")).to_have_text(featured[:12])
    assert not any("/data/" in url for url in requests), requests
    assert "/bootstrap.min.css" in requests
    assert (
        page.locator(".container").first.evaluate("el => getComputedStyle(el).maxWidth")
        != "none"
    )
    if len(featured) > 12:
        page.locator("#load-more").click()
        expect(page.locator(".card-repo")).to_have_text(featured[:24])
    page.locator("#catalog-query").fill("no-such-game-in-this-bundle-319270")
    expect(page.locator("#directory-state-title")).to_have_text(
        "No games found.", timeout=15000
    )
    page.locator("#catalog-query").fill(featured[0])
    expect(page.locator("#directory-count")).to_have_text(
        "Showing 1 of 1", timeout=15000
    )
    expect(page.locator(".card-repo")).to_have_text([featured[0]])
    expect(page.locator("#clear-filters")).to_be_visible()
    assert not any(url.endswith("/search.json") for url in requests)
    page.locator("#all-games").click()
    expect(page.locator("#directory-count")).to_contain_text(f"of {len(repos):,}")
    expect(page.locator(".card-repo")).to_have_text(repos[:12])
    page.locator("#default-games").click()
    expect(page.locator(".card-repo")).to_have_text(featured[:12])
    page.locator("#all-games").click()
    expect(page.locator(".card-repo")).to_have_text(repos[:12])
    page.locator("#load-more").click()
    expect(page.locator(".card-repo")).to_have_text(repos[:24])
    page.locator("#metadata-filters summary").click()
    expect(page.locator("#metadata-filter-status")).to_contain_text("Counts describe")
    assert not any(url.endswith("/search.json") for url in requests)
    page.locator("#catalog-query").fill(repos[0])
    expect(page.locator(".card-repo")).to_have_count(1, timeout=15000)
    expect(page.locator(".card-repo")).to_have_text(repos[0])
    assert "/search-worker.js" in requests, requests
    assert not any(url.endswith("/index.json") for url in requests)
    page.close()


def run(directory):
    data = directory / "data"
    manifest = json.loads((data / "manifest.json").read_text())
    repos = [
        entry["repo"] for entry in json.loads((data / manifest["indexKey"]).read_text())
    ]
    featured = [repos[i] for i in manifest["defaultIndices"]]
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(directory))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as playwright:
                for engine in (playwright.chromium, playwright.webkit):
                    browser = engine.launch()
                    try:
                        check(
                            browser,
                            f"http://127.0.0.1:{server.server_port}/",
                            repos,
                            featured,
                        )
                        print("PASS", engine.name, "Pages bundle")
                    finally:
                        browser.close()
        finally:
            server.shutdown()


if __name__ == "__main__":
    run(Path(sys.argv[1]))
