# ============================
# Configuration for Account Automation
# ============================

from typing import Dict, Any, List
import copy
import os
import gspread
from google.oauth2.service_account import Credentials

# ============================
# DIRECTORY CONFIGURATION
# ============================
# Base project directory. Defaults to the folder this file lives in, so the
# project works out-of-the-box wherever it's placed on a new machine.
# Override with the PROJECT_ROOT environment variable if logs/reports should
# be written elsewhere (e.g. a shared drive).
PROJECT_ROOT = os.environ.get("PROJECT_ROOT", os.path.dirname(os.path.abspath(__file__)))

# Where all bot/workflow logs are written. Override with the LOGS_DIR
# environment variable to use a different location.
LOGS_DIR = os.environ.get("LOGS_DIR", os.path.join(PROJECT_ROOT, "Logs"))
CLOSING_LOGS_DIR = os.path.join(LOGS_DIR, "Closing")

# ============================
# DUAL SYSTEM CONFIGURATION
# ============================

# System configurations for both 4896 and FinBook
# NOTE: Fill in your own account credentials below before running.
#   - username / password: the login for each backoffice system
#   - otp_url: the Google Authenticator export URL (otpauth:// or otpauth-migration://)
#             for the account's 2FA; leave as None if the system does not use OTP
SYSTEMS_CONFIG = {
    "4896": {
        "base_url": "REPLACE_WITH_4896_BASE_URL",
        "login_endpoint": "/api/login",
        "username": "REPLACE_WITH_USERNAME",
        "password": "REPLACE_WITH_PASSWORD",
        "otp_url": "REPLACE_WITH_OTP_URL",
        "twofa_code": None,
        "requires_otp": True,
        "requires_captcha": True
    },

    "finbook": {
        "base_url": "REPLACE_WITH_FINBOOK_BASE_URL",
        "login_endpoint": "/api/login",
        "username": "REPLACE_WITH_USERNAME",
        "password": "REPLACE_WITH_PASSWORD",
        "otp_url": None,
        "twofa_code": None,
        "requires_otp": False,
        "requires_captcha": True
    }
}

# Bot Account Configurations (one account per bot to prevent login conflicts)
# Add one entry per bot worker. Each bot logs in with its own account to avoid
# concurrent-login conflicts. Fill in your own username/password/otp_url.
# Uncomment/duplicate the template blocks below to enable more bots.
BOT_ACCOUNTS = {
    "bot_1": {
        "username": "REPLACE_WITH_USERNAME",
        "password": "REPLACE_WITH_PASSWORD",
        "otp_url": "REPLACE_WITH_OTP_URL",
        "system": "4896"
    },
    "bot_5": {
        "username": "REPLACE_WITH_USERNAME",
        "password": "REPLACE_WITH_PASSWORD",
        "otp_url": "REPLACE_WITH_OTP_URL",
        "system": "4896"
    },
    # "bot_2": {
    #     "username": "REPLACE_WITH_USERNAME",
    #     "password": "REPLACE_WITH_PASSWORD",
    #     "otp_url": "REPLACE_WITH_OTP_URL",
    #     "system": "4896"
    # },
    # "bot_3": {
    #     "username": "REPLACE_WITH_USERNAME",
    #     "password": "REPLACE_WITH_PASSWORD",
    #     "otp_url": "REPLACE_WITH_OTP_URL",
    #     "system": "4896"
    # },
    # "bot_4": {
    #     "username": "REPLACE_WITH_USERNAME",
    #     "password": "REPLACE_WITH_PASSWORD",
    #     "otp_url": "REPLACE_WITH_OTP_URL",
    #     "system": "4896"
    # },
}

# Bot Service Account Assignments (distribute available accounts among bots)
BOT_SERVICE_ACCOUNTS = {
    "bot_1": [0, 1, 2, 3, 4, 5, 6, 7, 8],         # Accounts 1-3
    # "bot_2": [3, 4, 5],         # Accounts 4-6
    # "bot_3": [6, 7, 8],         # Accounts 7-9
    # "bot_4": [9, 10, 11],       # Accounts 10-12
    "bot_5": [9, 10, 11,12, 13, 14],      # Accounts 13-15
}

