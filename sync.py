import os
import sys
import time
import csv
import html
import requests
import logging
import apprise
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from seleniumbase import Driver
from selenium.webdriver.common.by import By

# --- Logging Configuration ---
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

# Load configuration from .env file
load_dotenv()

NIGHTSCOUT_URL = os.getenv("NIGHTSCOUT_URL", "").rstrip("/")
NIGHTSCOUT_TOKEN = os.getenv("NIGHTSCOUT_API_TOKEN")
PAST_DAYS = int(os.getenv("PAST_DAYS", 30))
GENERATED_BY = os.getenv("GENERATOR_NAME", "Unknown")
SERIAL_NUMBER = os.getenv("LIBRE_SERIAL_NUMBER", "00000000-0000-0000-0000-000000000000")

GLOOKO_EMAIL = os.getenv("GLOOKO_EMAIL")
GLOOKO_PASSWORD = os.getenv("GLOOKO_PASSWORD")
HEADLESS = os.getenv("HEADLESS_BROWSER", "True").lower() == "true"
APPRISE_URL = os.getenv("APPRISE_URL")
UPTIME_KUMA_URL = os.getenv("UPTIME_KUMA_URL")

OUTPUT_FILE = "nightscout_history.csv"
DEBUG_DIR = os.getenv("DEBUG_DIR", "debug")

def send_notification(title, body):
    """Sends a notification if APPRISE_URL is configured."""
    if not APPRISE_URL:
        return

    # Escape HTML so targets like Telegram (which parse HTML entities)
    # don't choke on tags coming from Selenium error messages, e.g. <button ...>
    safe_title = html.escape(title)
    safe_body = html.escape(body)

    try:
        apobj = apprise.Apprise()
        apobj.add(APPRISE_URL)
        apobj.notify(title=safe_title, body=safe_body)
        logger.info("Sent failure notification via Apprise.")
    except Exception as e:
        logger.error(f"Failed to send Apprise notification: {e}")

def dismiss_cookie_banner(driver, timeout=10):
    """Dismisses the OneTrust cookie-consent banner if present.

    The banner's dark overlay (onetrust-pc-dark-filter) can appear at any
    point and intercepts element clicks, so we try to reject/close it
    defensively before interacting with the page.
    """
    for selector in (
        "#onetrust-reject-all-handler",
        "#onetrust-accept-btn-handler",
        ".onetrust-close-btn-handler",
    ):
        try:
            driver.click(selector, timeout=timeout)
            time.sleep(1)
            logger.info("Dismissed cookie consent banner.")
            return True
        except Exception:
            continue
    return False

_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_LOWER = "abcdefghijklmnopqrstuvwxyz"

def _xpath_text_contains(text, node="normalize-space(.)"):
    """Case-insensitive XPath 'contains' on an element's text (or another node, e.g. @aria-label)."""
    return f"contains(translate({node}, '{_UPPER}', '{_LOWER}'), '{text.lower()}')"

# Tried in order. Since Dec 2026 Glooko shows an icon-only button with
# aria-label="Upload Abbott CSV"; older versions had the visible text
# "Upload LibreView Data". Looser fallbacks cover further renames.
UPLOAD_BUTTON_SELECTORS = [
    f"//button[{_xpath_text_contains('upload abbott csv', '@aria-label')}]",
    f"//button[{_xpath_text_contains('Upload LibreView Data')}]",
    f"//*[self::button or self::a or @role='button'][{_xpath_text_contains('abbott', '@aria-label')} or {_xpath_text_contains('libreview', '@aria-label')}]",
    f"//*[self::button or self::a or @role='button'][{_xpath_text_contains('libreview')}]",
]

def wait_for_login(driver, timeout=30):
    """Waits until we've left the sign-in page; raises with Glooko's error text if not."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if "/users/sign_in" not in driver.get_current_url():
            return
        time.sleep(1)

    message = ""
    for selector in (".alert", ".flash", "[role='alert']", ".error", ".notice"):
        try:
            if driver.is_element_visible(selector):
                message = driver.get_text(selector).strip()
                if message:
                    break
        except Exception:
            continue
    raise RuntimeError(
        "Login did not complete: still on the sign-in page after "
        f"{timeout}s. Glooko said: {repr(message) if message else '(no error message shown)'}. "
        "Check GLOOKO_EMAIL/GLOOKO_PASSWORD, or run with HEADLESS_BROWSER=False "
        "to check for a captcha or verification step."
    )

def find_upload_button(driver, timeout=30):
    """Returns the XPath of the first visible LibreView upload button."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for selector in UPLOAD_BUTTON_SELECTORS:
            if driver.is_element_visible(selector, by="xpath"):
                return selector
        time.sleep(1)
    raise RuntimeError(
        f"LibreView upload button not found after {timeout}s on "
        f"{driver.get_current_url()} (page title: {driver.get_title()!r})."
    )

