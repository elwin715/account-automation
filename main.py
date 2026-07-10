import asyncio
import random
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime
from typing import List, Dict, Any

import config
from config import (
    BRAND_TO_BRANCH_MAP,
    BRAND_TO_SHEET_MAP,
    DEFAULT_BRANCH_ID,
    MASTER_CONFIG_SHEET_ID,
    MONTH_ABBREV,
    DAILY_REPORT_CHECKLIST_COL_START,
    RECORDS_CHECKLIST_COL_START,
    EXPENSES_REPORT_CHECKLIST_COL_START,
    EXPENSES_RECORDS_CHECKLIST_COL_START,
    EXPENSES_REPORT_USD_CHECKLIST_COL_START,
    EXPENSES_RECORDS_USD_CHECKLIST_COL_START,
    get_master_sheet_name,
    get_master_sheet_names,
    get_system_for_brand,
    get_system_branch_mapping,
    LOGS_DIR
)
from download_report import ReportDownloadClient
from google_sheets_uploader import (
    check_balance_validation_for_brand,
    process_reports_directory,
    process_bo_data_for_date_multiple,
    process_sales_unclaim_claim_for_date_multiple,
    send_simple_telegram_message,
    update_bot_status_dashboard,
    update_bot_summary
)
from logger import Logger
from service_account_manager import initialize_service_account_manager

log_path = LOGS_DIR
logger = Logger(log_path).get_logger()

# ============================
# MASTER SHEET COLUMN CONFIGURATION
# ============================\

# Cell References for Expenses Sheet IDs
EXPENSES_WDB_TEAMS_SHEET_ID_CELL = 'M1'    # WDB Teams sheet ID
EXPENSES_WDB2_TEAMS_SHEET_ID_CELL = 'M2'   # WDB 2 Teams sheet ID

# Global flag for monitoring control
MONITORING_ENABLED = True

def parse_assignments(assignments_str: str) -> List[Dict[str, Any]]:
    """Parse assignments from CLI argument
    
    Examples:
        "THB-1:16" -> [{"currency": "THB", "split": "THB-1", "amount": 16}]
        "MYR-1|PHP-1" -> [{"currency": "MYR", "split": "MYR-1"}, {"currency": "PHP", "split": "PHP-1"}]
    """
    assignments = []
    if not assignments_str:
        return assignments
    
    for assignment_entry in assignments_str.split("|"):
        parts = assignment_entry.strip().split(":")
        if len(parts) == 2:
            # Has amount (e.g., "THB-1:16")
            split = parts[0].strip()
            amount = int(parts[1].strip())
            currency = split.split("-")[0] if "-" in split else split
            assignments.append({
                "currency": currency,
                "split": split,
                "amount": amount
            })
        elif len(parts) == 1:
            # No amount (e.g., "MYR-1")
            split = parts[0].strip()
            currency = split.split("-")[0] if "-" in split else split
            assignments.append({
                "currency": currency,
                "split": split
            })
    
    return assignments