# System-specific branch mappings (populated dynamically from Master Sheet)
SYSTEM_BRANCH_MAPPINGS = {
    "4896": {},
    "finbook": {}
}

# Legacy configuration (for backward compatibility)
BASE_URL = SYSTEMS_CONFIG["4896"]["base_url"]
TWOFA_CODE = SYSTEMS_CONFIG["4896"]["twofa_code"]

# Authentication Mode: "cookie", "credential", or "auto"
AUTH_MODE = "auto"

# Base headers template
BASE_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "en-US,en;q=0.9",
    "content-type": "application/json",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/138.0.0.0 Safari/537.36"
    ),
}

# Legacy headers for backward compatibility
HEADERS = {
    **BASE_HEADERS,
    "origin": BASE_URL,
    "referer": f"{BASE_URL}/",
}

def get_headers_for_system(system_name: str) -> dict:
    """Get headers for a specific system"""
    system_config = get_system_config(system_name=system_name)
    base_url = system_config["base_url"]
    
    return {
        **BASE_HEADERS,
        "origin": base_url,
        "referer": f"{base_url}/",
    }

# Request Settings
REQUEST_TIMEOUT = 120.0
FOLLOW_REDIRECTS = True
DISABLE_HTTP2 = True

# Output
REPORTS_DIR = "reports"
PAYMENT_LISTING_BASE_DIR = "reports/Payment Listing"

# Export Settings
DEFAULT_BRANCH_ID = "1"

# Session Management
SESSION_REFRESH_TIMEOUT = 30


# Google Sheets Configuration - Multiple Service Accounts for Quota Management
# Provide the file paths to your own Google service-account JSON key files.
# The manager rotates across these accounts to avoid hitting Google API quotas,
# so add as many as you need (the first is used as primary, the rest as backups).
GOOGLE_SERVICE_ACCOUNTS = [
    r"REPLACE_WITH_PATH_TO_SERVICE_ACCOUNT_JSON_1",   # Primary account
    # r"REPLACE_WITH_PATH_TO_SERVICE_ACCOUNT_JSON_2", # Backup account 1
    # r"REPLACE_WITH_PATH_TO_SERVICE_ACCOUNT_JSON_3", # Backup account 2
    # Add more service-account JSON paths here as needed for quota failover.
]

# Legacy support
GOOGLE_SERVICE_ACCOUNT_FILE = GOOGLE_SERVICE_ACCOUNTS[0]

# ID of the master config / checklist Google Sheet (from its URL:
# https://docs.google.com/spreadsheets/d/<THIS_IS_THE_ID>/edit)
MASTER_CONFIG_SHEET_ID = "REPLACE_WITH_MASTER_CONFIG_SHEET_ID"

# Closing Workflow Configuration
CLOSING_SHEET_ID = "REPLACE_WITH_CLOSING_SHEET_ID"
CLOSING_BOT_ACCOUNT = {
    "username": "REPLACE_WITH_USERNAME",
    "password": "REPLACE_WITH_PASSWORD",
    "otp_url": "REPLACE_WITH_OTP_URL",
    "system": "4896"
}
CLOSING_SERVICE_ACCOUNTS = [
    r"REPLACE_WITH_PATH_TO_SERVICE_ACCOUNT_JSON_1",
    # r"REPLACE_WITH_PATH_TO_SERVICE_ACCOUNT_JSON_2",
    # r"REPLACE_WITH_PATH_TO_SERVICE_ACCOUNT_JSON_3",
]

BRAND_TO_SHEET_MAP = {}

BRAND_TO_BRANCH_MAP = {}

BRAND_TO_FULL_MAP = {}

BRAND_TO_CURRENCY_MAP = {}

BRAND_TO_TIMEZONE_MAP = {}

BRAND_TO_SYSTEM_MAP = {}

BRAND_TO_CURRENCY_ID_MAP = {}

BRAND_MAPPINGS_CACHE = {}
CURRENT_BRAND_MAPPING_SHEET = None

# Report Download Retry Configuration
REPORT_DOWNLOAD_MAX_RETRIES = 3
REPORT_DOWNLOAD_RETRY_DELAY = 30  # seconds between retries

