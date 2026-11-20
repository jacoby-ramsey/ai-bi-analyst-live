"""Optional browser smoke test. Start Streamlit before running this script."""

import argparse
import json
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

parser = argparse.ArgumentParser()
parser.add_argument("--url", default="http://127.0.0.1:8501")
parser.add_argument("--output-dir", default="artifacts/browser")
args = parser.parse_args()
output = Path(args.output_dir)
output.mkdir(parents=True, exist_ok=True)

with sync_playwright() as playwright:
    browser = playwright.chromium.launch(channel="chrome", headless=True)
    page = browser.new_page(viewport={"width": 1440, "height": 1100}, device_scale_factor=1)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    response = page.goto(args.url, wait_until="networkidle")
    assert response and response.status == 200
    page.get_by_role("button", name="Load sample sales", exact=True).click()
    expect(page.get_by_text("retail_sales.csv", exact=False).first).to_be_visible()
    question = page.get_by_role("textbox", name="What would you like to know?")
    question.fill("Which five product categories generated the most revenue?")
    page.get_by_role("button", name="Generate SQL", exact=True).click()
    expect(page.get_by_text("SQL preview", exact=True)).to_be_visible()
    page.get_by_role("button", name="Run Query", exact=True).click()
    expect(page.get_by_text("KEY TAKEAWAY", exact=True)).to_be_visible()
    expect(page.get_by_text("Electronics has the highest total revenue at 109,200", exact=False)).to_be_visible()
    expect(page.locator('[data-testid="stVegaLiteChart"]')).to_be_visible()
    page.locator('[data-testid="stMain"]').evaluate("element => element.scrollTop = 0")
    page.screenshot(path=str(output / "desktop.png"))
    page.get_by_text("KEY TAKEAWAY", exact=True).scroll_into_view_if_needed()
    page.screenshot(path=str(output / "desktop-results.png"))
    assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth")

    page.locator('input[type="file"]').set_input_files({
        "name": "bad.csv", "mimeType": "text/csv", "buffer": b"category,revenue\nwrong,10,extra\n",
    })
    expect(page.get_by_text("Your previous dataset, retail_sales.csv, is still active.", exact=True)).to_be_visible()
    expect(page.get_by_text("Electronics has the highest total revenue at 109,200", exact=False)).to_be_visible()

    question.fill("How did total revenue change by month?")
    question.press("Tab")
    expect(page.get_by_role("button", name="Run Query", exact=True)).to_be_disabled()
    page.get_by_role("button", name="Generate SQL", exact=True).click()
    page.get_by_role("button", name="Run Query", exact=True).click()
    expect(page.get_by_text("Total revenue increased (82.2%)", exact=False)).to_be_visible()
    mobile = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    mobile.on("pageerror", lambda error: errors.append(str(error)))
    mobile.goto(args.url, wait_until="networkidle")
    expect(mobile.get_by_role("button", name="Load sample sales", exact=True)).to_be_visible()
    expect(mobile.locator('[data-testid="stSidebar"]')).not_to_be_visible()
    mobile.screenshot(path=str(output / "mobile.png"))
    assert not mobile.evaluate("document.documentElement.scrollWidth > window.innerWidth")
    assert not errors, errors
    browser.close()
    print(json.dumps({"status": "passed", "screenshots": str(output.resolve()), "page_errors": errors}))