def build_my_brand_groups(assignments: List[Dict[str, Any]], all_brands_by_currency: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Build brand groups based on assignment rules
    
    Multi-split currencies (has 'amount'): use Distributed Amount for range slicing
    - THB-1 with amount=15: brands[0:15]
    - THB-2 with amount=15: brands[15:30]
    Single-split currencies (no 'amount'): take ALL brands
    - MYR-1: all MYR brands
    - BDT-1: all BDT brands
    """
    my_brand_groups = {}
    
    for assignment in assignments:
        split = assignment["split"]
        currency = assignment["currency"]
        amount = assignment.get("amount", 0)
        
        if currency not in all_brands_by_currency:
            logger.warning(f"⚠️ Currency {currency} not found in master sheet")
            continue
        
        # Get all brands for this currency (in row order)
        all_currency_brands = all_brands_by_currency[currency]
        
        # Extract split number: "THB-1" -> 1, "THB-2" -> 2
        try:
            split_num = int(split.split("-")[1]) if "-" in split else 1
        except (ValueError, IndexError):
            logger.warning(f"⚠️ Invalid split format: {split}, using 1")
            split_num = 1
        
        # Multi-split currencies: use amount for range slicing
        # Single-split currencies: take ALL brands
        if amount > 0:
            start_idx = (split_num - 1) * amount
            end_idx = start_idx + amount
            split_brands = all_currency_brands[start_idx:end_idx]
            logger.debug(f"   Built {split}: {len(split_brands)} brands (indices {start_idx}-{end_idx-1})")
        else:
            # Single-split currency: take ALL brands for this currency
            split_brands = all_currency_brands[:]
            logger.debug(f"   Built {split}: {len(split_brands)} brands (ALL {currency} brands)")
        
        if currency not in my_brand_groups:
            my_brand_groups[currency] = []
        my_brand_groups[currency].extend(split_brands)
    
    return my_brand_groups


def get_my_checked_brands(assignments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Get checked brands filtered by this bot's assignments
    
    Called in monitoring loop to check for work.
    Reads each sheet ONCE for both brand listing and checkbox checking.
    Deduplicates brands across sheets (current + previous month).
    """
    try:
        from service_account_manager import get_service_account_manager
        manager = get_service_account_manager()
        
        def _get_my_checked_brands(client):
            spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
            sheet_names = get_master_sheet_names()
            
            all_brands_by_currency = defaultdict(list)
            seen_brands = set()  # Track brands already added to avoid duplicates across sheets
            all_checked_brands = []
            
            # Single pass: read each sheet ONCE for both brand listing AND checkbox checking
            for sheet_name in sheet_names:
                try:
                    worksheet = spreadsheet.worksheet(sheet_name)
                    all_data = worksheet.get_all_values()
                    
                    if len(all_data) < 3:
                        continue
                    
                    from config import find_header_row, get_column_index
                    expected_headers = ["BRAND (SHORT)", "CURRENCY"]
                    header_row_idx = find_header_row(all_data, expected_headers)
                    headers = all_data[header_row_idx]
                    
                    brand_short_col = get_column_index(headers, "BRAND (SHORT)")
                    currency_col = get_column_index(headers, "CURRENCY")
                    daily_report_start_col = DAILY_REPORT_CHECKLIST_COL_START
                    
                    data_rows = all_data[header_row_idx + 1:]
                    sheet_checked_count = 0
                    
                    for row in data_rows:
                        if len(row) <= max(brand_short_col, currency_col):
                            continue
                        
                        brand_short = row[brand_short_col].strip() if row[brand_short_col] else ""
                        currency = row[currency_col].strip() if row[currency_col] else ""
                        
                        if not brand_short or not currency:
                            continue
                        
                        # Build brand list (deduplicated across sheets)
                        brand_key = f"{currency}:{brand_short}"
                        if brand_key not in seen_brands:
                            seen_brands.add(brand_key)
                            all_brands_by_currency[currency].append(brand_short)
                        
                        # Check daily report columns
                        for day in range(1, 32):
                            col_idx = daily_report_start_col + day - 1
                            if col_idx < len(row) and row[col_idx].strip().upper() == "TRUE":
                                all_checked_brands.append({
                                    "brand": brand_short,
                                    "day": day,
                                    "month_sheet": sheet_name,
                                    "currency": currency
                                })
                                sheet_checked_count += 1
                    
                    logger.info(f"✅ Found {sheet_checked_count} checked brands from {sheet_name}")
                
                except Exception as sheet_error:
                    logger.warning(f"⚠️ Could not read brands from {sheet_name}: {sheet_error}")
                    continue
            
            # Build MY brand groups from deduplicated brand list
            my_brand_groups = build_my_brand_groups(assignments, dict(all_brands_by_currency))
            
            # Filter to only MY checked brands
            my_checked_brands = []
            filtered_out_brands = []
            
            for checked in all_checked_brands:
                brand = checked["brand"]
                currency = checked.get("currency", "")
                
                if not currency:
                    filtered_out_brands.append(f"{brand} (no currency)")
                    continue
                
                if currency not in my_brand_groups:
                    filtered_out_brands.append(f"{brand} ({currency})")
                    continue
                
                if brand not in my_brand_groups[currency]:
                    filtered_out_brands.append(f"{brand} ({currency})")
                    continue
                
                my_checked_brands.append(checked)
            
            # Log filtering summary
            if filtered_out_brands:
                logger.info(f"✅ Found {len(my_checked_brands)} assigned brands (filtered out {len(filtered_out_brands)})")
                for fb in filtered_out_brands:
                    logger.debug(f"   Filtered out: {fb}")
            else:
                logger.info(f"✅ Found {len(my_checked_brands)} assigned brands")
            
            return my_checked_brands
        
        return manager.execute_with_failover(_get_my_checked_brands)
    
    except Exception as e:
        logger.error(f"❌ Error getting my checked brands: {e}")
        return []


def _update_bot_summary_if_needed():
    """Update BOT SUMMARY if > 60 seconds since last update"""
    try:
        from service_account_manager import get_service_account_manager
        
        manager = get_service_account_manager()
        
        def _check_last_update(client):
            spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
            worksheet = spreadsheet.worksheet("BOT STATUS")
            
            # Read B3 (Last Summary Update)
            last_update_str = worksheet.acell('B3').value
            if not last_update_str:
                return True  # No previous update, should update
            
            # Parse timestamp
            try:
                from datetime import datetime
                last_update = datetime.strptime(last_update_str, "%Y-%m-%d %H:%M:%S")
                time_since_update = (datetime.now() - last_update).total_seconds()
                return time_since_update > 60  # Update if > 60 seconds
            except ValueError:
                return True  # Invalid format, should update
        
        should_update = manager.execute_with_failover(_check_last_update)
        if should_update:
            update_bot_summary()
    except Exception as e:
        logger.debug(f"⚠️ Could not update bot summary: {e}")

def update_daily_report_checkboxes_batch(brand_day_pairs: list, sheet_name: str = None) -> bool:
    """Batch update daily report and records checkboxes for multiple brand-day pairs in one API call
    
    brand_day_pairs: list of dicts with keys: {"brand": str, "day": int}
    Updates: uncheck daily report checkbox, check records checkbox
    """
    try:
        from service_account_manager import get_service_account_manager
        manager = get_service_account_manager()
        
        def _batch_update(client):
            spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
            target_sheet_name = sheet_name if sheet_name is not None else get_master_sheet_name()
            worksheet = spreadsheet.worksheet(target_sheet_name)
            
            # Get all data once to find brand rows
            all_data = worksheet.get_all_values()
            from config import find_header_row, get_column_index
            expected_headers = ["BRAND (SHORT)", "BRANCH ID"]
            header_row_idx = find_header_row(all_data, expected_headers)
            headers = all_data[header_row_idx]
            brand_short_col = get_column_index(headers, "BRAND (SHORT)")
            
            # Build brand row map
            brand_row_map = {}
            for row_idx, row in enumerate(all_data[header_row_idx + 1:], start=header_row_idx + 2):
                if len(row) > brand_short_col:
                    brand_name = row[brand_short_col].strip()
                    if brand_name:
                        brand_row_map[brand_name] = row_idx
            
            # Prepare batch updates
            batch_updates = []
            
            for pair in brand_day_pairs:
                brand_name = pair["brand"]
                day = pair["day"]
                
                if brand_name not in brand_row_map:
                    logger.warning(f"⚠️ Brand {brand_name} not found in master sheet")
                    continue
                
                brand_row = brand_row_map[brand_name]
                
                # Daily Report checkbox: uncheck (FALSE)
                daily_col = DAILY_REPORT_CHECKLIST_COL_START + day - 1
                from gspread.utils import rowcol_to_a1
                daily_cell = rowcol_to_a1(brand_row, daily_col + 1)
                batch_updates.append({
                    'range': daily_cell,
                    'values': [[False]]  # Use boolean, not string
                })
                
                # Records checkbox: check (TRUE)
                records_col = RECORDS_CHECKLIST_COL_START + day - 1
                records_cell = rowcol_to_a1(brand_row, records_col + 1)
                batch_updates.append({
                    'range': records_cell,
                    'values': [[True]]  # Use boolean, not string
                })
                logger.info(f"🔍 Prepared update for {brand_name} day {day}: Daily={daily_cell} (False), Records={records_cell} (True)")
            
            # Execute all updates in one batch API call
            if batch_updates:
                logger.info(f"🔍 Executing batch update: {len(batch_updates)} cells for {len(batch_updates) // 2} brands")
                try:
                    worksheet.batch_update(batch_updates)
                    updated_count = len(batch_updates) // 2
                    logger.info(f"✅ Batch update completed successfully: {updated_count} brands")
                    return updated_count
                except Exception as batch_error:
                    logger.error(f"❌ Error in batch_update: {batch_error}")
                    raise
            else:
                logger.warning("⚠️ No batch updates to perform")
                return 0
        
        success_count = manager.execute_with_failover(_batch_update)
        if success_count:
            logger.info(f"✅ Batch updated checkboxes for {success_count} brands")
        return success_count > 0
        
    except Exception as e:
        logger.error(f"❌ Error batch updating checkboxes: {e}")
        return False

def color_checkbox_cells_batch(brands: list, day: int, color: str, column_start: int, sheet_name: str = None, max_retries: int = 3) -> bool:
    """Color multiple checkbox cells in a single batch operation with retry logic."""
    import time
    from service_account_manager import get_service_account_manager
    
    manager = get_service_account_manager()
    
    for attempt in range(max_retries):
        try:
            def _color_batch(client):
                spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
                target_sheet_name = sheet_name if sheet_name is not None else get_master_sheet_name()
                worksheet = spreadsheet.worksheet(target_sheet_name)
                
                colors = {
                    "yellow": {"red": 1.0, "green": 0.95, "blue": 0.8},
                    "red": {"red": 0.96, "green": 0.8, "blue": 0.8},
                    "clear": {"red": 1.0, "green": 1.0, "blue": 1.0}
                }
                
                # Get all data once to find brand rows
                all_data = worksheet.get_all_values()
                from config import find_header_row, get_column_index
                expected_headers = ["BRAND (SHORT)", "BRANCH ID"]
                header_row_idx = find_header_row(all_data, expected_headers)
                headers = all_data[header_row_idx]
                brand_short_col = get_column_index(headers, "BRAND (SHORT)")
                
                # Build list of cells to format
                target_col = column_start + day - 1
                cells_formatted = 0
                
                # Collect all cell ranges and apply color in batch
                from gspread.utils import rowcol_to_a1
                batch_requests = []
                
                for brand_name in brands:
                    for row_idx, row in enumerate(all_data[header_row_idx + 1:], start=header_row_idx + 2):
                        if len(row) > brand_short_col and row[brand_short_col].strip() == brand_name:
                            cell_address = rowcol_to_a1(row_idx, target_col + 1)
                            batch_requests.append({
                                "range": cell_address,
                                "format": {"backgroundColor": colors.get(color, colors["clear"])}
                            })
                            cells_formatted += 1
                            break
                
                # Apply all formatting in one batch API call using batch_format
                if batch_requests:
                    # Use worksheet's batch formatting capability
                    worksheet.batch_format(batch_requests)
                
                return cells_formatted
            
            result = manager.execute_with_failover(_color_batch)
            if result:
                color_emoji = {"yellow": "🟡", "red": "🔴", "clear": "⚪"}.get(color, "⚪")
                logger.info(f"{color_emoji} Colored {result} brands day {day} → {color.upper()}")
            return result > 0
            
        except Exception as e:
            if attempt < max_retries - 1:
                delay = 5 * (attempt + 1)  # 5s, 10s, 15s
                logger.warning(f"⚠️ Color batch operation failed (attempt {attempt + 1}/{max_retries}), retrying in {delay}s: {e}")
                time.sleep(delay)
            else:
                logger.error(f"❌ Error batch coloring checkbox cells after {max_retries} attempts: {e}")
                return False
    
    return False

def update_expenses_checkboxes_batch(brand_day_pairs: list, sheet_name: str, workflow_type: str = "team") -> bool:
    """Batch update expenses checkboxes for multiple brand-day pairs in one API call
    
    brand_day_pairs: list of dicts with keys: {"brand": str, "day": int}
    Updates: uncheck expenses report checkbox, check expenses records checkbox
    """
    try:
        from service_account_manager import get_service_account_manager
        manager = get_service_account_manager()
        
        def _batch_update(client):
            spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
            worksheet = spreadsheet.worksheet(sheet_name)
            
            # Get all data once to find brand rows
            all_data = worksheet.get_all_values()
            from config import find_header_row, get_column_index
            expected_headers = ["BRAND (SHORT)", "BRANCH ID"]
            header_row_idx = find_header_row(all_data, expected_headers)
            headers = all_data[header_row_idx]
            brand_short_col = get_column_index(headers, "BRAND (SHORT)")
            
            # Build brand row map
            brand_row_map = {}
            for row_idx, row in enumerate(all_data[header_row_idx + 1:], start=header_row_idx + 2):
                if len(row) > brand_short_col:
                    brand_name = row[brand_short_col].strip()
                    if brand_name:
                        brand_row_map[brand_name] = row_idx
            
            # Determine columns based on workflow type
            if workflow_type == "usd":
                # HQ USD workflow: columns EK and FQ
                expenses_report_start_col = EXPENSES_REPORT_USD_CHECKLIST_COL_START
                expenses_records_start_col = EXPENSES_RECORDS_USD_CHECKLIST_COL_START
            else:
                # Team workflow: columns BY and DE (default)
                expenses_report_start_col = EXPENSES_REPORT_CHECKLIST_COL_START
                expenses_records_start_col = EXPENSES_RECORDS_CHECKLIST_COL_START
            
            # Prepare batch updates
            batch_updates = []
            
            for pair in brand_day_pairs:
                brand_name = pair["brand"]
                day = pair["day"]
                
                if brand_name not in brand_row_map:
                    logger.warning(f"⚠️ Brand {brand_name} not found in master sheet")
                    continue
                
                brand_row = brand_row_map[brand_name]
                
                # EXPENSES REPORT checkbox: uncheck (FALSE)
                expenses_report_col = expenses_report_start_col + day - 1
                from gspread.utils import rowcol_to_a1
                expenses_report_cell = rowcol_to_a1(brand_row, expenses_report_col + 1)
                batch_updates.append({
                    'range': expenses_report_cell,
                    'values': [[False]]  # Use boolean, not string
                })
                
                # EXPENSES RECORDS checkbox: check (TRUE)
                expenses_records_col = expenses_records_start_col + day - 1
                expenses_records_cell = rowcol_to_a1(brand_row, expenses_records_col + 1)
                batch_updates.append({
                    'range': expenses_records_cell,
                    'values': [[True]]  # Use boolean, not string
                })
            
            # Execute all updates in one batch API call
            if batch_updates:
                worksheet.batch_update(batch_updates)
                return len(batch_updates) // 2  # Return number of brands updated
            
            return 0
        
        success_count = manager.execute_with_failover(_batch_update)
        
        if success_count:
            workflow_label = "HQ USD" if workflow_type == "usd" else "TEAM"
            logger.info(f"✅ Batch updated {workflow_label} expenses checkboxes for {success_count} brands")
        return success_count > 0
        
    except Exception as e:
        logger.error(f"❌ Error batch updating expenses checkboxes: {e}")
        return False


def get_checked_brands_from_master_sheet():
    """Get checked brands from master sheet with automatic failover on quota errors"""
    try:
        from service_account_manager import get_service_account_manager
        manager = get_service_account_manager()
        
        def _get_checked_brands(client):
            spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
            
            # Read from both current and previous month sheets
            from config import get_master_sheet_names
            sheet_names = get_master_sheet_names()  # Returns [current_month, previous_month]
            
            checked_brands = []
            
            for sheet_name in sheet_names:
                try:
                    worksheet = spreadsheet.worksheet(sheet_name)
                    
                    all_data = worksheet.get_all_values()
                    
                    if len(all_data) < 3:
                        logger.warning(f"⚠️ Sheet {sheet_name} has insufficient data")
                        continue
                    
                    # Find header row dynamically - use column names for brand info (A-H)
                    from config import find_header_row, get_column_index
                    expected_headers = ["BRAND (SHORT)", "CURRENCY"]
                    header_row_idx = find_header_row(all_data, expected_headers)
                    headers = all_data[header_row_idx]
                    
                    # Get column indices by name for brand information only
                    try:
                        brand_short_col = get_column_index(headers, "BRAND (SHORT)")
                    except ValueError as col_error:
                        logger.warning(f"⚠️ Missing BRAND (SHORT) column in {sheet_name}: {col_error}")
                        continue
                    
                    # Use configured column position for daily report checklist
                    daily_report_start_col = DAILY_REPORT_CHECKLIST_COL_START
                    
                    # Process data rows (after header row)
                    data_rows = all_data[header_row_idx + 1:]
                    
                    sheet_checked_count = 0
                    
                    for row in data_rows:
                        if len(row) <= brand_short_col:
                            continue
                            
                        brand_short = row[brand_short_col].strip() if row[brand_short_col] else ""
                        
                        if not brand_short:
                            continue
                        
                        # Check daily report columns using fixed positions (J=9, K=10, L=11, etc.)
                        for day in range(1, 32):  # Check days 1-31
                            col_idx = daily_report_start_col + day - 1  # J=9, K=10, L=11, etc.
                            if col_idx < len(row) and row[col_idx].strip().upper() == "TRUE":
                                checked_brands.append({
                                    "brand": brand_short,
                                    "day": day,
                                    "month_sheet": sheet_name
                                })
                                sheet_checked_count += 1
                    
                    logger.info(f"✅ Found {sheet_checked_count} checked brands from {sheet_name}")
                    
                except Exception as sheet_error:
                    logger.warning(f"⚠️ Could not read sheet {sheet_name}: {sheet_error}")
                    continue
            
            logger.info(f"✅ Total found {len(checked_brands)} checked brands from both months")
            return checked_brands
        
        return manager.execute_with_failover(_get_checked_brands)
        
    except Exception as e:
        logger.error(f"❌ Error reading Master File Path (after failover attempts): {e}")
        return []

def get_checked_expenses_brands_from_master_sheet():
    """Get checked expenses brands from master sheet with automatic failover on quota errors"""
    try:
        from service_account_manager import get_service_account_manager
        manager = get_service_account_manager()
        
        def _get_checked_expenses_brands(client):
            spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
            
            # Read from both current and previous month sheets
            from config import get_master_sheet_names
            sheet_names = get_master_sheet_names()  # Returns [current_month, previous_month]
            
            checked_brands = []
            
            for sheet_name in sheet_names:
                try:
                    worksheet = spreadsheet.worksheet(sheet_name)
                    
                    # Read G1 and G2 values from THIS sheet (not from a single "available" sheet)
                    g1_value = worksheet.acell(EXPENSES_WDB_TEAMS_SHEET_ID_CELL).value
                    g2_value = worksheet.acell(EXPENSES_WDB2_TEAMS_SHEET_ID_CELL).value
                    
                    # Store sheet IDs (even if one is missing - we'll check when needed)
                    g1_sheet_id = g1_value.strip() if g1_value else None
                    g2_sheet_id = g2_value.strip() if g2_value else None
                    
                    # Log warning if either is missing (but don't stop processing)
                    if not g1_sheet_id or not g2_sheet_id:
                        missing = []
                        if not g1_sheet_id:
                            missing.append("M1")
                        if not g2_sheet_id:
                            missing.append("M2")
                        logger.warning(f"⚠️ Sheet {sheet_name} is missing {', '.join(missing)} sheet ID(s)")
                    
                    all_data = worksheet.get_all_values()
                    
                    if len(all_data) < 3:
                        logger.warning(f"⚠️ Sheet {sheet_name} has insufficient data")
                        continue
                    
                    # Find header row dynamically - use column names for brand info (A-H)
                    from config import find_header_row, get_column_index
                    expected_headers = ["BRAND (SHORT)", "CURRENCY"]
                    header_row_idx = find_header_row(all_data, expected_headers)
                    headers = all_data[header_row_idx]
                    
                    # Get column indices by name for brand information only
                    try:
                        brand_short_col = get_column_index(headers, "BRAND (SHORT)")
                        system_col = get_column_index(headers, "SYSTEM")
                    except ValueError as col_error:
                        logger.warning(f"⚠️ Missing required columns in {sheet_name}: {col_error}")
                        continue
                    
                    # Use configured column position for expenses report checklist
                    expenses_report_start_col = EXPENSES_REPORT_CHECKLIST_COL_START
                    
                    # Process data rows (after header row)
                    data_rows = all_data[header_row_idx + 1:]
                    
                    sheet_checked_count = 0
                    
                    for row in data_rows:
                        if len(row) <= max(brand_short_col, system_col):
                            continue
                            
                        brand_short = row[brand_short_col].strip() if row[brand_short_col] else ""
                        
                        if not brand_short:
                            continue
                        
                        system_value = row[system_col].strip() if row[system_col] else ""
                        
                        # Determine sheet_id based on SYSTEM field
                        # SYSTEM == "Finbook" → use g2_sheet_id (M2)
                        # SYSTEM == "4896" → use g1_sheet_id (M1)
                        if system_value.lower() == "finbook":
                            sheet_id = g2_sheet_id
                            required_sheet = "M2"
                        else:
                            # Default to g1_sheet_id (M1) for "4896" or any other system
                            sheet_id = g1_sheet_id
                            required_sheet = "M1"
                        
                        # Skip this brand if required sheet ID is missing
                        if not sheet_id:
                            logger.warning(f"⚠️ Skipping {brand_short} - {required_sheet} sheet ID is missing in {sheet_name}")
                            continue
                        
                        # Check Team Expenses Report checklist (Column BY)
                        for day in range(1, 32):
                            col_idx = expenses_report_start_col + day - 1
                            
                            if col_idx < len(row) and row[col_idx].strip().upper() == "TRUE":
                                checked_brands.append({
                                    "brand": brand_short,
                                    "day": day,
                                    "month_sheet": sheet_name,
                                    "sheet_id": sheet_id,
                                    "workflow_type": "team"
                                })
                                sheet_checked_count += 1
                        
                        # Check HQ USD Expenses Report checklist (Column EK)
                        for day in range(1, 32):
                            col_idx = EXPENSES_REPORT_USD_CHECKLIST_COL_START + day - 1
                            
                            if col_idx < len(row) and row[col_idx].strip().upper() == "TRUE":
                                checked_brands.append({
                                    "brand": brand_short,
                                    "day": day,
                                    "month_sheet": sheet_name,
                                    "sheet_id": sheet_id,
                                    "workflow_type": "usd"
                                })
                                sheet_checked_count += 1
                    
                    logger.info(f"✅ Found {sheet_checked_count} Expenses Report checked brands from {sheet_name}")
                    
                except Exception as sheet_error:
                    logger.warning(f"⚠️ Could not read sheet {sheet_name}: {sheet_error}")
                    continue
            
            logger.info(f"✅ Total found {len(checked_brands)} Expenses Report checked brands from both months")
            return checked_brands
        
        return manager.execute_with_failover(_get_checked_expenses_brands)
        
    except Exception as e:
        logger.error(f"❌ Error reading Master File Path for Expenses Report (after failover attempts): {e}")
        return []

def get_expenses_errors_for_brand(brand_name: str, target_date: str) -> List[Dict[str, Any]]:
    """Synchronous function to get expenses errors for a brand"""
    try:
        from expenses_validator import ExpensesValidator
        validator = ExpensesValidator()
        brand_errors = validator.validate_brand_expenses(brand_name, target_date)
        return brand_errors
    except Exception as e:
        logger.error(f"❌ Error getting expenses errors for {brand_name}: {e}")
        return []

async def get_expenses_errors_for_brand_async(brand_name: str, target_date: str) -> List[Dict[str, Any]]:
    """Async wrapper for expenses validation - runs in thread pool executor"""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, get_expenses_errors_for_brand, brand_name, target_date)