# Download Semaphore Configuration
DOWNLOAD_SEMAPHORE_LIMIT = 3  # Limit concurrent downloads for anti-detection

# Telegram Bot Configuration
# Create a bot via @BotFather to get the token, and use your own chat/topic IDs.
TELEGRAM_BOT_TOKEN = "REPLACE_WITH_TELEGRAM_BOT_TOKEN"
TELEGRAM_CHAT_ID = "REPLACE_WITH_TELEGRAM_CHAT_ID"
TELEGRAM_TOPIC_ID = "REPLACE_WITH_TELEGRAM_TOPIC_ID"
TELEGRAM_NOTIFICATIONS_ENABLED = True

# Master Sheet Column Positions (0-indexed)
DAILY_REPORT_CHECKLIST_COL_START = 18    # Column S
RECORDS_CHECKLIST_COL_START = 50         # Column AY
EXPENSES_REPORT_CHECKLIST_COL_START = 82 # Column CE (Team Expenses)
EXPENSES_RECORDS_CHECKLIST_COL_START = 114  # Column DK (Team Records)
EXPENSES_REPORT_USD_CHECKLIST_COL_START = 146  # Column EQ (HQ USD Expenses)
EXPENSES_RECORDS_USD_CHECKLIST_COL_START = 178  # Column FW (HQ USD Records)

# =========================
# Dynamic Configuration Loading Functions
# =========================

import logging
from datetime import datetime

logger = logging.getLogger(__name__)

# Month abbreviation mapping
MONTH_ABBREV = {
    1: "JAN", 2: "FEB", 3: "MAR", 4: "APR", 5: "MAY", 6: "JUN",
    7: "JUL", 8: "AUG", 9: "SEP", 10: "OCT", 11: "NOV", 12: "DEC"
}

def get_master_sheet_name():
    """Generate master sheet name based on current month and year."""
    today = datetime.now()
    month_abbrev = MONTH_ABBREV[today.month]  # e.g., "SEP" for September
    year_short = str(today.year)[-2:]  # e.g., "25" for 2025
    return f"{month_abbrev} {year_short}"  # e.g., "SEP 25"

def get_previous_month_sheet_name():
    """Generate master sheet name for the previous month."""
    today = datetime.now()
    # Calculate previous month
    if today.month == 1:
        prev_month = 12
        prev_year = today.year - 1
    else:
        prev_month = today.month - 1
        prev_year = today.year
    
    month_abbrev = MONTH_ABBREV[prev_month]  # e.g., "AUG" for August
    year_short = str(prev_year)[-2:]  # e.g., "25" for 2025
    return f"{month_abbrev} {year_short}"  # e.g., "AUG 25"

def get_master_sheet_names():
    """Get both current and previous month sheet names."""
    current_sheet = get_master_sheet_name()
    previous_sheet = get_previous_month_sheet_name()
    return [current_sheet, previous_sheet]

def get_available_master_sheet_name(spreadsheet):
    """Find and return the first available master sheet (current or previous month)."""
    sheet_names = get_master_sheet_names()
    
    for sheet_name in sheet_names:
        try:
            spreadsheet.worksheet(sheet_name)
            return sheet_name
        except gspread.exceptions.WorksheetNotFound:
            continue
    
    return None

def get_system_for_brand(brand_name: str) -> str:
    """Get the system name (4896 or finbook) for a given brand."""
    return BRAND_TO_SYSTEM_MAP.get(brand_name, "4896")

def get_brand_timezone(brand_name: str) -> str:
    """Get the timezone for a given brand."""
    return BRAND_TO_TIMEZONE_MAP.get(brand_name, "")

def get_currency_id_for_brand(brand_name: str) -> int:
    """Get the currency ID for a given brand."""
    return BRAND_TO_CURRENCY_ID_MAP.get(brand_name)

def get_system_config(brand_name: str = None, system_name: str = None) -> Dict[str, Any]:
    """Get system configuration for a brand or system name."""
    if system_name:
        return SYSTEMS_CONFIG.get(system_name, SYSTEMS_CONFIG["4896"])
    elif brand_name:
        system_name = get_system_for_brand(brand_name)
        return SYSTEMS_CONFIG.get(system_name, SYSTEMS_CONFIG["4896"])
    else:
        return SYSTEMS_CONFIG["4896"]  # Default to 4896