def save_debug_info(driver):
    """Saves a screenshot and page HTML to DEBUG_DIR and returns a short summary.

    The files can contain personal health data, so they stay local and are
    never sent in notifications. Only the URL, title and button labels are
    included in the returned summary.
    """
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        screenshot = os.path.join(DEBUG_DIR, f"glooko-{stamp}.png")
        page_html = os.path.join(DEBUG_DIR, f"glooko-{stamp}.html")
        driver.save_screenshot(screenshot)
        with open(page_html, "w", encoding="utf-8") as f:
            f.write(driver.get_page_source())

        labels = []
        for el in driver.find_elements(By.XPATH, "//button | //a[@role='button']"):
            try:
                text = " ".join((el.text or el.get_attribute("aria-label") or "").split())
                if text and el.is_displayed() and text not in labels:
                    labels.append(text[:40])
            except Exception:
                continue

        summary = (
            f"URL: {driver.get_current_url()}\n"
            f"Title: {driver.get_title()}\n"
            f"Visible buttons: {', '.join(labels[:20]) or '(none)'}"
        )
        logger.error(f"Debug info saved to {screenshot} and {page_html}\n{summary}")
        return summary
    except Exception as debug_error:
        logger.warning(f"Could not save debug info: {debug_error}")
        return ""

def check_nightscout_units():
    logger.info(f"Checking Nightscout configuration at {NIGHTSCOUT_URL}...")
    try:
        response = requests.get(f"{NIGHTSCOUT_URL}/api/v1/status.json", params={"token": NIGHTSCOUT_TOKEN})
        response.raise_for_status()
        units = response.json().get("settings", {}).get("units", "")
        
        # if "mmol" not in units.lower():
        #     logger.error(f"Nightscout is configured to use '{units}', not 'mmol/L'. Currently only mmol/L is supported.")
        #     sys.exit(1)
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to fetch status from Nightscout. Error: {e}")
        send_notification("GlookoScout Error", f"Failed to fetch status from Nightscout: {e}")
        sys.exit(1)