async def create_client_for_brands(brands: list, bot_account: Dict[str, Any] = None) -> ReportDownloadClient:
    if not brands:
        if bot_account:
            return ReportDownloadClient(
                system_name=bot_account.get("system", "4896"),
                username=bot_account.get("username"),
                password=bot_account.get("password"),
                otp_url=bot_account.get("otp_url")
            )
        return ReportDownloadClient(system_name="4896")
    
    systems_needed = set()
    for brand in brands:
        system = get_system_for_brand(brand)
        systems_needed.add(system)
    
    if len(systems_needed) == 1:
        system_name = list(systems_needed)[0]
        if bot_account:
            client = ReportDownloadClient(
                system_name=system_name,
                username=bot_account.get("username"),
                password=bot_account.get("password"),
                otp_url=bot_account.get("otp_url")
            )
        else:
            client = ReportDownloadClient(system_name=system_name)
        
        all_system_brands = get_system_branch_mapping(system_name)
        filtered_branch_mapping = {}
        
        for brand in brands:
            if brand in all_system_brands:
                filtered_branch_mapping[brand] = all_system_brands[brand]
            else:
                if brand in BRAND_TO_BRANCH_MAP:
                    filtered_branch_mapping[brand] = BRAND_TO_BRANCH_MAP[brand]
                else:
                    logger.warning(f"⚠️ Brand {brand} not found in any branch mapping")
        
        if filtered_branch_mapping:
            client.system_branch_mapping = filtered_branch_mapping
        
        return client
    else:
        logger.warning(f"⚠️ Mixed systems detected: {systems_needed}. Using 4896 system as default")
        if bot_account:
            client = ReportDownloadClient(
                system_name="4896",
                username=bot_account.get("username"),
                password=bot_account.get("password"),
                otp_url=bot_account.get("otp_url")
            )
        else:
            client = ReportDownloadClient(system_name="4896")
        
        # Filter brands for the 4896 system
        all_system_brands = get_system_branch_mapping("4896")
        filtered_branch_mapping = {}
        
        for brand in brands:
            if brand in all_system_brands:
                filtered_branch_mapping[brand] = all_system_brands[brand]
            elif brand in BRAND_TO_BRANCH_MAP:
                filtered_branch_mapping[brand] = BRAND_TO_BRANCH_MAP[brand]
            else:
                logger.warning(f"⚠️ Brand {brand} not found in any branch mapping")
        
        if filtered_branch_mapping:
            client.system_branch_mapping = filtered_branch_mapping
        
        return client