def get_bot_account(bot_number: int) -> Dict[str, Any]:
    """Get account configuration for specific bot"""
    bot_key = f"bot_{bot_number}"
    if bot_key in BOT_ACCOUNTS:
        account = BOT_ACCOUNTS[bot_key].copy()
        # Merge with system config to get base_url, login_endpoint, etc.
        system_config = SYSTEMS_CONFIG.get(account["system"], SYSTEMS_CONFIG["4896"])
        account["base_url"] = system_config["base_url"]
        account["login_endpoint"] = system_config["login_endpoint"]
        account["requires_otp"] = system_config["requires_otp"]
        account["requires_captcha"] = system_config["requires_captcha"]
        return account
    else:
        # Fallback to default 4896 account
        default = SYSTEMS_CONFIG["4896"].copy()
        default["username"] = SYSTEMS_CONFIG["4896"]["username"]
        default["password"] = SYSTEMS_CONFIG["4896"]["password"]
        return default

def get_bot_service_accounts(bot_number: int) -> List[int]:
    """Get service account indices for specific bot"""
    bot_key = f"bot_{bot_number}"
    if bot_key in BOT_SERVICE_ACCOUNTS:
        return BOT_SERVICE_ACCOUNTS[bot_key]
    else:
        # Fallback: return first 3 accounts
        return [0, 1, 2]

def read_bot_status_sheet(bot_number: int) -> List[Dict[str, Any]]:
    """Read BOT STATUS sheet and get bot assignments
    
    For multi-split currencies (THB-1, THB-2): includes 'amount' for range slicing
    For single-split currencies (MYR-1): no 'amount', bot takes ALL brands
    """
    try:
        from service_account_manager import get_service_account_manager
        manager = get_service_account_manager()
        
        def _read_bot_status(client):
            spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
            worksheet = spreadsheet.worksheet("BOT STATUS")
            
            all_data = worksheet.get_all_values()
            
            # Find header row for Currency-Split table
            header_row_idx = None
            for idx, row in enumerate(all_data):
                if "Currency" in row and "Assigned Bot" in row:
                    header_row_idx = idx
                    break
            
            if header_row_idx is None:
                logger.error("❌ Could not find header row in BOT STATUS sheet")
                return []
            
            headers = all_data[header_row_idx]
            currency_col = get_column_index(headers, "Currency")
            currency_split_col = get_column_index(headers, "Currency-Split")
            distributed_amount_col = get_column_index(headers, "Distributed Amount")
            assigned_bot_col = get_column_index(headers, "Assigned Bot")
            
            # First pass: count how many splits each currency has across ALL bots
            # Use Currency-Split column (e.g., "THB-1" → "THB") since Currency column may be misaligned
            currency_split_count = {}
            for row in all_data[header_row_idx + 1:]:
                if len(row) <= max(currency_col, assigned_bot_col):
                    continue
                cs = row[currency_split_col].strip() if row[currency_split_col] else ""
                if cs and "-" in cs:
                    base_currency = cs.rsplit("-", 1)[0]
                    currency_split_count[base_currency] = currency_split_count.get(base_currency, 0) + 1
            
            # Second pass: build assignments for this bot
            bot_assignments = []
            for row in all_data[header_row_idx + 1:]:
                if len(row) <= max(currency_col, assigned_bot_col):
                    continue
                
                assigned_bot = row[assigned_bot_col].strip() if row[assigned_bot_col] else ""
                currency_split = row[currency_split_col].strip() if row[currency_split_col] else ""
                distributed_amount_str = row[distributed_amount_col].strip() if row[distributed_amount_col] else ""
                
                # Always extract currency from Currency-Split (e.g., "THB-2" → "THB")
                # The Currency column may be misaligned when a currency has multiple splits
                currency = currency_split.rsplit("-", 1)[0] if (currency_split and "-" in currency_split) else ""
                
                # Check if this row is assigned to this bot
                if assigned_bot == f"Bot {bot_number}":
                    try:
                        assignment = {
                            "currency": currency,
                            "split": currency_split,
                        }
                        
                        # Only include amount for multi-split currencies (e.g., THB-1, THB-2)
                        # Single-split currencies (e.g., MYR-1) take ALL brands
                        if currency_split_count.get(currency, 1) > 1:
                            distributed_amount = int(distributed_amount_str) if distributed_amount_str else 0
                            assignment["amount"] = distributed_amount
                        
                        bot_assignments.append(assignment)
                    except (ValueError, IndexError) as e:
                        logger.warning(f"⚠️ Invalid data for {currency_split}: {e}")
                        continue
            
            return bot_assignments
        
        return manager.execute_with_failover(_read_bot_status)
        
    except Exception as e:
        logger.error(f"❌ Error reading BOT STATUS sheet: {e}")
        return []