def fetch_nightscout_data():
    logger.info(f"Fetching glucose records for the past {PAST_DAYS} days...")
    
    start_date = datetime.now(timezone.utc) - timedelta(days=PAST_DAYS)
    start_timestamp_ms = int(start_date.timestamp() * 1000)
    
    params = {
        "token": NIGHTSCOUT_TOKEN,
        "find[date][$gte]": start_timestamp_ms,
        "count": 100000 
    }
    
    response = requests.get(f"{NIGHTSCOUT_URL}/api/v1/entries.json", params=params)
    if response.status_code != 200:
        logger.error(f"Failed to fetch data. HTTP {response.status_code}")
        send_notification("GlookoScout Error", f"Failed to fetch Nightscout data. HTTP {response.status_code}")
        sys.exit(1)
        
    data = response.json()
    if not data:
        logger.warning("No data found in Nightscout for the specified timeframe.")
        send_notification("GlookoScout Error", "No data found in Nightscout for the specified timeframe.")
        sys.exit(1)

    # Sanity check: a healthy CGM polling every few minutes should yield
    # hundreds/thousands of records over PAST_DAYS. A tiny result set means
    # something is wrong (partial Nightscout DB, wrong query, etc.) and the
    # generated CSV would silently wipe out recent history in Glooko.
    MIN_RECORDS = 100
    if len(data) < MIN_RECORDS:
        logger.error(
            f"Fetched only {len(data)} records for the past {PAST_DAYS} days "
            f"(minimum expected: {MIN_RECORDS}). Aborting to avoid uploading bad data."
        )
        send_notification(
            "GlookoScout Error",
            f"Fetched only {len(data)} records for the past {PAST_DAYS} days "
            f"(minimum expected: {MIN_RECORDS}). Aborting upload."
        )
        sys.exit(1)

    data.sort(key=lambda x: x.get("date", 0))
    generated_on = datetime.now(timezone.utc).strftime("%d-%m-%Y %H:%M UTC")

    col_headers = [
        "Device", "Serial Number", "Device Timestamp", "Record Type", 
        "Historic Glucose mmol/L", "Scan Glucose mmol/L", "Non-numeric Rapid-Acting Insulin", 
        "Rapid-Acting Insulin (units)", "Non-numeric Food", "Carbohydrates (grams)", 
        "Carbohydrates (servings)", "Non-numeric Long-Acting Insulin", 
        "Long-Acting Insulin Value (units)", "Notes", "Strip Glucose mmol/L", 
        "Ketone mmol/L", "Meal Insulin (units)", "Correction Insulin (units)", 
        "User Change Insulin (units)"
    ]

    with open(OUTPUT_FILE, mode='w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f, delimiter=',') 
        writer.writerow(["Glucose Data", "Generated on", generated_on, "Generated by", GENERATED_BY])
        writer.writerow(col_headers)

        for entry in data:
            if entry.get("type") != "sgv" or not entry.get("date") or not entry.get("sgv"):
                continue 
            
            dt = datetime.fromtimestamp(entry.get("date") / 1000.0)
            timestamp_str = dt.strftime("%d-%m-%Y %H:%M") 
            sgv_mmol = round(entry.get("sgv") / 18.0182, 1)

            device = entry.get("device", "FreeStyle LibreLink")
            if not device or device.lower() == "unknown":
                device = "FreeStyle LibreLink"
            
            row = [
                device, SERIAL_NUMBER, timestamp_str, "0", str(sgv_mmol), 
                "", "", "", "", "", "", "", "", "", "", "", "", "", "" 
            ]
            writer.writerow(row)
            
    logger.info(f"Successfully wrote {len(data)} records to {OUTPUT_FILE}")

def upload_to_glooko():
    absolute_file_path = os.path.abspath(OUTPUT_FILE)
    logger.info("Launching stealth browser for Glooko upload...")
    
    driver = Driver(uc=True, headless=HEADLESS) 
    
    try:
        driver.get("https://my.glooko.com/users/sign_in")
        time.sleep(3)

        dismiss_cookie_banner(driver)

        logger.info("Logging in...")
        driver.type("#user_email", GLOOKO_EMAIL)
        driver.type("#user_password", GLOOKO_PASSWORD)
        driver.click("#sign-in-button")

        wait_for_login(driver)

        # Glooko's frontend uses hashed CSS-module class names (e.g.
        # AbbottCSVButton_abbottCsvUpload) that change on deploys, so match
        # the button by its visible text instead (case-insensitive, button or link).
        upload_button_selector = find_upload_button(driver)
        logger.info("Login successful. Initiating LibreView Upload...")

        # The OneTrust banner can (re)appear after login and its dark overlay
        # intercepts clicks on the upload button. Dismiss it and retry the
        # click a few times before giving up.
        upload_clicked = False
        for attempt in range(3):
            dismiss_cookie_banner(driver, timeout=3)
            try:
                driver.click(upload_button_selector, by="xpath", timeout=5)
                upload_clicked = True
                break
            except Exception as e:
                logger.warning(f"Upload button click attempt {attempt + 1} failed: {e}")
                time.sleep(3)
        if not upload_clicked:
            raise RuntimeError("Could not click the LibreView upload button; cookie banner kept intercepting clicks.")

        driver.wait_for_element_visible('[data-testid="button-file-uploader-upload"]', timeout=5)
        
        file_input = driver.find_element(By.CSS_SELECTOR, "input[type='file']")
        file_input.send_keys(absolute_file_path)

        driver.wait_for_element_visible('[data-testid="button-file-uploader-confirm"]', timeout=5)
        driver.click('[data-testid="button-file-uploader-confirm"]')

        logger.info("Waiting for upload to process...")
        driver.wait_for_element_visible(
            '[data-testid="dialog-file-uploader-success"], [data-testid="dialog-file-uploader-failed"]', 
            timeout=60
        )

        if driver.is_element_visible('[data-testid="dialog-file-uploader-success"]'):
            logger.info("UPLOAD SUCCESSFUL!")
            if UPTIME_KUMA_URL:
                try:
                    requests.get(UPTIME_KUMA_URL, timeout=10)
                    logger.info("Successfully pinged Uptime Kuma.")
                except Exception as e:
                    logger.error(f"Failed to ping Uptime Kuma: {e}")
            driver.click('[data-testid="button-file-uploader-success-done"]')
            time.sleep(2)
        elif driver.is_element_visible('[data-testid="dialog-file-uploader-failed"]'):
            logger.error("UPLOAD FAILED: Glooko rejected the file.")
            send_notification("GlookoScout Upload Failed", "Glooko rejected the uploaded CSV file.")
            driver.click('[data-testid="button-file-uploader-failed-upload-error-close"]')
            time.sleep(2)

    except Exception as e:
        logger.error(f"An error occurred during upload: {e}")
        context = save_debug_info(driver)
        if context:
            e = f"{e}\n\n{context}"
        send_notification("GlookoScout Upload Error", f"An exception occurred during browser automation, if this persists, open a github issue:\n{e}")
    finally:
        try:
            driver.quit()
        except:
            pass
        try:
            if os.path.exists(absolute_file_path):
                os.remove(absolute_file_path)
                logger.info(f"Cleaned up: Deleted {OUTPUT_FILE}")
        except OSError as e:
            logger.warning(f"Could not delete {OUTPUT_FILE}. Error: {e}")

def main():
    if not NIGHTSCOUT_URL or not GLOOKO_EMAIL:
        logger.error("Missing required environment variables. Please check your .env file.")
        sys.exit(1)
        
    check_nightscout_units()
    fetch_nightscout_data()
    upload_to_glooko()

if __name__ == "__main__":
    main()