async def process_date_reports(brand_date_pairs: list, sheet_name: str = None, bot_account: Dict[str, Any] = None):
    # brand_date_pairs = [
    #     {"brand": "Brand1", "date": "2025-12-25", "sheet_name": "DEC 25"},
    #     {"brand": "Brand2", "date": "2025-12-26", "sheet_name": "DEC 25"},
    #     ...
    # ]
    
    # Extract all brands from pairs
    brands = [pair["brand"] for pair in brand_date_pairs]
    
    # Create brand-date and brand-day mappings (support multiple dates per brand)
    from collections import defaultdict
    brand_date_map = defaultdict(list)
    for pair in brand_date_pairs:
        brand_date_map[pair["brand"]].append(pair["date"])
    brand_date_map = dict(brand_date_map)
    
    brand_day_map = defaultdict(list)
    for pair in brand_date_pairs:
        date_obj = datetime.strptime(pair["date"], "%Y-%m-%d")
        brand_day_map[pair["brand"]].append(date_obj.day)
    brand_day_map = dict(brand_day_map)
    
    client = await create_client_for_brands(brands, bot_account=bot_account)
    
    try:
        results = {}
        
        # Timer 2: Download Phase Time - Start (includes login + bank + transaction)
        download_phase_start_time = time.time()
        
        login_success = await client.login(DEFAULT_BRANCH_ID)
        
        if not login_success:
            logger.error(f"❌ CRITICAL: Authentication failed!")
            return {"success": False, "error": "Authentication failed"}
        
        # Track failed brands across all downloads
        failed_brands = set()
        
        # Save original branch mapping
        original_branch_mapping = client.system_branch_mapping.copy() if client.system_branch_mapping else {}
        
        # Group brands by date for downloads (since client.run() needs a single date)
        date_groups = {}
        for pair in brand_date_pairs:
            date = pair["date"]
            if date not in date_groups:
                date_groups[date] = []
            date_groups[date].append(pair["brand"])
        
        # Download Bank Report (process each date separately)
        bank_results = {}
        
        # Timer 2.1: Bank Report Download Time - Start
        bank_download_start_time = time.time()
        for date, date_brands in date_groups.items():
            try:
                # Exclude already-failed brands from date_brands
                active_date_brands = [b for b in date_brands if b not in failed_brands]
                
                # Skip this date if all brands have already failed
                if not active_date_brands:
                    logger.info(f"⏭️ Skipping {date}: all brands already failed")
                    bank_results[date] = {"success": False, "total": 0, "successful": 0, "failed": date_brands, "details": {"error": "All brands already failed"}}
                    continue
                
                # Filter branch mapping to only include active brands for this date
                if client.system_branch_mapping:
                    client.system_branch_mapping = {k: v for k, v in original_branch_mapping.items() if k in active_date_brands}
                
                result = await client.run("bank", date)
                bank_results[date] = result
                
                if not result["success"]:
                    logger.error(f"❌ BANK reports failed for {date}")
                
                # Collect failed brands from bank download (exclude no_data brands)
                if "failed" in result:
                    failed_brands.update(result["failed"])
                    # Update original mapping to exclude failed brands
                    original_branch_mapping = {k: v for k, v in original_branch_mapping.items() if k not in failed_brands}
                    logger.info(f"⏭️ Filtered out failed brands from branch mapping: {', '.join(result['failed'])}")
                        
            except Exception as e:
                logger.error(f"❌ Error processing bank reports for {date}: {str(e)}")
                bank_results[date] = {"success": False, "total": 0, "successful": 0, "failed": date_brands, "details": {"error": str(e)}}
                failed_brands.update(date_brands)
                original_branch_mapping = {k: v for k, v in original_branch_mapping.items() if k not in failed_brands}
        
        results["bank"] = {"success": all(r.get("success", False) for r in bank_results.values()), "date_results": bank_results}
        
        # Timer 2.1: Bank Report Download Time - End
        bank_download_end_time = time.time()
        bank_download_time = bank_download_end_time - bank_download_start_time
        logger.info(f"⏱️ [TIMER] 2.1 Bank Report: {bank_download_time:.2f}s")
        
        # Expenses Report download removed from Daily Report workflow - using transaction list instead
        results["expenses"] = {"success": True, "skipped": True, "message": "Expenses download removed - using transaction list for daily report"}
        
        # Download Transaction Lists (process each date separately, allow retry for same brand on different dates)
        # Track failed brand-date pairs instead of removing brands entirely
        failed_brand_date_pairs = set()  # Set of (brand, date) tuples
        
        # Only exclude brands that failed in bank report (critical failure)
        successful_brands_for_transaction = [b for b in brands if b not in failed_brands]
        transaction_results = {}
        
        # Timer 2.3: Transaction List Download Time - Start
        transaction_download_start_time = time.time()
        
        if successful_brands_for_transaction:
            # Group brands by date (include all brands that didn't fail in bank report)
            transaction_date_groups = {}
            for pair in brand_date_pairs:
                # Only skip if brand failed in bank report OR this specific brand-date pair already failed
                if pair["brand"] in successful_brands_for_transaction and (pair["brand"], pair["date"]) not in failed_brand_date_pairs:
                    date = pair["date"]
                    if date not in transaction_date_groups:
                        transaction_date_groups[date] = []
                    transaction_date_groups[date].append(pair["brand"])
            
            for date, date_brands in transaction_date_groups.items():
                try:
                    # Filter branch mapping to only include brands for this date
                    # Use original_branch_mapping (don't remove brands that failed for other dates)
                    if client.system_branch_mapping:
                        # Only include brands that are in date_brands AND in original_branch_mapping
                        filtered_mapping = {k: v for k, v in original_branch_mapping.items() if k in date_brands}
                        client.system_branch_mapping = filtered_mapping
                        logger.info(f"🔍 Transaction List for {date}: Filtered to {len(filtered_mapping)} brands: {list(filtered_mapping.keys())} (requested: {date_brands})")
                    
                    result = await client.run("transaction", date)
                    transaction_results[date] = result
                    
                    if not result["success"]:
                        logger.error(f"❌ TRANSACTION reports failed for {date}")
                    
                    # Track failed brand-date pairs (but DON'T remove from original_branch_mapping)
                    # This allows the same brand to be retried for other dates
                    if "failed" in result:
                        for failed_brand in result["failed"]:
                            failed_brand_date_pairs.add((failed_brand, date))
                            logger.info(f"⏭️ Marked {failed_brand} for {date} as failed (will skip this specific brand-date pair in future)")
                except Exception as e:
                    logger.error(f"❌ Error processing transaction reports for {date}: {str(e)}")
                    transaction_results[date] = {"success": False, "total": 0, "successful": 0, "failed": date_brands, "details": {"error": str(e)}}
                    # Track all brand-date pairs as failed for this date
                    for brand in date_brands:
                        failed_brand_date_pairs.add((brand, date))
        else:
            transaction_results = {}
            logger.info(f"⏭️ Skipping Transaction download - all brands failed in previous downloads")
        
        # Timer 2.3: Transaction List Download Time - End
        transaction_download_end_time = time.time()
        transaction_download_time = transaction_download_end_time - transaction_download_start_time
        logger.info(f"⏱️ [TIMER] 2.3 Transaction List: {transaction_download_time:.2f}s")
        
        results["transaction"] = {"success": all(r.get("success", False) for r in transaction_results.values()) if transaction_results else False, "date_results": transaction_results}
        
        # Timer 2: Download Phase Time - End
        download_phase_end_time = time.time()
        download_phase_time = download_phase_end_time - download_phase_start_time
        logger.info(f"⏱️ [TIMER] 2. Download Phase: {download_phase_time:.2f}s")
        
        # Only upload for successful brands (deduplicate to avoid processing same brand multiple times)
        successful_brands = list(set([b for b in brands if b not in failed_brands]))
        
        # Timer 3: Upload Phase Time - Start
        upload_phase_start_time = time.time()
        
        upload_success = False
        if successful_brands:
            # Create brand-date map for successful brands only
            successful_brand_date_map = {brand: brand_date_map[brand] for brand in successful_brands if brand in brand_date_map}
            upload_success = await upload_bank_reports_to_google_sheets(successful_brand_date_map, successful_brands, sheet_name)
        else:
            logger.warning(f"⏭️ Skipping upload - all brands failed downloads")
        
        # Timer 3: Upload Phase Time - End
        upload_phase_end_time = time.time()
        upload_phase_time = upload_phase_end_time - upload_phase_start_time
        logger.info(f"⏱️ [TIMER] 3. Upload Phase: {upload_phase_time:.2f}s")
        
        balance_validation_results = {}
        expenses_validation_results = {}
        
        # Timer 4: Validation Phase Time - Start
        validation_phase_start_time = time.time()
        
        if upload_success and successful_brands:
            try:
                # Collect all brand-date pairs for concurrent processing
                brand_date_pairs = []
                for brand_name in successful_brands:
                    if brand_name in BRAND_TO_SHEET_MAP:
                        date_value = brand_date_map.get(brand_name)
                        if isinstance(date_value, list):
                            for brand_date in date_value:
                                brand_date_pairs.append((brand_name, brand_date, True))  # True = multiple dates
                        else:
                            brand_date = date_value
                            brand_date_pairs.append((brand_name, brand_date, False))  # False = single date
                
                if brand_date_pairs:
                    # Process all validations concurrently with semaphore limit
                    semaphore = asyncio.Semaphore(10)  # Max 5 concurrent validations
                    
                    async def validate_single_brand_date(brand_name: str, brand_date: str, has_multiple_dates: bool):
                        """Validate both balance and expenses for a single brand-date pair"""
                        async with semaphore:
                            try:
                                # Run balance and expenses validation in parallel
                                balance_task = check_balance_validation_for_brand(brand_name, brand_date)
                                expenses_task = get_expenses_errors_for_brand_async(brand_name, brand_date)
                                
                                balance_result, expenses_errors = await asyncio.gather(
                                    balance_task, expenses_task, return_exceptions=True
                                )
                                
                                # Handle exceptions
                                if isinstance(balance_result, Exception):
                                    logger.error(f"❌ Balance validation failed for {brand_name} {brand_date}: {balance_result}")
                                    balance_result = {
                                        "opening_balance": {"is_valid": False, "error": str(balance_result)},
                                        "daily_balance": {"is_valid": False, "error": str(balance_result)}
                                    }
                                
                                if isinstance(expenses_errors, Exception):
                                    logger.error(f"❌ Expenses validation failed for {brand_name} {brand_date}: {expenses_errors}")
                                    expenses_errors = []
                                
                                # Determine result key (use composite key if multiple dates per brand, else simple key)
                                result_key = f"{brand_name}_{brand_date}" if has_multiple_dates else brand_name
                                
                                balance_validation_results[result_key] = balance_result
                                expenses_validation_results[result_key] = {
                                    "success": True,
                                    "is_valid": len(expenses_errors) == 0,
                                    "expenses_errors": expenses_errors
                                }
                                
                                # Check for failures and send Telegram alert if needed
                                opening_failed = not balance_result.get("opening_balance", {}).get("is_valid", True)
                                daily_failed = not balance_result.get("daily_balance", {}).get("is_valid", True)
                                expenses_failed = len(expenses_errors) > 0
                                
                                if opening_failed or daily_failed or expenses_failed:
                                    # Build detailed Telegram alert message (same as original, without interactive button)
                                    message_lines = [
                                        "🚨 DAILY REPORT ALERT",
                                        f"📅 Date: {brand_date}",
                                        f"🏢 BRAND: {brand_name}",
                                        "",
                                        "━━━━━━━━━━━━━━━━━━━━",
                                        ""
                                    ]
                                    
                                    # Opening Balance Issues
                                    if opening_failed:
                                        opening_balance_result = balance_result.get("opening_balance", {})
                                        message_lines.extend([
                                            "🔥 OPENING BALANCE ISSUE:",
                                            f"• Result: {opening_balance_result.get('cell_value', 'FALSE')}",
                                        ])
                                        if opening_balance_result.get("error"):
                                            message_lines.append(f"• Error: {opening_balance_result['error']}")
                                        if opening_balance_result.get("actual") is not None and opening_balance_result.get("expected") is not None:
                                            message_lines.extend([
                                                f"• Actual: {opening_balance_result['actual']:.2f}",
                                                f"• Expected: {opening_balance_result['expected']:.2f}",
                                                f"• Difference: {opening_balance_result.get('difference', 0):.2f}"
                                            ])
                                        message_lines.append("")
                                    
                                    # Daily Balance Issues
                                    if daily_failed:
                                        daily_balance_result = balance_result.get("daily_balance", {})
                                        message_lines.extend([
                                            "🚨 DAILY BALANCE ISSUE:",
                                            f"• Result: {daily_balance_result.get('cell_value', 'FALSE')}",
                                        ])
                                        if daily_balance_result.get("error"):
                                            message_lines.append(f"• Error: {daily_balance_result['error']}")
                                        if daily_balance_result.get("actual") is not None and daily_balance_result.get("expected") is not None:
                                            message_lines.extend([
                                                f"• Actual: {daily_balance_result['actual']:.2f}",
                                                f"• Expected: {daily_balance_result['expected']:.2f}",
                                                f"• Difference: {daily_balance_result.get('difference', 0):.2f}"
                                            ])
                                        message_lines.append("")
                                    
                                    # Expenses Validation Errors
                                    if expenses_failed:
                                        error_count = len(expenses_errors)
                                        message_lines.append(f"❌ EXPENSES VALIDATION ERRORS ({error_count} found):")
                                        message_lines.append("")
                                        
                                        # Group errors by type for better readability
                                        for idx, error in enumerate(expenses_errors[:15], 1):  # Show first 15 errors
                                            if error.get("error_type") == "transaction_cost_rounding_validation":
                                                message_lines.extend([
                                                    f"Error {idx}:",
                                                    f"• Row: {error['row']}",
                                                    f"• Category: {error['category']}",
                                                    f"• Amount: {error['amount_out']}",
                                                    f"• Issue: Amount outside ±0.05 range should be Gateway Charges",
                                                    ""
                                                ])
                                            elif error.get("error_type") == "category_to_remark_validation":
                                                message_lines.extend([
                                                    f"Error {idx}:",
                                                    f"• Row: {error['row']}",
                                                    f"• Category: {error['category']}",
                                                    f"• Remark: {error.get('remark', 'N/A')}",
                                                    f"• Expected: {error.get('expected', 'N/A')}",
                                                    ""
                                                ])
                                            elif 'error' in error:
                                                message_lines.extend([
                                                    f"Error {idx}:",
                                                    f"• {error['error']}",
                                                    ""
                                                ])
                                            else:
                                                message_lines.extend([
                                                    f"Error {idx}:",
                                                    f"• Row: {error.get('row', 'N/A')}",
                                                    f"• Category: {error.get('category', 'N/A')}",
                                                    f"• Remark: {error.get('remark', 'N/A')}",
                                                    f"• Expected: {error.get('expected', 'N/A')}",
                                                    ""
                                                ])
                                        
                                        if error_count > 15:
                                            message_lines.append(f"_... and {error_count - 15} more errors_")
                                            message_lines.append("")
                                    
                                    message_lines.extend([
                                        "━━━━━━━━━━━━━━━━━━━━",
                                        "⚠️ Please review these issues."
                                    ])
                                    
                                    message = "\n".join(message_lines)
                                    send_simple_telegram_message(message)
                                
                                return True
                            except Exception as e:
                                logger.error(f"❌ Error validating {brand_name} {brand_date}: {e}")
                                # Store error results
                                result_key = f"{brand_name}_{brand_date}" if has_multiple_dates else brand_name
                                balance_validation_results[result_key] = {
                                    "opening_balance": {"is_valid": False, "error": str(e)},
                                    "daily_balance": {"is_valid": False, "error": str(e)}
                                }
                                expenses_validation_results[result_key] = {
                                    "success": False,
                                    "is_valid": False,
                                    "expenses_errors": []
                                }
                                return False
                    
                    # Create tasks for all brand-date pairs
                    tasks = [validate_single_brand_date(brand_name, brand_date, has_multiple) for brand_name, brand_date, has_multiple in brand_date_pairs]
                    
                    # Execute all validations concurrently
                    logger.info(f"🔄 Processing {len(tasks)} brand-date validations concurrently (limit: 5)")
                    validation_gather_results = await asyncio.gather(*tasks, return_exceptions=True)
                    
                    # Count successes
                    success_count = sum(1 for r in validation_gather_results if r is True)
                    logger.info(f"✅ Validation completed: {success_count}/{len(tasks)} brand-date pairs processed successfully")
                    
            except Exception as e:
                logger.error(f"❌ Error during concurrent validation: {e}")
        
        # Timer 4: Validation Phase Time - End
        validation_phase_end_time = time.time()
        validation_phase_time = validation_phase_end_time - validation_phase_start_time
        logger.info(f"⏱️ [TIMER] 4. Validation Phase: {validation_phase_time:.2f}s")
        
        # Only update checkboxes for successfully processed brands (use per-brand days)
        if upload_success and successful_brands:
            try:
                # Collect all brand-day pairs for batch update
                successful_brand_day_pairs = []
                successful_brands_for_coloring = []
                successful_days_for_coloring = []
                
                for brand_name in successful_brands:
                    days = brand_day_map.get(brand_name, [])
                    # Handle both single day (int) and list of days
                    if isinstance(days, list):
                        for day in days:
                            successful_brand_day_pairs.append({"brand": brand_name, "day": day})
                            successful_brands_for_coloring.append(brand_name)
                            successful_days_for_coloring.append(day)
                    elif days:
                        # Single day (int)
                        successful_brand_day_pairs.append({"brand": brand_name, "day": days})
                        successful_brands_for_coloring.append(brand_name)
                        successful_days_for_coloring.append(days)
                
                # Batch update all checkboxes in one API call
                if successful_brand_day_pairs:
                    update_daily_report_checkboxes_batch(successful_brand_day_pairs, sheet_name)
                
                # Batch clear colors for all successful brands (group by day)
                if successful_brands_for_coloring:
                    # Group brands by day for batch coloring
                    from collections import defaultdict
                    day_brands_map = defaultdict(list)
                    for brand, day in zip(successful_brands_for_coloring, successful_days_for_coloring):
                        day_brands_map[day].append(brand)
                    
                    # Clear colors for each day's brands in batch
                    for day, brands in day_brands_map.items():
                        # Deduplicate brands for this day
                        unique_brands = list(set(brands))
                        color_checkbox_cells_batch(unique_brands, day, "clear", DAILY_REPORT_CHECKLIST_COL_START, sheet_name)
                    
                if failed_brands:
                    logger.info(f"⏭️ Skipping checkbox update for failed brands: {', '.join(failed_brands)}")
                    # Color failed brands red (use per-brand days, batch by day)
                    from collections import defaultdict
                    failed_day_brands_map = defaultdict(list)
                    
                    for brand_name in failed_brands:
                        days = brand_day_map.get(brand_name, [])
                        # Handle both single day (int) and list of days
                        if isinstance(days, list):
                            for day in days:
                                failed_day_brands_map[day].append(brand_name)
                        elif days:
                            failed_day_brands_map[days].append(brand_name)
                    
                    # Batch color failed brands red (group by day)
                    for day, brands in failed_day_brands_map.items():
                        unique_brands = list(set(brands))
                        color_checkbox_cells_batch(unique_brands, day, "red", DAILY_REPORT_CHECKLIST_COL_START, sheet_name)
                
            except Exception as e:
                logger.error(f"❌ Error updating master sheet checkboxes: {e}")
        
        return {
            "success": all(result.get("success", False) for result in results.values()) and upload_success,
            "brand_date_pairs": brand_date_pairs,
            "brands": brands,
            "results": results,
            "upload_success": upload_success,
            "balance_validation": balance_validation_results,
            "expenses_validation": expenses_validation_results
        }
        
    finally:
        await client.close()