def get_system_branch_mapping(system_name: str) -> dict:
    """Get branch mapping for a specific system"""
    if system_name == "4896":
        # For 4896 system, use the existing BRAND_TO_BRANCH_MAP
        return BRAND_TO_BRANCH_MAP
    elif system_name == "finbook":
        # For FinBook system, use the predefined mapping
        return SYSTEM_BRANCH_MAPPINGS["finbook"]
    else:
        return {}

def find_header_row(all_data: list, expected_headers: list) -> int:
    """Find the header row containing the expected column names."""
    # First, try to find a row with "CURRENCY ID" (the actual header row)
    for row_idx, row in enumerate(all_data):
        if "CURRENCY ID" in row and all(header in row for header in expected_headers):
            return row_idx
    
    # Fallback: find any row with expected headers (but exclude rows with day numbers)
    for row_idx, row in enumerate(all_data):
        if all(header in row for header in expected_headers):
            # Exclude rows that have day numbers (1-31) - these are likely data rows
            has_day_numbers = any(str(i) in row for i in range(1, 32))
            if not has_day_numbers:
                return row_idx
    
    # Last resort: return first row with expected headers
    for row_idx, row in enumerate(all_data):
        if all(header in row for header in expected_headers):
            return row_idx
    
    raise ValueError(f"❌ Could not find header row with expected columns: {expected_headers}")

def validate_required_columns(headers: list, required_columns: list) -> None:
    """Validate that all required columns exist in the headers."""
    missing_columns = [col for col in required_columns if col not in headers]
    if missing_columns:
        raise ValueError(f"❌ Missing required columns: {missing_columns}. Available columns: {headers}")

def get_column_index(headers: list, column_name: str) -> int:
    """Get the column index for a given column name."""
    try:
        return headers.index(column_name)
    except ValueError as exc:
        raise ValueError(f"❌ Column '{column_name}' not found. Available columns: {headers}") from exc

