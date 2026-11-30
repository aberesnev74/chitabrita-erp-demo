"""Снять скриншоты демо-контура через Playwright.

Запуск на хосте, когда приложение доступно на 127.0.0.1:8000:
    py -3 demo/screenshots.py
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

BASE_URL = "http://127.0.0.1:8000"
DEMO_USER = "demo"
DEMO_PASSWORD = "DemoPass123!"
IMAGES = Path(__file__).resolve().parents[1] / "images"


def main() -> int:
    IMAGES.mkdir(exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 960})

        page.goto(f"{BASE_URL}/login")
        page.screenshot(path=IMAGES / "01-login.png", full_page=True)

        page.fill('input[name="username"]', DEMO_USER)
        page.fill('input[name="password"]', DEMO_PASSWORD)
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")

        page.goto(f"{BASE_URL}/catalog")
        page.screenshot(path=IMAGES / "02-catalog.png", full_page=True)

        page.goto(f"{BASE_URL}/catalog/new")
        page.fill('input[name="name"]', "Демо-карточка с экрана")
        page.select_option('select[name="group_id"]', label="Демо-хлеб")
        page.fill('input[name="unit"]', "шт")
        page.fill('input[name="price"]', "199.00")
        page.fill('input[name="cost_price"]', "100.00")
        page.fill('input[name="measure_name"]', "шт")
        if page.locator('input[name="sellable"]').count():
            page.check('input[name="sellable"]')
        page.screenshot(path=IMAGES / "03-create.png", full_page=True)
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")
        page.screenshot(path=IMAGES / "04-card.png", full_page=True)

        cat = page.url.split("/catalog/")[1].split("/")[0]
        page.goto(f"{BASE_URL}/catalog/{cat}/price")
        page.screenshot(path=IMAGES / "05-price.png", full_page=True)

        page.goto(f"{BASE_URL}/status")
        page.screenshot(path=IMAGES / "06-status.png", full_page=True)

        browser.close()
    print("SCREENSHOTS_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