async def upload_bank_reports_to_google_sheets(brand_date_map: dict, checked_brands: list = None, sheet_name: str = None) -> bool:
    # brand_date_map = {"Brand1": "2025-12-25", "Brand2": "2025-12-26", ...}
    try:
        # Timer 3.1: Bank Report Upload Time - Start
        bank_upload_start_time = time.time()
        
        results = await process_reports_directory(brand_date_map=brand_date_map, checked_brands=checked_brands, sheet_name=sheet_name)
        
        # Timer 3.1: Bank Report Upload Time - End
        bank_upload_end_time = time.time()
        bank_upload_time = bank_upload_end_time - bank_upload_start_time
        logger.info(f"⏱️ [TIMER] 3.1 Bank Report Upload: {bank_upload_time:.2f}s")
        
        if not results:
            return False
        
        successful = sum(1 for success in results.values() if success)
        total = len(results)
        
        # Timer 3.2: BO Data Upload Time - Start
        bo_upload_start_time = time.time()
        
        bo_success = await process_bo_data_for_date_multiple(brand_date_map, checked_brands)
        
        # Timer 3.2: BO Data Upload Time - End
        bo_upload_end_time = time.time()
        bo_upload_time = bo_upload_end_time - bo_upload_start_time
        logger.info(f"⏱️ [TIMER] 3.2 BO Data Upload: {bo_upload_time:.2f}s")
        
        # Timer 3.3: Sales Upload Time - Start
        sales_upload_start_time = time.time()
        
        sales_unclaim_success = await process_sales_unclaim_claim_for_date_multiple(brand_date_map, checked_brands)
        
        # Timer 3.3: Sales Upload Time - End
        sales_upload_end_time = time.time()
        sales_upload_time = sales_upload_end_time - sales_upload_start_time
        logger.info(f"⏱️ [TIMER] 3.3 Sales Upload: {sales_upload_time:.2f}s")
        
        return successful == total and bo_success and sales_unclaim_success
            
    except Exception as e:
        logger.error(f"❌ Error during Google Sheets upload: {e}")
        return False

def generate_summary_report(results, report_date):
    print("\n" + "="*80)
    print("📊 COMPREHENSIVE SUMMARY REPORT")
    print("="*80)
    
    processed_brands = set()
    for day_result in results.values():
        if isinstance(day_result, dict) and day_result.get("brands"):
            processed_brands.update(day_result["brands"])
    
    all_brands = sorted(list(processed_brands))
    
    total_brands = len(all_brands)
    total_reports = total_brands * 3
    
    print(f"📅 Report Date: {report_date}")
    print(f"🏢 Total Brands: {total_brands}")
    print(f"💰 Total Currencies: {total_brands}")
    
    successful_reports = 0
    no_data_reports = 0
    missing_reports = 0
    
    for brand_name in all_brands:
        print(f"\n🏷️  BRAND: {brand_name}")
        
        brand_success = False
        
        for day_result in results.values():
            if isinstance(day_result, dict) and day_result.get("success") and brand_name in day_result.get("brands", []):
                brand_success = True
                break
        
        if brand_success:
            print(f"   💰 Bank Report: ✅ SUCCESS")
            print(f"   💰 Expenses Report: ✅ SUCCESS")
            print(f"   💰 Transaction List: ✅ SUCCESS")
            successful_reports += 3
        else:
            print(f"   💰 Bank Report: ❌ MISSING")
            print(f"   💰 Expenses Report: ❌ MISSING")
            print(f"   💰 Transaction List: ❌ MISSING")
            missing_reports += 3
    
    print("-" * 80)
    print(f"📋 Total Reports Processed: {total_reports}")
    print(f"✅ Successful: {successful_reports}")
    print(f"⚠️  No Data: {no_data_reports}")
    print(f"❌ Missing: {missing_reports}")