def load_brand_mappings_from_sheet(sheet_name: str = None) -> Dict[str, Any]:
    try:
        # Authenticate with Google Sheets
        credentials = Credentials.from_service_account_file(
            GOOGLE_SERVICE_ACCOUNT_FILE,
            scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
        )
        
        cache_key = sheet_name if sheet_name else "__AUTO__"
        if cache_key in BRAND_MAPPINGS_CACHE:
            return copy.deepcopy(BRAND_MAPPINGS_CACHE[cache_key])
        
        client = gspread.authorize(credentials)
        spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
        
        master_sheet_name = sheet_name
        
        if not master_sheet_name:
            master_sheet_name = get_available_master_sheet_name(spreadsheet)
        
        if not master_sheet_name:
            logger.warning("⚠️ No master sheet found. Will retry on next check.")
            return {
                "brand_to_branch_map": {},
                "brand_to_sheet_map": {},
                "brand_to_full_map": {},
                "brand_to_currency_map": {},
                "brand_to_timezone_map": {},
                "brand_to_system_map": {},
                "sheet_name": None
            }
        
        worksheet = spreadsheet.worksheet(master_sheet_name)
        all_data = worksheet.get_all_values()
        
        if len(all_data) < 3:
            logger.error("❌ Master sheet has insufficient data")
            return {
                "brand_to_branch_map": {}, 
                "brand_to_sheet_map": {}, 
                "brand_to_full_map": {}, 
                "brand_to_currency_map": {},
                "brand_to_timezone_map": {},
                "brand_to_system_map": {},
                "sheet_name": master_sheet_name
            }
        
        expected_headers = ["BRAND (SHORT)", "BRANCH ID", "DAILY REPORT LINK"]
        header_row_idx = find_header_row(all_data, expected_headers)
        headers = all_data[header_row_idx]
        
        # Debug: Log the header row found
        logger.info(f"🔍 Found header row at index {header_row_idx}: {headers[:15]}...")  # Show first 15 columns
        
        required_columns = ["CURRENCY", "BRAND (SHORT)", "BRAND (FULL)", "BO", "TIME ZONE", "SYSTEM", "BRANCH ID", "BRANCH BANK ID", "DAILY REPORT LINK"]
        validate_required_columns(headers, required_columns)
        currency_col = get_column_index(headers, "CURRENCY")
        brand_short_col = get_column_index(headers, "BRAND (SHORT)")
        brand_full_col = get_column_index(headers, "BRAND (FULL)")
        bo_col = get_column_index(headers, "BO")
        timezone_col = get_column_index(headers, "TIME ZONE")
        system_col = get_column_index(headers, "SYSTEM")
        # CURRENCY ID is optional - check if it exists
        try:
            currency_id_col = get_column_index(headers, "CURRENCY ID")
            logger.info(f"✅ Found CURRENCY ID column at index {currency_id_col}")
        except ValueError:
            currency_id_col = None
            logger.warning(f"⚠️ CURRENCY ID column not found in headers. Available headers: {headers}")
        branch_id_col = get_column_index(headers, "BRANCH ID")
        branch_bank_id_col = get_column_index(headers, "BRANCH BANK ID")
        spreadsheet_url_col = get_column_index(headers, "DAILY REPORT LINK")
        
        data_rows = all_data[header_row_idx + 1:]
        
        brand_to_branch_map = {}
        brand_to_sheet_map = {}
        brand_to_full_map = {}
        brand_to_currency_map = {}
        brand_to_currency_id_map = {}
        brand_to_timezone_map = {}
        brand_to_system_map = {}
        
        for row in data_rows:
            # Build max_col_needed list, excluding None values (optional columns)
            col_indices = [currency_col, brand_short_col, brand_full_col, bo_col, 
                          timezone_col, system_col, branch_id_col, branch_bank_id_col, spreadsheet_url_col]
            if currency_id_col is not None:
                col_indices.append(currency_id_col)
            max_col_needed = max(col_indices)
            if len(row) <= max_col_needed:
                continue
            currency = row[currency_col].strip() if row[currency_col] else ""
            brand_short = row[brand_short_col].strip() if row[brand_short_col] else ""
            brand_full = row[brand_full_col].strip() if row[brand_full_col] else ""
            bo_type = row[bo_col].strip() if row[bo_col] else ""
            timezone = row[timezone_col].strip() if row[timezone_col] else ""
            system_value = row[system_col].strip().upper() if row[system_col] else ""
            currency_id_str = row[currency_id_col].strip() if currency_id_col is not None and row[currency_id_col] else ""
            branch_id_str = row[branch_id_col].strip() if row[branch_id_col] else ""
            branch_bank_id_str = row[branch_bank_id_col].strip() if row[branch_bank_id_col] else ""
            spreadsheet_url = row[spreadsheet_url_col].strip() if row[spreadsheet_url_col] else ""
            
            spreadsheet_id = ""
            if spreadsheet_url and "/spreadsheets/d/" in spreadsheet_url:
                try:
                    spreadsheet_id = spreadsheet_url.split("/spreadsheets/d/")[1].split("/")[0]
                except (IndexError, AttributeError):
                    spreadsheet_id = spreadsheet_url
            elif spreadsheet_url:
                spreadsheet_id = spreadsheet_url
            
            if not brand_short or not branch_id_str or not currency:
                continue
            
            try:
                branch_id = int(branch_id_str)
                branch_bank_id = int(branch_bank_id_str) if branch_bank_id_str else None
                currency_id = int(currency_id_str) if currency_id_str else None
            except ValueError:
                continue
            
            brand_info = {"branch_id": branch_id, "bo_type": bo_type}
            if branch_bank_id:
                brand_info["branch_bank_id"] = branch_bank_id
            
            brand_to_branch_map[brand_short] = brand_info
            
            if spreadsheet_id:
                brand_to_sheet_map[brand_short] = {
                    "sheet_id": spreadsheet_id,
                    "sheet_name": "PLACEHOLDER",
                    "target_range": "B4"
                }
            
            if brand_full:
                brand_to_full_map[brand_short] = brand_full
            
            brand_to_currency_map[brand_short] = currency
            
            if currency_id:
                brand_to_currency_id_map[brand_short] = currency_id
                logger.debug(f"✅ Added currency ID {currency_id} for brand {brand_short}")
            else:
                logger.debug(f"⚠️ No currency ID for brand {brand_short} (value: '{currency_id_str}')")
            
            if timezone:
                brand_to_timezone_map[brand_short] = timezone
            
            # Map brand to system (FINBOOK or default to 4896)
            if system_value == "FINBOOK":
                brand_to_system_map[brand_short] = "finbook"
            else:
                brand_to_system_map[brand_short] = "4896"
        
        logger.info("✅ Loaded %d brands from master sheet", len(brand_to_branch_map))
        logger.info("✅ Loaded %d currency IDs from master sheet", len(brand_to_currency_id_map))
        if brand_to_currency_id_map:
            sample_brands = list(brand_to_currency_id_map.keys())[:5]
            logger.info(f"🔍 Sample brands with currency ID: {sample_brands}")
        
        mappings = {
            "brand_to_branch_map": brand_to_branch_map,
            "brand_to_sheet_map": brand_to_sheet_map,
            "brand_to_full_map": brand_to_full_map,
            "brand_to_currency_map": brand_to_currency_map,
            "brand_to_currency_id_map": brand_to_currency_id_map,
            "brand_to_timezone_map": brand_to_timezone_map,
            "brand_to_system_map": brand_to_system_map,
            "sheet_name": master_sheet_name
        }
        
        BRAND_MAPPINGS_CACHE[master_sheet_name] = copy.deepcopy(mappings)
        if cache_key == "__AUTO__":
            BRAND_MAPPINGS_CACHE[cache_key] = copy.deepcopy(mappings)
        
        return mappings
        
    except (gspread.exceptions.APIError, gspread.exceptions.SpreadsheetNotFound, 
            FileNotFoundError, ValueError, KeyError) as e:
        logger.error("❌ Error loading brand mappings from sheet: %s", e)
        raise RuntimeError(f"❌ Failed to load brand mappings from Google Sheet: {e}") from e