async def main(args=None):
    global MONITORING_ENABLED
    MONITORING_ENABLED = False
    
    # Get bot number, workflow type, and assignments from args
    bot_number = args.bot_number if args and hasattr(args, 'bot_number') else None
    workflow_type = args.workflow if args and hasattr(args, 'workflow') else None
    my_assignments = args.my_assignments if args and hasattr(args, 'my_assignments') else None
    
    # Timer 1: Workflow Total Time
    workflow_start_time = time.time()
    
    report_date = datetime.now().strftime("%Y-%m-%d")
    
    # Track which sheet(s) were processed for heartbeat update
    processed_sheets = set()
    
    # Handle workflow routing
    if workflow_type == 'daily':
        # Daily workflow: Get checked brands from master sheet
        # If multi-bot mode (has assignments), use filtered function
        if my_assignments:
            logger.info(f"🤖 Multi-bot mode: Using filtered brands for bot assignments")
            checked_brands = get_my_checked_brands(my_assignments)
        else:
            checked_brands = get_checked_brands_from_master_sheet()
        checked_expenses_brands = []
    elif workflow_type == 'expenses':
        # Expenses workflow: Only process expenses
        checked_brands = []
        checked_expenses_brands = get_checked_expenses_brands_from_master_sheet()
    else:
        # No workflow specified: process both (backward compatible)
        # If multi-bot mode, use filtered function for daily brands
        if my_assignments:
            logger.info(f"🤖 Multi-bot mode: Using filtered brands for bot assignments")
            checked_brands = get_my_checked_brands(my_assignments)
        else:
            checked_brands = get_checked_brands_from_master_sheet()
        checked_expenses_brands = get_checked_expenses_brands_from_master_sheet()
    
    if checked_brands:
        logger.info(f"✅ Found {len(checked_brands)} brands checked in Daily Report checklist")
        
        # Initialize brand mappings from the sheet where brands were found
        try:
            # Get the sheet name from the first checked brand
            first_brand_sheet = checked_brands[0].get("month_sheet")
            if first_brand_sheet:
                config.initialize_brand_mappings(sheet_name=first_brand_sheet)
                logger.info(f"🗂️ Initialized brand mappings from sheet: {first_brand_sheet}")
            else:
                config.initialize_brand_mappings()
                logger.info(f"🗂️ Initialized brand mappings from default sheet")
        except Exception as mapping_error:
            logger.error(f"❌ Failed to initialize brand mappings: {mapping_error}")
    
    if checked_brands:
        logger.info("📊 Starting Daily Report workflow...")
        
        # Create brand-date pairs (respecting month boundaries)
        all_brand_date_pairs = []
        
        current_date = datetime.now()
        current_month = current_date.month
        current_year = current_date.year
        
        for checked in checked_brands:
            day = checked["day"]
            brand = checked["brand"]
            month_sheet = checked["month_sheet"]
            
            if brand not in BRAND_TO_SHEET_MAP:
                logger.warning(f"⚠️ Brand {brand} not found in BRAND_TO_SHEET_MAP, skipping...")
                continue
            
            # Track which sheet this brand is from
            processed_sheets.add(month_sheet)
            
            current_month_abbrev = MONTH_ABBREV[current_month]
            if current_month_abbrev in month_sheet:
                actual_year = current_year
                actual_month = current_month
            else:
                if current_month == 1:
                    actual_year = current_year - 1
                    actual_month = 12
                else:
                    actual_year = current_year
                    actual_month = current_month - 1
            
            try:
                actual_date = datetime(actual_year, actual_month, day).strftime("%Y-%m-%d")
                all_brand_date_pairs.append({
                    "brand": brand,
                    "date": actual_date,
                    "sheet_name": month_sheet
                })
            except ValueError:
                continue
        
        if not all_brand_date_pairs:
            logger.warning(f"⚠️ No valid brand-date pairs created from {len(checked_brands)} checked brands. All brands were skipped.")
            daily_report_success = False
        else:
            all_results = {}
            
            # Group by system AND month_sheet (to respect month boundaries)
            system_month_groups = {}
            for pair in all_brand_date_pairs:
                system = get_system_for_brand(pair["brand"])
                month_sheet = pair["sheet_name"]
                key = (system, month_sheet)
                if key not in system_month_groups:
                    system_month_groups[key] = []
                system_month_groups[key].append(pair)
            
            # Process each system-month group separately
            overall_batch_idx = 0
            for (system_name, month_sheet), pairs in system_month_groups.items():
                if not pairs:
                    continue
                
                logger.info(f"📊 Processing {len(pairs)} {system_name} brands from {month_sheet}")
                
                # Initialize brand mappings for this month sheet
                try:
                    config.initialize_brand_mappings(sheet_name=month_sheet)
                    logger.info(f"🗂️ Using brand mappings from sheet: {config.CURRENT_BRAND_MAPPING_SHEET}")
                except Exception as mapping_error:
                    logger.error(f"❌ Failed to load brand mappings for sheet {month_sheet}: {mapping_error}")
                    continue
                
                # Create batches of 10 brand-date pairs
                batch_size = 10
                batches = [pairs[i:i + batch_size] for i in range(0, len(pairs), batch_size)]
                
                for batch_idx, batch_pairs in enumerate(batches, 1):
                    overall_batch_idx += 1
                    batch_brands = [pair["brand"] for pair in batch_pairs]
                    batch_dates = [pair["date"] for pair in batch_pairs]
                    dates_str = ", ".join(sorted(set(batch_dates)))
                    logger.info(f"🔄 Processing {system_name} batch {batch_idx}/{len(batches)} ({month_sheet}): {batch_brands} (dates: {dates_str})")
                    
                    # Update status dashboard when batch starts
                    try:
                        brands_text = ", ".join(batch_brands)
                        remaining_daily = get_checked_brands_from_master_sheet()
                        remaining_expenses = get_checked_expenses_brands_from_master_sheet()
                        total_remaining = len(remaining_daily) + len(remaining_expenses)
                        currently_processing = len(batch_brands)
                        pending_count = total_remaining - currently_processing
                        pending_text = f"{pending_count} brands" if pending_count > 0 else ""
                        update_bot_status_dashboard(
                            "🟡 Processing",
                            "Daily Report",
                            brands_text,
                            dates_str,
                            pending_text,
                            month_sheet,
                            bot_number
                        )
                    except Exception as e:
                        logger.debug(f"⚠️ Could not update status dashboard: {e}")
                    
                    original_brand_map = BRAND_TO_BRANCH_MAP.copy()
                    
                    filtered_brand_map = {}
                    for pair in batch_pairs:
                        brand = pair["brand"]
                        if brand in BRAND_TO_BRANCH_MAP:
                            system_branch_mapping = get_system_branch_mapping(system_name)
                            if brand in system_branch_mapping:
                                filtered_brand_map[brand] = system_branch_mapping[brand]
                            else:
                                filtered_brand_map[brand] = BRAND_TO_BRANCH_MAP[brand]
                        else:
                            logger.warning(f"⚠️ Brand {brand} not found in BRAND_TO_BRANCH_MAP")
                    
                    config.BRAND_TO_BRANCH_MAP = filtered_brand_map
                    
                    # Color each brand's checkbox yellow BEFORE processing starts (batch operation)
                    try:
                        # Group brands by day for batch coloring
                        day_brands_map = defaultdict(list)
                        for pair in batch_pairs:
                            date_obj = datetime.strptime(pair["date"], "%Y-%m-%d")
                            day = date_obj.day
                            day_brands_map[day].append(pair["brand"])
                        
                        # Batch color all brands for each day
                        for day, brands in day_brands_map.items():
                            unique_brands = list(set(brands))
                            color_checkbox_cells_batch(unique_brands, day, "yellow", DAILY_REPORT_CHECKLIST_COL_START, month_sheet)
                    except Exception as e:
                        logger.warning(f"⚠️ Could not color checkboxes yellow: {e}")
                    
                    # Get bot account from config.py if bot_number is available
                    bot_account = None
                    if args and hasattr(args, 'bot_number') and args.bot_number:
                        from config import get_bot_account
                        bot_account = get_bot_account(args.bot_number)
                    elif args and hasattr(args, 'username') and args.username:
                        # Fallback for backward compatibility (manual runs)
                        bot_account = {
                            "username": args.username,
                            "password": args.password,
                            "system": args.system,
                            "otp_url": getattr(args, 'otp_url', None)
                        }
                    batch_results = await process_date_reports(batch_pairs, month_sheet, bot_account=bot_account)
                    
                    # Store results (group by date for compatibility)
                    batch_dates = sorted(set([pair["date"] for pair in batch_pairs]))
                    for date in batch_dates:
                        if date not in all_results:
                            all_results[date] = {"success": True, "batches": []}
                        all_results[date]["batches"].append({
                            "batch_number": overall_batch_idx,
                            "system": system_name,
                            "brands": batch_brands,
                            "results": batch_results
                        })
                    
                    # Restore original brand map for next batch
                    config.BRAND_TO_BRANCH_MAP = original_brand_map
                    
                    logger.info(f"✅ Completed {system_name} batch {batch_idx}/{len(batches)} ({month_sheet})")
                    
                    # Update status dashboard after batch completes
                    try:
                        remaining_daily = get_checked_brands_from_master_sheet()
                        remaining_expenses = get_checked_expenses_brands_from_master_sheet()
                        pending_count = len(remaining_daily) + len(remaining_expenses)
                        
                        if pending_count == 0:
                            # All batches done, update to idle
                            update_bot_status_dashboard("🟢 Running", "Idle", "", "", "", month_sheet, bot_number)
                        else:
                            # More to process, keep processing status
                            pending_text = f"{pending_count} brands"
                            update_bot_status_dashboard("🟡 Processing", "Daily Report", "", "", pending_text, month_sheet, bot_number)
                    except Exception as e:
                        logger.debug(f"⚠️ Could not update status dashboard: {e}")
                
                config.BRAND_TO_BRANCH_MAP = original_brand_map
                
                generate_summary_report(all_results, report_date)
                
                # Update bot summary if needed
                if bot_number:
                    _update_bot_summary_if_needed()
                
                daily_report_success = True
                
                if daily_report_success and checked_brands:
                    try:
                        remaining_daily = get_checked_brands_from_master_sheet()
                        if not remaining_daily:
                            send_simple_telegram_message("✅ All checked Daily Reports completed.")
                    except Exception as notify_error:
                        logger.error(f"❌ Error sending daily completion notification: {notify_error}")
    
    if checked_expenses_brands:
        logger.info("📊 Starting Expenses Report workflow...")
        logger.info(f"✅ Found {len(checked_expenses_brands)} checked expenses brands")
        
        # Initialize brand mappings if not already done
        if not checked_brands:  # Only initialize if not already done for daily workflow
            try:
                first_expense_sheet = checked_expenses_brands[0].get("month_sheet")
                if first_expense_sheet:
                    config.initialize_brand_mappings(sheet_name=first_expense_sheet)
                    logger.info(f"🗂️ Initialized brand mappings from sheet: {first_expense_sheet}")
                else:
                    config.initialize_brand_mappings()
                    logger.info(f"🗂️ Initialized brand mappings from default sheet")
            except Exception as mapping_error:
                logger.error(f"❌ Failed to initialize brand mappings: {mapping_error}")
        
        expenses_date_to_brands = defaultdict(list)
        
        current_date = datetime.now()
        current_month = current_date.month
        current_year = current_date.year
        
        for checked in checked_expenses_brands:
            day = checked["day"]
            brand = checked["brand"]
            month_sheet = checked["month_sheet"]
            
            # Track which sheet this brand is from
            processed_sheets.add(month_sheet)
            
            current_month_abbrev = MONTH_ABBREV[current_month]
            if current_month_abbrev in month_sheet:
                actual_year = current_year
                actual_month = current_month
            else:
                if current_month == 1:
                    actual_year = current_year - 1
                    actual_month = 12
                else:
                    actual_year = current_year
                    actual_month = current_month - 1
            
            try:
                actual_date = datetime(actual_year, actual_month, day).strftime("%Y-%m-%d")
                expenses_date_to_brands[actual_date].append(checked)
            except ValueError:
                logger.warning(f"⚠️ Invalid date: {actual_year}-{actual_month}-{day} for brand {brand}")
                continue
        
        for target_date, expenses_brands in sorted(expenses_date_to_brands.items()):
            brand_names = [checked["brand"] for checked in expenses_brands]
            sheet_names = [checked["month_sheet"] for checked in expenses_brands]
            sheet_name = sheet_names[0] if sheet_names else None
            
            # Group brands by workflow_type first, then by system
            workflow_groups = {}
            for checked in expenses_brands:
                workflow_type = checked.get("workflow_type", "team")
                if workflow_type not in workflow_groups:
                    workflow_groups[workflow_type] = []
                workflow_groups[workflow_type].append(checked)
            
            # Process each workflow type separately
            for workflow_type, workflow_brands in workflow_groups.items():
                workflow_brand_names = [b["brand"] for b in workflow_brands]
                
                # Group by system within each workflow type
                system_groups = {}
                for brand in workflow_brand_names:
                    system = get_system_for_brand(brand)
                    if system not in system_groups:
                        system_groups[system] = []
                    system_groups[system].append(brand)
            
                # Process each system separately
                for system_name, system_brand_names in system_groups.items():
                    if not system_brand_names:
                        continue
                    
                    workflow_label = "TEAM" if workflow_type == "team" else "HQ USD"
                    logger.info(f"📊 Processing {len(system_brand_names)} {system_name} brands for {workflow_label} Expenses Report on {target_date}")
                    
                    # Batch brands within the same system (10 brands per batch)
                    batch_size = 10
                    system_batches = [system_brand_names[i:i + batch_size] for i in range(0, len(system_brand_names), batch_size)]
                    
                    for batch_idx, brand_batch in enumerate(system_batches, 1):
                        logger.info(f"🔄 Processing {workflow_label} Expenses batch {batch_idx}/{len(system_batches)} for {system_name} system ({len(brand_batch)} brands)")
                        
                        # Update status dashboard when expenses batch starts
                        try:
                            # Show ALL processing brands
                            brands_text = ", ".join(brand_batch)
                            workflow_name = f"Expenses Report ({workflow_label})"
                            # Calculate pending: total remaining - currently processing
                            remaining_daily = get_checked_brands_from_master_sheet()
                            remaining_expenses = get_checked_expenses_brands_from_master_sheet()
                            total_remaining = len(remaining_daily) + len(remaining_expenses)
                            currently_processing = len(brand_batch)
                            pending_count = total_remaining - currently_processing
                            pending_text = f"{pending_count} brands" if pending_count > 0 else ""
                            update_bot_status_dashboard(
                                "🟡 Processing",
                                workflow_name,
                                brands_text,
                                target_date,
                                pending_text,
                                sheet_name,
                                bot_number
                            )
                        except Exception as e:
                            logger.debug(f"⚠️ Could not update status dashboard: {e}")
                        
                        # Color all brands yellow BEFORE processing starts
                        try:
                            date_obj = datetime.strptime(target_date, "%Y-%m-%d")
                            day = date_obj.day
                            
                            # Use correct column based on workflow type
                            if workflow_type == "usd":
                                col_start = EXPENSES_REPORT_USD_CHECKLIST_COL_START
                            else:
                                col_start = EXPENSES_REPORT_CHECKLIST_COL_START
                            
                            color_checkbox_cells_batch(brand_batch, day, "yellow", col_start, sheet_name)
                        except Exception as e:
                            logger.warning(f"⚠️ Could not color {workflow_label} expenses checkboxes yellow: {e}")
                        
                        try:
                            # Get bot account from config.py if bot_number is available
                            bot_account = None
                            if args and hasattr(args, 'bot_number') and args.bot_number:
                                from config import get_bot_account
                                bot_account = get_bot_account(args.bot_number)
                            elif args and hasattr(args, 'username') and args.username:
                                # Fallback for backward compatibility (manual runs)
                                bot_account = {
                                    "username": args.username,
                                    "password": args.password,
                                    "system": args.system,
                                    "otp_url": getattr(args, 'otp_url', None)
                                }
                            client = await create_client_for_brands(brand_batch, bot_account=bot_account)
                            login_success = await client.login(DEFAULT_BRANCH_ID)
                            
                            if login_success:
                                original_brand_map = BRAND_TO_BRANCH_MAP.copy()
                                
                                filtered_brand_map = {}
                                for brand in brand_batch:
                                    if brand in BRAND_TO_BRANCH_MAP:
                                        system_branch_mapping = get_system_branch_mapping(system_name)
                                        if brand in system_branch_mapping:
                                            filtered_brand_map[brand] = system_branch_mapping[brand]
                                        else:
                                            filtered_brand_map[brand] = BRAND_TO_BRANCH_MAP[brand]
                                    else:
                                        logger.warning(f"⚠️ Brand {brand} not found in BRAND_TO_BRANCH_MAP")
                                
                                config.BRAND_TO_BRANCH_MAP = filtered_brand_map
                                client.system_branch_mapping = filtered_brand_map
                                
                                # Set workflow type for expenses download
                                client.expenses_workflow_type = workflow_type
                                
                                expenses_result = await client.run("expenses", target_date, "all")
                                
                                config.BRAND_TO_BRANCH_MAP = original_brand_map
                                
                                await client.close()
                            else:
                                logger.error(f"❌ Failed to authenticate for {system_name} {workflow_label} expenses batch {batch_idx} on {target_date}")
                                
                        except Exception as e:
                            logger.error(f"❌ Error downloading {system_name} {workflow_label} expenses batch {batch_idx} for {target_date}: {e}")
            
                
                # Upload expenses for this workflow type
                from google_sheets_uploader import process_expenses_reports_for_date
                expenses_success = await process_expenses_reports_for_date(target_date, workflow_brands)
            
                # Update status dashboard after expenses batch completes
                try:
                    remaining_daily = get_checked_brands_from_master_sheet()
                    remaining_expenses = get_checked_expenses_brands_from_master_sheet()
                    if not remaining_daily and not remaining_expenses:
                        # All done, update to idle
                        update_bot_status_dashboard("🟢 Running", "Idle", "", "", "", sheet_name, bot_number)
                    else:
                        # More to process, keep processing status
                        pending_count = len(remaining_daily) + len(remaining_expenses)
                        pending_text = f"{pending_count} brands" if pending_count > 0 else ""
                        update_bot_status_dashboard("🟡 Processing", f"Expenses Report ({workflow_label})", "", "", pending_text, sheet_name, bot_number)
                    # Update summary if needed
                    if bot_number:
                        _update_bot_summary_if_needed()
                except Exception as e:
                    logger.debug(f"⚠️ Could not update status dashboard: {e}")
            
                # Update checkboxes for this workflow type
                if expenses_success and workflow_brands:
                    try:
                        date_obj = datetime.strptime(target_date, "%Y-%m-%d")
                        day = date_obj.day
                        
                        # Collect all brand-day pairs for batch update
                        expenses_brand_day_pairs = []
                        expenses_brands_for_coloring = []
                        
                        for brand_info in workflow_brands:
                            brand_name = brand_info["brand"]
                            month_sheet = brand_info["month_sheet"]
                            
                            expenses_brand_day_pairs.append({"brand": brand_name, "day": day})
                            expenses_brands_for_coloring.append(brand_name)
                        
                        # Batch update all expenses checkboxes in one API call
                        if expenses_brand_day_pairs:
                            # Get sheet_name from first brand (all should be same month sheet)
                            month_sheet = workflow_brands[0]["month_sheet"]
                            update_expenses_checkboxes_batch(expenses_brand_day_pairs, month_sheet, workflow_type)
                        
                        # Batch clear colors for all brands
                        if expenses_brands_for_coloring:
                            # Determine column start based on workflow type
                            if workflow_type == "usd":
                                col_start = EXPENSES_REPORT_USD_CHECKLIST_COL_START
                            else:
                                col_start = EXPENSES_REPORT_CHECKLIST_COL_START
                            
                            # Deduplicate brands
                            unique_brands = list(set(expenses_brands_for_coloring))
                            month_sheet = workflow_brands[0]["month_sheet"]
                            color_checkbox_cells_batch(unique_brands, day, "clear", col_start, month_sheet)
                            
                    except Exception as e:
                        logger.error(f"❌ Error updating {workflow_label} expenses checkboxes for {target_date}: {e}")
                elif workflow_brands:
                    # Color failed brands red (batch operation)
                    try:
                        date_obj = datetime.strptime(target_date, "%Y-%m-%d")
                        day = date_obj.day
                        
                        # Collect all failed brands for batch coloring
                        failed_brands = [brand_info["brand"] for brand_info in workflow_brands]
                        
                        if failed_brands:
                            # Determine column start based on workflow type
                            if workflow_type == "usd":
                                col_start = EXPENSES_REPORT_USD_CHECKLIST_COL_START
                            else:
                                col_start = EXPENSES_REPORT_CHECKLIST_COL_START
                            
                            # Deduplicate brands
                            unique_brands = list(set(failed_brands))
                            month_sheet = workflow_brands[0]["month_sheet"]
                            color_checkbox_cells_batch(unique_brands, day, "red", col_start, month_sheet)
                    except Exception as e:
                        logger.warning(f"⚠️ Could not color failed {workflow_label} expenses checkboxes: {e}")
            
            all_expenses_dates = list(expenses_date_to_brands.keys())
            if target_date != all_expenses_dates[-1]:
                delay = random.uniform(1, 3)
                await asyncio.sleep(delay)
    
        if checked_expenses_brands:
            try:
                remaining_expenses = get_checked_expenses_brands_from_master_sheet()
                if not remaining_expenses:
                    send_simple_telegram_message("✅ All checked Expenses Reports completed.")
            except Exception as notify_error:
                logger.error(f"❌ Error sending expenses completion notification: {notify_error}")
    
    
    daily_success = False
    expenses_success = False
    
    if checked_brands and 'all_results' in locals():
        daily_success = any(
            day_result.get("success", False) 
            for day_result in all_results.values() 
            if isinstance(day_result, dict)
        )
    elif 'daily_report_success' in locals():
        daily_success = daily_report_success
    elif checked_brands:
        daily_success = True  # If we have checked brands, assume daily reports succeeded
    
    if checked_expenses_brands:
        expenses_success = True
    
    overall_success = daily_success or expenses_success
    
    # Timer 1: Workflow Total Time - End
    workflow_end_time = time.time()
    workflow_total_time = workflow_end_time - workflow_start_time
    logger.info(f"⏱️ [TIMER] 1. Workflow Total: {workflow_total_time:.2f}s")
    
    # Update bot status and heartbeat at workflow completion
    if bot_number:
        update_bot_status_dashboard(
            "🟢 Running", "Idle", "", "", "", None, bot_number
        )
        # Non-fatal heartbeat update - use the sheet(s) that were actually processed
        # Update summary if needed
        _update_bot_summary_if_needed()
    
    return overall_success

def start_checklist_monitoring(my_assignments=None, bot_number=None, bot_account=None, workflow_type=None):
    """Start continuous monitoring loop
    
    Args:
        my_assignments: Bot assignment rules (for multi-bot mode)
        bot_number: Bot number (for multi-bot mode)
        bot_account: Bot credentials (for multi-bot mode)
        workflow_type: 'daily', 'expenses', or None (both)
    """
    def monitoring_loop():
        global MONITORING_ENABLED
        while True:
            try:
                logger.cycle_separator()

                if not MONITORING_ENABLED:
                    time.sleep(30)
                    continue
                
                # Check for checked brands based on workflow type
                if my_assignments:
                    # Multi-bot mode (Bots 1-4): get only MY checked brands for daily workflow
                    checked_brands = get_my_checked_brands(my_assignments)
                    checked_expenses_brands = []  # Daily workflow only
                elif workflow_type == 'expenses':
                    # Expenses-only mode (Bot 5): ONLY check expenses, ignore daily
                    checked_brands = []
                    checked_expenses_brands = get_checked_expenses_brands_from_master_sheet()
                else:
                    # Backward compatible: check BOTH (old single-bot mode)
                    checked_brands = get_checked_brands_from_master_sheet()
                    checked_expenses_brands = get_checked_expenses_brands_from_master_sheet()
                
                # Update status dashboard when idle (no checked brands)
                if not checked_brands and not checked_expenses_brands:
                    try:
                        from config import get_master_sheet_name
                        current_sheet = get_master_sheet_name()
                        if bot_number:
                            update_bot_status_dashboard("🟢 Running", "Idle", "", "", "", current_sheet, bot_number)
                        else:
                            update_bot_status_dashboard("🟢 Running", "Idle", "", "", "", current_sheet)
                    except Exception as e:
                        logger.debug(f"⚠️ Could not update status dashboard: {e}")
                
                if checked_brands or checked_expenses_brands:
                    # Identify which sheets have checked brands
                    sheets_with_brands = set()
                    for brand in checked_brands:
                        sheets_with_brands.add(brand.get("month_sheet"))
                    for brand in checked_expenses_brands:
                        sheets_with_brands.add(brand.get("month_sheet"))
                    
                    # Load mappings from sheets that have checked brands
                    if sheets_with_brands:
                        primary_sheet = list(sheets_with_brands)[0]
                        logger.info(f"📋 Loading mappings from sheet: {primary_sheet}")
                        config.initialize_brand_mappings(primary_sheet)
                    else:
                        config.initialize_brand_mappings()
                    
                    MONITORING_ENABLED = False
                    logger.info(f"🚀 Starting workflow - Daily: {len(checked_brands)}, Expenses: {len(checked_expenses_brands)}")
                    
                    # Update status dashboard when workflow starts
                    try:
                        from config import get_master_sheet_name
                        primary_sheet = list(sheets_with_brands)[0] if sheets_with_brands else get_master_sheet_name()
                        
                        # Build workflow text based on what's being processed
                        if workflow_type == 'expenses':
                            workflow_text = f"Expenses: {len(checked_expenses_brands)}"
                        elif checked_brands and checked_expenses_brands:
                            workflow_text = f"Daily: {len(checked_brands)}, Expenses: {len(checked_expenses_brands)}"
                        elif checked_brands:
                            workflow_text = f"Daily: {len(checked_brands)}"
                        else:
                            workflow_text = f"Expenses: {len(checked_expenses_brands)}"
                        
                        pending_count = len(checked_brands) + len(checked_expenses_brands)
                        pending_text = f"{pending_count} brands" if pending_count > 0 else ""
                        if bot_number:
                            update_bot_status_dashboard("🟡 Processing", workflow_text, "", "", pending_text, primary_sheet, bot_number)
                        else:
                            update_bot_status_dashboard("🟡 Processing", workflow_text, "", "", pending_text, primary_sheet)
                    except Exception as e:
                        logger.debug(f"⚠️ Could not update status dashboard: {e}")
                    
                    # Build args for main() function
                    class Args:
                        def __init__(self):
                            # Determine workflow based on what was checked
                            if workflow_type == 'expenses':
                                # Expenses-only bot: always use expenses workflow
                                self.workflow = 'expenses'
                            elif checked_brands:
                                # Daily brands found: use daily workflow
                                self.workflow = 'daily'
                            else:
                                # Only expenses brands: use expenses workflow
                                self.workflow = 'expenses'
                            
                            self.bot_number = bot_number
                            self.brands = None  # Not used anymore
                            self.username = bot_account.get("username") if bot_account else None
                            self.password = bot_account.get("password") if bot_account else None
                            self.system = bot_account.get("system") if bot_account else None
                            self.otp_url = bot_account.get("otp_url") if bot_account else None
                            self.my_assignments = my_assignments  # Pass bot assignments to workflow
                    
                    args = Args()
                    
                    try:
                        success = asyncio.run(main(args))
                        if success:
                            logger.info(f"✅ Workflow completed successfully")
                        else:
                            logger.warning(f"⚠️ Workflow completed but returned False - check logs above for details")
                    except Exception as e:
                        logger.error(f"❌ Error in workflow: {e}")
                    finally:
                        MONITORING_ENABLED = True
                        # Update status dashboard when workflow ends
                        try:
                            from config import get_master_sheet_name
                            primary_sheet = list(sheets_with_brands)[0] if sheets_with_brands else get_master_sheet_name()
                            # Check if there are still pending brands
                            if my_assignments:
                                # Multi-bot mode (Bots 1-4)
                                remaining_daily = get_my_checked_brands(my_assignments)
                                remaining_expenses = []
                            elif workflow_type == 'expenses':
                                # Expenses-only mode (Bot 5)
                                remaining_daily = []
                                remaining_expenses = get_checked_expenses_brands_from_master_sheet()
                            else:
                                # Backward compatible: check both
                                remaining_daily = get_checked_brands_from_master_sheet()
                                remaining_expenses = get_checked_expenses_brands_from_master_sheet()
                            
                            if not remaining_daily and not remaining_expenses:
                                if bot_number:
                                    update_bot_status_dashboard("🟢 Running", "Idle", "", "", "", primary_sheet, bot_number)
                                else:
                                    update_bot_status_dashboard("🟢 Running", "Idle", "", "", "", primary_sheet)
                            else:
                                pending_count = len(remaining_daily) + len(remaining_expenses)
                                pending_text = f"{pending_count} brands"
                                if bot_number:
                                    update_bot_status_dashboard("🟢 Running", "Idle", "", "", pending_text, primary_sheet, bot_number)
                                else:
                                    update_bot_status_dashboard("🟢 Running", "Idle", "", "", pending_text, primary_sheet)
                        except Exception as e:
                            logger.debug(f"⚠️ Could not update status dashboard: {e}")
                
                time.sleep(5 * 60)
                
            except Exception as e:
                logger.error(f"❌ Error in monitoring loop: {e}")
                time.sleep(60)
    
    monitoring_thread = threading.Thread(target=monitoring_loop, daemon=True)
    monitoring_thread.start()