def initialize_brand_mappings(sheet_name: str = None):
    mappings = load_brand_mappings_from_sheet(sheet_name)
    BRAND_TO_BRANCH_MAP.clear()
    BRAND_TO_BRANCH_MAP.update(mappings["brand_to_branch_map"])
    BRAND_TO_SHEET_MAP.clear()
    BRAND_TO_SHEET_MAP.update(mappings["brand_to_sheet_map"])
    BRAND_TO_FULL_MAP.clear()
    BRAND_TO_FULL_MAP.update(mappings["brand_to_full_map"])
    BRAND_TO_CURRENCY_MAP.clear()
    BRAND_TO_CURRENCY_MAP.update(mappings["brand_to_currency_map"])
    BRAND_TO_CURRENCY_ID_MAP.clear()
    BRAND_TO_CURRENCY_ID_MAP.update(mappings["brand_to_currency_id_map"])
    BRAND_TO_TIMEZONE_MAP.clear()
    BRAND_TO_TIMEZONE_MAP.update(mappings["brand_to_timezone_map"])
    BRAND_TO_SYSTEM_MAP.clear()
    BRAND_TO_SYSTEM_MAP.update(mappings["brand_to_system_map"])
    globals()["CURRENT_BRAND_MAPPING_SHEET"] = mappings.get("sheet_name")
    
    # If loading failed, just log a warning (don't crash the monitoring bot)
    if not BRAND_TO_BRANCH_MAP:
        logger.warning("⚠️ Brand mappings are empty. Will retry loading on next check.")

# DO NOT initialize mappings on import - mappings will be loaded based on checked brands
# initialize_brand_mappings()  # Commented out - will be called after checking which brands are checked