if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description='Account Automation Bot')
    parser.add_argument('--workflow', type=str, choices=['daily', 'expenses'], 
                       help='Workflow type: daily or expenses')
    parser.add_argument('--bot-number', type=int, help='Bot number (1-5)')
    parser.add_argument('--assignments', type=str, help='Bot assignment rules (e.g., THB-1:16|MYR-1)')
    parser.add_argument('--username', type=str, help='Bot account username')
    parser.add_argument('--password', type=str, help='Bot account password')
    parser.add_argument('--system', type=str, help='Bot account system')
    parser.add_argument('--otp-url', type=str, help='Bot account OTP URL')
    args = parser.parse_args()
    
    # Initialize logger with bot number if provided
    log_path = LOGS_DIR
    bot_number = args.bot_number if args.bot_number else None
    workflow_type = args.workflow if args.workflow else None
    logger = Logger(log_path, bot_number=bot_number, workflow_type=workflow_type).get_logger()
    
    # If workflow provided, start continuous monitoring
    if args.workflow:
        # Initialize service account manager for this bot
        if args.bot_number:
            from service_account_manager import initialize_service_account_manager_for_bot
            initialize_service_account_manager_for_bot(args.bot_number)
        else:
            initialize_service_account_manager()
        
        # Get assignments: from CLI if provided, otherwise read from BOT STATUS sheet
        my_assignments = None
        if args.assignments:
            # Parse assignments from CLI (backward compatibility)
            my_assignments = parse_assignments(args.assignments)
            logger.info(f"🤖 Bot {args.bot_number} starting with assignments: {args.assignments}")
        elif args.bot_number and args.workflow == "daily":
            # Read assignments from BOT STATUS sheet
            from config import read_bot_status_sheet
            my_assignments = read_bot_status_sheet(args.bot_number)
            if my_assignments:
                assignments_str = "|".join([a["split"] + (f":{a['amount']}" if "amount" in a else "") for a in my_assignments])
                logger.info(f"🤖 Bot {args.bot_number} starting with assignments from BOT STATUS: {assignments_str}")
            else:
                logger.warning(f"⚠️ Bot {args.bot_number} has no assignments in BOT STATUS sheet")
        
        # Get bot credentials from config.py (more secure than CLI args)
        from config import get_bot_account
        bot_account = get_bot_account(args.bot_number) if args.bot_number else None
        
        # Start continuous monitoring with assignments and workflow type
        start_checklist_monitoring(
            my_assignments=my_assignments,
            bot_number=args.bot_number,
            bot_account=bot_account,
            workflow_type=args.workflow  # Critical: Pass workflow type to ensure Bot 5 only checks expenses
        )
        
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            logger.info("⏹️ Stopping bot...")
        sys.exit(0)
    else:
        # Backward compatible or expenses workflow: run monitoring loop without assignments
        if args.workflow == 'expenses' and args.bot_number:
            # Bot 5 (Expenses workflow): Initialize with bot-specific service accounts
            from service_account_manager import initialize_service_account_manager_for_bot
            initialize_service_account_manager_for_bot(args.bot_number)
            logger.info(f"🤖 Bot {args.bot_number} starting expenses workflow monitoring...")
            
            # Get bot credentials
            from config import get_bot_account
            bot_account = get_bot_account(args.bot_number)
            
            start_checklist_monitoring(
                my_assignments=None,
                bot_number=args.bot_number,
                bot_account=bot_account,
                workflow_type='expenses'  # Only check expenses checklist
            )
            
            try:
                threading.Event().wait()
            except KeyboardInterrupt:
                logger.info(f"⏹️ Stopping Bot {args.bot_number}...")
            sys.exit(0)
        else:
            # Backward compatible: check both workflows
            initialize_service_account_manager()
            start_checklist_monitoring()
            
            try:
                threading.Event().wait()
            except KeyboardInterrupt:
                logger.info("⏹️ Stopping application...")
            sys.exit(0)