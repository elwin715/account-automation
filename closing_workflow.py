import asyncio
import os
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional, Tuple
from pathlib import Path

import gspread

from config import (
    CLOSING_LOGS_DIR,
    CLOSING_SHEET_ID,
    CLOSING_BOT_ACCOUNT,
    CLOSING_SERVICE_ACCOUNTS,
    DEFAULT_BRANCH_ID,
    get_master_sheet_name,
    get_previous_month_sheet_name,
    get_column_index,
    find_header_row
)
from download_report import ReportDownloadClient
from logger import Logger
from service_account_manager import ServiceAccountManager

# =========================
# LOGGING
# =========================

log_path = CLOSING_LOGS_DIR
logger = Logger(str(log_path), bot_number=None, workflow_type="closing").get_logger()

# =========================
# CONFIGURATION
# =========================

# Column positions (0-indexed)
COLUMN_I_CHECKLIST = 8  # Column I
COLUMN_V_CHECKLIST = 23  # Column X
COLUMN_AF_CHECKLIST = 33  # Column AH

# Date range cells
START_DATE_CELL = "B1"
END_DATE_CELL = "B2"
FOLLOW_DATE_RANGE_CELL = "B3"

# Concurrency control
BANK_REPORT_SEMAPHORE_LIMIT = 10  # Limit concurrent Bank Report downloads
TRANSACTION_LIST_SEMAPHORE_LIMIT = 5  # Limit concurrent Transaction List downloads

# =========================
# HELPER FUNCTIONS
# =========================

def get_closing_sheet_name() -> str:
    """Get current month sheet name (same logic as daily report)"""
    return get_master_sheet_name()

def get_date_range_from_sheet(worksheet) -> Tuple[str, str]:
    """Read date range from CLOSING sheet
    
    Returns:
        (start_date, end_date) in format "YYYY-MM-DD"
    """
    try:
        # Read checkbox (B3)
        follow_date_range = worksheet.acell(FOLLOW_DATE_RANGE_CELL).value
        
        if follow_date_range and str(follow_date_range).upper() == "TRUE":
            # Use provided dates
            start_date_str = worksheet.acell(START_DATE_CELL).value
            end_date_str = worksheet.acell(END_DATE_CELL).value
            
            # Parse dates (assuming format like "01/01/2026" or "2026-01-01")
            try:
                if "/" in start_date_str:
                    start_date = datetime.strptime(start_date_str, "%d/%m/%Y")
                else:
                    start_date = datetime.strptime(start_date_str, "%Y-%m-%d")
                
                if "/" in end_date_str:
                    end_date = datetime.strptime(end_date_str, "%d/%m/%Y")
                else:
                    end_date = datetime.strptime(end_date_str, "%Y-%m-%d")
                
                return start_date.strftime("%Y-%m-%d"), end_date.strftime("%Y-%m-%d")
            except ValueError as e:
                logger.error(f"❌ Error parsing dates: {e}")
                raise
        else:
            # Use last whole month
            today = datetime.now()
            if today.month == 1:
                last_month = 12
                last_year = today.year - 1
            else:
                last_month = today.month - 1
                last_year = today.year
            
            start_date = datetime(last_year, last_month, 1)
            # Get last day of month
            if last_month == 12:
                end_date = datetime(last_year + 1, 1, 1) - timedelta(days=1)
            else:
                end_date = datetime(last_year, last_month + 1, 1) - timedelta(days=1)
            
            return start_date.strftime("%Y-%m-%d"), end_date.strftime("%Y-%m-%d")
            
    except Exception as e:
        logger.error(f"❌ Error reading date range: {e}")
        raise

def get_checked_brands_from_column(worksheet, checklist_col: int, sheet_name: str) -> List[Dict[str, Any]]:
    """Read checked brands from a specific checklist column
    
    Args:
        worksheet: Google Sheets worksheet
        checklist_col: Column index (0-indexed) for checklist
        sheet_name: Sheet name for logging
    
    Returns:
        List of dicts with brand info: [{"brand": "2FT", "row": 8, "branch_id": 6, ...}, ...]
    """
    try:
        all_data = worksheet.get_all_values()
        
        # Find header row
        expected_headers = ["BRAND (SHORT)", "BRANCH ID"]
        header_row_idx = find_header_row(all_data, expected_headers)
        headers = all_data[header_row_idx]
        
        brand_short_col = get_column_index(headers, "BRAND (SHORT)")
        branch_id_col = get_column_index(headers, "BRANCH ID")
        branch_bank_id_col = get_column_index(headers, "BRANCH BANK ID")
        branch_bank_id_hq_currency_col = get_column_index(headers, "BRANCH BANK ID (HQ CURRENCY)")
        branch_bank_id_hq_usd_col = get_column_index(headers, "BRANCH BANK ID (HQ USD)")
        currency_id_col = get_column_index(headers, "CURRENCY ID")
        
        checked_brands = []
        data_rows = all_data[header_row_idx + 1:]
        
        for row_idx, row in enumerate(data_rows):
            max_col_needed = max(brand_short_col, branch_id_col, checklist_col)
            if branch_bank_id_col is not None:
                max_col_needed = max(max_col_needed, branch_bank_id_col)
            if branch_bank_id_hq_currency_col is not None:
                max_col_needed = max(max_col_needed, branch_bank_id_hq_currency_col)
            if branch_bank_id_hq_usd_col is not None:
                max_col_needed = max(max_col_needed, branch_bank_id_hq_usd_col)
            if len(row) <= max_col_needed:
                continue
            
            # Check if checkbox is checked
            checkbox_value = row[checklist_col].strip().upper() if row[checklist_col] else ""
            if checkbox_value != "TRUE":
                continue
            
            brand_short = row[brand_short_col].strip() if row[brand_short_col] else ""
            branch_id_str = row[branch_id_col].strip() if row[branch_id_col] else ""
            branch_bank_id_str = row[branch_bank_id_col].strip() if branch_bank_id_col is not None and row[branch_bank_id_col] else ""
            branch_bank_id_hq_currency_str = row[branch_bank_id_hq_currency_col].strip() if branch_bank_id_hq_currency_col is not None and row[branch_bank_id_hq_currency_col] else ""
            branch_bank_id_hq_usd_str = row[branch_bank_id_hq_usd_col].strip() if branch_bank_id_hq_usd_col is not None and row[branch_bank_id_hq_usd_col] else ""
            currency_id_str = row[currency_id_col].strip() if row[currency_id_col] else ""
            
            if not brand_short or not branch_id_str:
                continue
            
            try:
                branch_id = int(branch_id_str)
                branch_bank_id = int(branch_bank_id_str) if branch_bank_id_str else None
                branch_bank_id_hq_currency = int(branch_bank_id_hq_currency_str) if branch_bank_id_hq_currency_str else None
                branch_bank_id_hq_usd = int(branch_bank_id_hq_usd_str) if branch_bank_id_hq_usd_str else None
                currency_id = int(currency_id_str) if currency_id_str else None
                
                checked_brands.append({
                    "brand": brand_short,
                    "row": header_row_idx + 2 + row_idx,  # +2 because header is 0-indexed and we start from row 1
                    "branch_id": branch_id,
                    "branch_bank_id": branch_bank_id,  # Original BRANCH BANK ID (Column F)
                    "branch_bank_id_hq_currency": branch_bank_id_hq_currency,  # Column G
                    "branch_bank_id_hq_usd": branch_bank_id_hq_usd,  # Column H
                    "currency_id": currency_id
                })
            except ValueError:
                continue
        
        logger.info(f"✅ Found {len(checked_brands)} checked brands from column {checklist_col + 1} in {sheet_name}")
        return checked_brands
        
    except Exception as e:
        logger.error(f"❌ Error reading checked brands from column {checklist_col}: {e}")
        return []

# =========================
# REUSABLE HELPER FUNCTIONS
# =========================

async def highlight_brands_yellow(worksheet, brands: List[Dict[str, Any]], checklist_column: str):
    """Color all brands yellow (processing) - batch operation"""
    if not brands:
        return
    
    try:
        format_updates = []
        for brand_info in brands:
            row = brand_info["row"]
            format_updates.append({
                'range': f'{checklist_column}{row}',
                'format': {'backgroundColor': {'red': 1.0, 'green': 1.0, 'blue': 0.0}}
            })
        
        if format_updates:
            worksheet.batch_format(format_updates)
            logger.info(f"✅ Highlighted {len(format_updates)} brand(s) yellow (processing)")
    except Exception as e:
        logger.warning(f"⚠️ Could not color brands yellow: {e}")

async def highlight_brands_red(worksheet, failed_brands: List[Dict[str, Any]], checklist_column: str):
    """Color failed brands red (batch)"""
    if not failed_brands:
        return
    
    try:
        format_updates = []
        for brand_info in failed_brands:
            row = brand_info["row"]
            format_updates.append({
                'range': f'{checklist_column}{row}',
                'format': {'backgroundColor': {'red': 1.0, 'green': 0.0, 'blue': 0.0}}
            })
        
        if format_updates:
            worksheet.batch_format(format_updates)
            logger.info(f"✅ Highlighted {len(format_updates)} failed brand(s) red")
    except Exception as e:
        logger.warning(f"⚠️ Could not color failed brands red: {e}")

async def uncheck_and_unhighlight_brands(worksheet, successful_brands: List[Dict[str, Any]], checklist_column: str, task_name: str = ""):
    """Uncheck checkboxes and remove highlighting for successful brands"""
    if not successful_brands:
        return
    
    uncheck_updates = []
    format_updates = []
    
    for brand_info in successful_brands:
        row = brand_info["row"]
        uncheck_updates.append({
            'range': f'{checklist_column}{row}',
            'values': [[False]]
        })
        format_updates.append({
            'range': f'{checklist_column}{row}',
            'format': {'backgroundColor': {'red': 1.0, 'green': 1.0, 'blue': 1.0}}
        })
    
    if uncheck_updates:
        try:
            worksheet.batch_update(uncheck_updates)
            task_suffix = f" for {task_name}" if task_name else ""
            logger.info(f"✅ Unchecked {len(uncheck_updates)} successfully processed brand(s){task_suffix}")
        except Exception as e:
            logger.warning(f"⚠️ Could not uncheck checkboxes: {e}")
    
    if format_updates:
        try:
            worksheet.batch_format(format_updates)
            task_suffix = f" for {task_name}" if task_name else ""
            logger.info(f"✅ Un-highlighted {len(format_updates)} successfully processed brand(s){task_suffix}")
        except Exception as e:
            logger.warning(f"⚠️ Could not un-highlight cells: {e}")

async def batch_update_with_error_handling(worksheet, batch_updates: List[Dict], checked_brands: List[Dict[str, Any]], results: Dict, task_name: str = ""):
    """Perform batch update with error handling"""
    if not batch_updates:
        logger.warning("⚠️ No data to upload")
        return
    
    try:
        worksheet.batch_update(batch_updates)
        task_suffix = f" ({task_name})" if task_name else ""
        logger.info(f"✅ Batch updated {len(batch_updates)} cells for {len(checked_brands)} brand(s){task_suffix}")
    except Exception as e:
        logger.error(f"❌ Failed to batch update worksheet: {e}")
        # Mark all as failed if batch update fails
        for brand_info in checked_brands:
            if brand_info["brand"] not in results["failed"]:
                results["failed"].append(brand_info["brand"])
                results["success"] -= 1

async def relogin_client(client: ReportDownloadClient) -> bool:
    """Re-login to refresh the session after batch failures
    
    Returns:
        True if re-login successful, False otherwise
    """
    try:
        logger.info("🔄 Re-logging in to refresh session...")
        # Close current session
        await client.close()
        
        # Re-initialize and login
        client.__init__(
            system_name=CLOSING_BOT_ACCOUNT["system"],
            username=CLOSING_BOT_ACCOUNT["username"],
            password=CLOSING_BOT_ACCOUNT["password"],
            otp_url=CLOSING_BOT_ACCOUNT.get("otp_url")
        )
        
        if await client.login(DEFAULT_BRANCH_ID):
            logger.info("✅ Re-login successful, session refreshed")
            return True
        else:
            logger.error("❌ Re-login failed")
            return False
    except Exception as e:
        logger.error(f"❌ Error during re-login: {e}")
        return False

# =========================
# PART 1: COLUMN I TASK
# =========================

async def download_bank_report_totals(
    client: ReportDownloadClient,
    branch_id: str,
    start_date: str,
    end_date: str,
    brand_name: str
) -> Optional[Dict[str, float]]:
    """Download Bank Report for date range and extract totals from API response
    
    Returns:
        Dict with totals from API's tableTotal, or None if failed
        {
            "sales_in": float,
            "sales_in_count": float,
            "sales_out": float,
            "sales_out_count": float,
            "sales_unclaim_in": float,
            "sales_claim_out": float,
            "expenses_advanced_in": float,
            "expenses_advanced_out_wa": float
        }
    """
    try:
        from config import REQUEST_TIMEOUT
        # Import _mk_headers from download_report module
        import download_report
        
        # Build payload with date range
        payload = {
            "branch_id": str(branch_id),
            "page": 1,
            "paginate": 100,
            "sort": "id,desc",
            "limit": 1000,
            "status": [0, 1],  # Both active and pending
            "from_date": start_date,
            "to_date": end_date
        }
        
        # Get headers
        headers = download_report._mk_headers(
            client.session_cookies,
            referer=f"{client.system_config['base_url']}/",
            system_name=client.system_name
        )
        
        # Remove Cookie header - let httpx send from jar
        if "Cookie" in headers:
            del headers["Cookie"]
        
        logger.info(f"📥 Fetching Bank Report totals for {brand_name} (branch {branch_id}) from {start_date} to {end_date}")
        
        # Make API call
        response = await client.client.post(
            f"{client.system_config['base_url']}/api/report/bank-report",
            json=payload,
            headers=headers,
            timeout=REQUEST_TIMEOUT
        )
        
        if response.status_code != 200:
            logger.error(f"❌ Bank Report API failed for {brand_name}: {response.status_code}")
            return None
        
        data = response.json()
        
        # Check for authentication errors
        if isinstance(data, dict) and data.get('message') in ['The token has been blacklisted', 'Unauthenticated.']:
            logger.error(f"❌ Authentication error for {brand_name}")
            return None
        
        # Extract totals from tableTotal
        if 'data' not in data or 'tableTotal' not in data['data']:
            logger.error(f"❌ Invalid response structure for {brand_name}")
            return None
        
        table_total = data['data']['tableTotal']
        
        # Extract the fields we need
        totals = {
            "sales_in": float(table_total.get("sales_in", "0.00")),
            "sales_in_count": float(table_total.get("sales_in_count", "0")),
            "sales_out": float(table_total.get("sales_out", "0.00")),
            "sales_out_count": float(table_total.get("sales_out_count", "0")),
            "sales_unclaim_in": float(table_total.get("sales_unclaim_in", "0.00")),
            "sales_claim_out": float(table_total.get("sales_claim_out", "0.00")),
            "expenses_advanced_in": float(table_total.get("expenses_advanced_in", "0.00")),
            "expenses_advanced_out_wa": float(table_total.get("expenses_advanced_out_wa", "0.00"))
        }
        
        logger.info(f"✅ Extracted Bank Report totals for {brand_name}")
        return totals
        
    except Exception as e:
        logger.error(f"❌ Error fetching Bank Report totals for {brand_name}: {e}")
        return None

async def download_expenses_report_totals(
    client: ReportDownloadClient,
    branch_id: str,
    currency_id: Optional[int],
    start_date: str,
    end_date: str,
    brand_name: str,
) -> Optional[Dict[str, float]]:
    """Download Expenses Report totals for date range (refund cash + wrong transfer).

    Uses POST /api/bank/get-branch-bank-expenses-list with ``branch_id`` only (no branch_bank_id
    in the request). REFUND (CASH) is the sum of ``amount_in`` and WT the sum of ``amount_out``
    across all returned rows for that branch and category filter.

    Returns:
        {"refund_cash": float, "wrong_transfer": float} or None if the request failed.
    """
    REFUND_WA_CASH_CATEGORY_ID = 16
    REFUND_WT_CASH_CATEGORY_ID = 19
    WRONG_TRANSFER_CATEGORY_ID = 17

    try:
        from config import REQUEST_TIMEOUT
        import download_report

        if currency_id is None:
            logger.error(f"❌ Expenses report requires CURRENCY ID for {brand_name}; column D empty or invalid")
            return None

        headers = download_report._mk_headers(
            client.session_cookies,
            referer=f"{client.system_config['base_url']}/expenses-report",
            system_name=client.system_name,
        )
        if "Cookie" in headers:
            del headers["Cookie"]

        logger.info(
            f"📥 Fetching Expenses Report totals for {brand_name} (branch_id={branch_id}) "
            f"from {start_date} to {end_date}"
        )

        all_rows: List[Dict[str, Any]] = []
        page = 1
        last_page = 1

        while page <= last_page:
            payload = {
                "branch_id": str(branch_id),
                "category_id": [
                    REFUND_WA_CASH_CATEGORY_ID,
                    REFUND_WT_CASH_CATEGORY_ID,
                    WRONG_TRANSFER_CATEGORY_ID,
                ],
                "currency_id": int(currency_id),
                "from_date": start_date,
                "to_date": end_date,
                "page": page,
                "paginate": 100,
                "sort": "id,desc",
                "limit": 1000,
            }

            response = await client.client.post(
                f"{client.system_config['base_url']}/api/bank/get-branch-bank-expenses-list",
                json=payload,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )

            if response.status_code != 200:
                logger.error(
                    f"❌ Expenses Report API failed for {brand_name}: HTTP {response.status_code}"
                )
                if page == 1:
                    return None
                break

            data = response.json()

            if isinstance(data, dict) and data.get("message") in [
                "The token has been blacklisted",
                "Unauthenticated.",
            ]:
                logger.error(f"❌ Authentication error for {brand_name} (Expenses Report)")
                return None

            if not isinstance(data, dict):
                logger.error(f"❌ Invalid response type for {brand_name}: {type(data)}")
                if page == 1:
                    return None
                break

            status = data.get("status")
            success = data.get("success")
            if not status and success is not True:
                logger.error(f"❌ Expenses Report rejected for {brand_name}: status={status}")
                if page == 1:
                    return None
                break

            block = data.get("data")
            if not isinstance(block, dict):
                logger.error(f"❌ No data object for {brand_name} (Expenses Report)")
                if page == 1:
                    return None
                break

            page_rows = block.get("list", [])
            if not isinstance(page_rows, list):
                logger.warning(f"⚠️ 'list' is not an array for {brand_name}, using empty list")
                page_rows = []

            all_rows.extend(page_rows)

            pagination = block.get("pagination") or {}
            try:
                last_page = int(pagination.get("last_page", 1))
            except (TypeError, ValueError):
                last_page = 1

            page += 1

        refund_cash_total = 0.0
        wrong_transfer_total = 0.0

        for item in all_rows:
            ain = item.get("amount_in", "0") or "0"
            aout = item.get("amount_out", "0") or "0"
            try:
                refund_cash_total += float(str(ain).replace(",", ""))
                wrong_transfer_total += float(str(aout).replace(",", ""))
            except (TypeError, ValueError):
                continue

        totals = {
            "refund_cash": refund_cash_total,
            "wrong_transfer": wrong_transfer_total,
        }

        logger.info(
            f"✅ Expenses Report totals for {brand_name}: "
            f"Refund (cash in)={refund_cash_total}, WT (cash out)={wrong_transfer_total}"
        )
        return totals

    except Exception as e:
        logger.error(f"❌ Error fetching Expenses Report totals for {brand_name}: {e}")
        return None

async def _process_single_brand_column_g(
    client: ReportDownloadClient,
    brand_info: Dict[str, Any],
    start_date: str,
    end_date: str,
    bank_report_semaphore: asyncio.Semaphore,
    transaction_list_semaphore: asyncio.Semaphore
) -> Dict[str, Any]:
    """Process a single brand for Column G task (concurrent helper)"""
    brand = brand_info["brand"]
    branch_id = brand_info["branch_id"]
    currency_id = brand_info.get("currency_id")
    row = brand_info["row"]
    
    try:
        # Fetch both reports concurrently with separate semaphores
        async def _download_bank_report():
            async with bank_report_semaphore:
                return await download_bank_report_totals(client, str(branch_id), start_date, end_date, brand)
        
        async def _download_expenses_report():
            async with transaction_list_semaphore:
                return await download_expenses_report_totals(
                    client,
                    str(branch_id),
                    currency_id,
                    start_date,
                    end_date,
                    brand,
                )
        
        bank_totals, transaction_totals = await asyncio.gather(
            _download_bank_report(),
            _download_expenses_report(),
            return_exceptions=True
        )
        
        # Check for exceptions
        if isinstance(bank_totals, Exception):
            logger.error(f"❌ Error fetching Bank Report for {brand}: {bank_totals}")
            bank_totals = None
        if isinstance(transaction_totals, Exception):
            logger.error(f"❌ Error fetching Expenses Report for {brand}: {transaction_totals}")
            transaction_totals = None
        
        if not bank_totals:
            return {"brand": brand, "row": row, "status": "failed", "error": "Bank Report totals fetch failed", "batch_updates": None}
        
        if not transaction_totals:
            return {"brand": brand, "row": row, "status": "failed", "error": "Expenses Report totals fetch failed", "batch_updates": None}
        
        # Prepare upload data for columns J-S
        batch_updates = [
            {'range': f'J{row}', 'values': [[bank_totals.get("sales_in", 0.0)]]},
            {'range': f'K{row}', 'values': [[bank_totals.get("sales_in_count", 0.0)]]},
            {'range': f'L{row}', 'values': [[bank_totals.get("sales_out", 0.0)]]},
            {'range': f'M{row}', 'values': [[bank_totals.get("sales_out_count", 0.0)]]},
            {'range': f'N{row}', 'values': [[bank_totals.get("sales_unclaim_in", 0.0)]]},
            {'range': f'O{row}', 'values': [[bank_totals.get("sales_claim_out", 0.0)]]},
            {'range': f'P{row}', 'values': [[bank_totals.get("expenses_advanced_in", 0.0)]]},
            {'range': f'Q{row}', 'values': [[bank_totals.get("expenses_advanced_out_wa", 0.0)]]},
            {'range': f'R{row}', 'values': [[transaction_totals.get("refund_cash", 0.0)]]},
            {'range': f'S{row}', 'values': [[transaction_totals.get("wrong_transfer", 0.0)]]}
        ]
        
        logger.info(f"✅ Prepared upload data for {brand} to row {row}")
        return {"brand": brand, "row": row, "status": "success", "error": None, "batch_updates": batch_updates}
        
    except Exception as e:
        logger.error(f"❌ Error processing {brand}: {e}")
        return {"brand": brand, "row": row, "status": "failed", "error": str(e), "batch_updates": None}

async def process_column_g_task(
    worksheet,
    checked_brands: List[Dict[str, Any]],
    start_date: str,
    end_date: str,
    client: ReportDownloadClient
) -> Dict[str, Any]:
    """Process Column G task: Download and upload totals to J-S
    
    Returns:
        Dict with results: {"success": int, "failed": List[str], "details": Dict}
    """
    results = {"success": 0, "failed": [], "details": {}}
    
    # Create batches of 10 brands
    batch_size = 10
    batches = [checked_brands[i:i + batch_size] for i in range(0, len(checked_brands), batch_size)]
    
    # Map brand names to brand_info for easy lookup
    brand_info_map = {brand_info["brand"]: brand_info for brand_info in checked_brands}
    
    # Process each batch sequentially (highlight -> download -> upload -> uncheck)
    for batch_idx, batch_brands in enumerate(batches, 1):
        logger.info(f"🔄 Processing Column I batch {batch_idx}/{len(batches)}: {len(batch_brands)} brand(s)")
        
        # Step 1: Highlight this batch yellow
        await highlight_brands_yellow(worksheet, batch_brands, "I")
        
        # Step 2: Download data for brands in this batch concurrently
        bank_report_semaphore = asyncio.Semaphore(BANK_REPORT_SEMAPHORE_LIMIT)
        transaction_list_semaphore = asyncio.Semaphore(TRANSACTION_LIST_SEMAPHORE_LIMIT)
        brand_results = await asyncio.gather(*[
            _process_single_brand_column_g(client, brand_info, start_date, end_date, bank_report_semaphore, transaction_list_semaphore)
            for brand_info in batch_brands
        ])
        
        # Step 3: Collect batch updates and track results for this batch
        batch_updates = []
        successful_brands = []
        failed_brands = []
        
        for result in brand_results:
            brand = result["brand"]
            row = result["row"]
            
            if result["status"] == "success":
                batch_updates.extend(result["batch_updates"])
                results["success"] += 1
                results["details"][brand] = {"status": "success"}
                successful_brands.append({"brand": brand, "row": row})
            else:
                results["failed"].append(brand)
                results["details"][brand] = {"status": "failed", "error": result["error"]}
                failed_brands.append({"brand": brand, "row": row})
                # Store full brand_info for retry
                if brand in brand_info_map:
                    results.setdefault("failed_brand_infos", []).append(brand_info_map[brand])
        
        # Step 4: Upload data for this batch
        await batch_update_with_error_handling(worksheet, batch_updates, batch_brands, results, "Column I task")
        
        # Step 5: Highlight failed brands red for this batch
        if failed_brands:
            await highlight_brands_red(worksheet, failed_brands, "I")
        
        # Step 6: Uncheck and unhighlight successful brands for this batch
        await uncheck_and_unhighlight_brands(worksheet, successful_brands, "I", "Column I task")
        
        # Step 7: If there were failures and more batches to process, re-login to refresh session
        if failed_brands and batch_idx < len(batches):
            logger.info(f"⚠️ Batch {batch_idx} had {len(failed_brands)} failure(s), re-logging in before next batch...")
            if not await relogin_client(client):
                logger.warning("⚠️ Re-login failed, continuing with current session")
    
    return results

# =========================
# PART 2: COLUMN X TASK
# =========================

async def download_transaction_list_summary(
    client: ReportDownloadClient,
    branch_id: str,
    branch_bank_id: str,
    start_date: str,
    end_date: str,
    brand_name: str,
    account_type: str  # "HQ CURRENCY" or "HQ USD"
) -> Optional[Dict[str, float]]:
    """Download Transaction List summary (opening/closing balances) for date range
    
    Returns:
        Dict with opening and closing: {
            "opening": float,  # open_balance from summary
            "closing": float   # close_balance from summary
        }
        or None if failed
    """
    try:
        from config import REQUEST_TIMEOUT
        import download_report
        
        # Get headers
        headers = download_report._mk_headers(
            client.session_cookies,
            referer=f"{client.system_config['base_url']}/",
            system_name=client.system_name
        )
        
        # Remove Cookie header - let httpx send from jar
        if "Cookie" in headers:
            del headers["Cookie"]
        
        logger.info(f"📥 Fetching Transaction List summary for {brand_name} ({account_type}, branch_bank_id {branch_bank_id}) from {start_date} to {end_date}")
        
        # Build payload - same structure as transaction list, but we only need summary
        payload = {
            "branch_id": str(branch_id),
            "from_date": f"{start_date} 00:00:00",
            "to_date": f"{end_date} 23:59:59",
            "branch_bank_id": str(branch_bank_id),
            "page": 1,
            "paginate": 10,
            "sort": "id,desc",
            "limit": 1,  # Small limit since we only need summary
            "dropdown": [
                "active_branch_list", "branch_bank_currency", "trx_status",
                "category_name", "trx_type", "branch_bank_status",
                "all_branch_bank", "branch_bank_transaction_wa",
                "branch_bank_transaction_wt", "category_list",
                "branch_bank_trx_order_type", "duplicate_branch_bank"
            ]
        }
        
        response = await client.client.post(
            f"{client.system_config['base_url']}/api/bank/get-branch-bank-transaction-list",
            json=payload,
            headers=headers,
            timeout=REQUEST_TIMEOUT
        )
        
        if response.status_code != 200:
            logger.error(f"❌ Transaction List API failed for {brand_name} ({account_type}): {response.status_code}")
            return None
        
        data = response.json()
        
        # Check for authentication errors
        if isinstance(data, dict) and data.get('message') in ['The token has been blacklisted', 'Unauthenticated.']:
            logger.error(f"❌ Authentication error for {brand_name} ({account_type})")
            return None
        
        # Check response structure
        if not isinstance(data, dict):
            logger.error(f"❌ Invalid response type for {brand_name} ({account_type}): {type(data)}")
            return None
        
        # Check status
        status = data.get("status")
        if not status:
            error_msg = data.get("error", "Unknown error")
            logger.error(f"❌ Invalid response status for {brand_name} ({account_type}): {status}")
            logger.debug(f"   Error message: {error_msg}")
            logger.debug(f"   Full response: {data}")
            return None
        
        # Check if 'data' exists
        if "data" not in data:
            logger.error(f"❌ No 'data' key in response for {brand_name} ({account_type})")
            logger.debug(f"   Response keys: {list(data.keys())}")
            return None
        
        # Extract summary from data["data"]["summary"]
        if "summary" not in data["data"]:
            logger.error(f"❌ No 'summary' key in response for {brand_name} ({account_type})")
            logger.debug(f"   Data keys: {list(data['data'].keys())}")
            return None
        
        summary = data["data"]["summary"]
        if not isinstance(summary, dict):
            logger.error(f"❌ 'summary' is not a dict for {brand_name} ({account_type})")
            return None
        
        # Extract opening and closing balances
        opening = float(summary.get("open_balance", "0.0"))
        closing = float(summary.get("close_balance", "0.0"))
        
        result = {
            "opening": opening,
            "closing": closing
        }
        
        logger.info(f"✅ Extracted Transaction List summary for {brand_name} ({account_type}): Opening={opening}, Closing={closing}")
        return result
        
    except Exception as e:
        logger.error(f"❌ Error fetching Transaction List summary for {brand_name} ({account_type}): {e}")
        return None

async def _process_single_brand_column_x(
    client: ReportDownloadClient,
    brand_info: Dict[str, Any],
    start_date: str,
    end_date: str,
    transaction_list_semaphore: asyncio.Semaphore
) -> Dict[str, Any]:
    """Process a single brand for Column X task (concurrent helper)"""
    brand = brand_info["brand"]
    branch_id = brand_info["branch_id"]
    branch_bank_id_hq_currency = brand_info.get("branch_bank_id_hq_currency")
    branch_bank_id_hq_usd = brand_info.get("branch_bank_id_hq_usd")
    row = brand_info["row"]
    
    try:
        # Prepare download tasks with semaphore protection
        async def _download_hq_currency():
            if branch_bank_id_hq_currency:
                async with transaction_list_semaphore:
                    return await download_transaction_list_summary(
                        client, str(branch_id), str(branch_bank_id_hq_currency),
                        start_date, end_date, brand, "HQ CURRENCY"
                    )
            else:
                logger.warning(f"⚠️ No BRANCH BANK ID (HQ CURRENCY) for {brand}, skipping HQ CURRENCY...")
                return None
        
        async def _download_hq_usd():
            if branch_bank_id_hq_usd:
                async with transaction_list_semaphore:
                    return await download_transaction_list_summary(
                        client, str(branch_id), str(branch_bank_id_hq_usd),
                        start_date, end_date, brand, "HQ USD"
                    )
            else:
                logger.warning(f"⚠️ No BRANCH BANK ID (HQ USD) for {brand}, skipping HQ USD...")
                return None
        
        # Fetch both summaries concurrently (if both exist)
        hq_currency_data, hq_usd_data = await asyncio.gather(
            _download_hq_currency(), _download_hq_usd(), return_exceptions=True
        )
        if isinstance(hq_currency_data, Exception):
            logger.error(f"❌ Error fetching HQ CURRENCY for {brand}: {hq_currency_data}")
            hq_currency_data = None
        if isinstance(hq_usd_data, Exception):
            logger.error(f"❌ Error fetching HQ USD for {brand}: {hq_usd_data}")
            hq_usd_data = None
        
        # If both failed, mark as failed
        if not hq_currency_data and not hq_usd_data:
            return {"brand": brand, "row": row, "status": "failed", "error": "Both HQ CURRENCY and HQ USD summaries failed", "batch_updates": None}
        
        # Prepare upload data for columns Y-AB
        batch_updates = []
        if hq_currency_data:
            batch_updates.append({'range': f'Y{row}', 'values': [[hq_currency_data.get("opening", 0.0)]]})
            batch_updates.append({'range': f'Z{row}', 'values': [[hq_currency_data.get("closing", 0.0)]]})
        else:
            batch_updates.append({'range': f'Y{row}', 'values': [[0.0]]})
            batch_updates.append({'range': f'Z{row}', 'values': [[0.0]]})
        
        if hq_usd_data:
            batch_updates.append({'range': f'AA{row}', 'values': [[hq_usd_data.get("opening", 0.0)]]})
            batch_updates.append({'range': f'AB{row}', 'values': [[hq_usd_data.get("closing", 0.0)]]})
        else:
            batch_updates.append({'range': f'AA{row}', 'values': [[0.0]]})
            batch_updates.append({'range': f'AB{row}', 'values': [[0.0]]})
        
        logger.info(f"✅ Prepared upload data for {brand} to row {row}")
        return {
            "brand": brand,
            "row": row,
            "status": "success",
            "error": None,
            "batch_updates": batch_updates,
            "hq_currency": hq_currency_data is not None,
            "hq_usd": hq_usd_data is not None
        }
        
    except Exception as e:
        logger.error(f"❌ Error processing {brand}: {e}")
        return {"brand": brand, "row": row, "status": "failed", "error": str(e), "batch_updates": None}

async def process_column_x_task(
    worksheet,
    checked_brands: List[Dict[str, Any]],
    start_date: str,
    end_date: str,
    client: ReportDownloadClient
) -> Dict[str, Any]:
    """Process Column X task: Download Transaction List summary and upload opening/closing to Y-AB
    
    Returns:
        Dict with results: {"success": int, "failed": List[str], "details": Dict}
    """
    results = {"success": 0, "failed": [], "details": {}}
    
    # Create batches of 10 brands
    batch_size = 10
    batches = [checked_brands[i:i + batch_size] for i in range(0, len(checked_brands), batch_size)]
    
    # Map brand names to brand_info for easy lookup
    brand_info_map = {brand_info["brand"]: brand_info for brand_info in checked_brands}
    
    # Process each batch sequentially (highlight -> download -> upload -> uncheck)
    for batch_idx, batch_brands in enumerate(batches, 1):
        logger.info(f"🔄 Processing Column X batch {batch_idx}/{len(batches)}: {len(batch_brands)} brand(s)")
        
        # Step 1: Highlight this batch yellow
        await highlight_brands_yellow(worksheet, batch_brands, "X")
        
        # Step 2: Download data for brands in this batch concurrently
        transaction_list_semaphore = asyncio.Semaphore(TRANSACTION_LIST_SEMAPHORE_LIMIT)
        brand_results = await asyncio.gather(*[
            _process_single_brand_column_x(client, brand_info, start_date, end_date, transaction_list_semaphore)
            for brand_info in batch_brands
        ])
        
        # Step 3: Collect batch updates and track results for this batch
        batch_updates = []
        successful_brands = []
        failed_brands = []
        
        for result in brand_results:
            brand = result["brand"]
            row = result["row"]
            
            if result["status"] == "success":
                batch_updates.extend(result["batch_updates"])
                results["success"] += 1
                results["details"][brand] = {
                    "status": "success",
                    "hq_currency": result.get("hq_currency", False),
                    "hq_usd": result.get("hq_usd", False)
                }
                successful_brands.append({"brand": brand, "row": row})
            else:
                results["failed"].append(brand)
                results["details"][brand] = {"status": "failed", "error": result["error"]}
                failed_brands.append({"brand": brand, "row": row})
                # Store full brand_info for retry
                if brand in brand_info_map:
                    results.setdefault("failed_brand_infos", []).append(brand_info_map[brand])
        
        # Step 4: Upload data for this batch
        await batch_update_with_error_handling(worksheet, batch_updates, batch_brands, results, "Column X task")
        
        # Step 5: Highlight failed brands red for this batch
        if failed_brands:
            await highlight_brands_red(worksheet, failed_brands, "X")
        
        # Step 6: Uncheck and unhighlight successful brands for this batch
        await uncheck_and_unhighlight_brands(worksheet, successful_brands, "X", "Column X task")
        
        # Step 7: If there were failures and more batches to process, re-login to refresh session
        if failed_brands and batch_idx < len(batches):
            logger.info(f"⚠️ Batch {batch_idx} had {len(failed_brands)} failure(s), re-logging in before next batch...")
            if not await relogin_client(client):
                logger.warning("⚠️ Re-login failed, continuing with current session")
    
    return results

# =========================
# PART 3: COLUMN AH TASK
# =========================

async def download_bank_report_balances(
    client: ReportDownloadClient,
    branch_id: str,
    start_date: str,
    end_date: str,
    brand_name: str
) -> Optional[Dict[str, float]]:
    """Download Bank Report for date range and extract opening/closing balances from API response
    
    Returns:
        Dict with opening and closing balances: {
            "opening": float,
            "closing": float
        }
        or None if failed
    """
    try:
        from config import REQUEST_TIMEOUT
        import download_report
        
        # Build payload with date range (same as Part 1)
        payload = {
            "branch_id": str(branch_id),
            "page": 1,
            "paginate": 100,
            "sort": "id,desc",
            "limit": 1000,
            "status": [0, 1],  # Both active and pending
            "from_date": start_date,
            "to_date": end_date
        }
        
        # Get headers
        headers = download_report._mk_headers(
            client.session_cookies,
            referer=f"{client.system_config['base_url']}/",
            system_name=client.system_name
        )
        
        # Remove Cookie header - let httpx send from jar
        if "Cookie" in headers:
            del headers["Cookie"]
        
        logger.info(f"📥 Fetching Bank Report balances for {brand_name} (branch {branch_id}) from {start_date} to {end_date}")
        
        # Make API call
        response = await client.client.post(
            f"{client.system_config['base_url']}/api/report/bank-report",
            json=payload,
            headers=headers,
            timeout=REQUEST_TIMEOUT
        )
        
        if response.status_code != 200:
            logger.error(f"❌ Bank Report API failed for {brand_name}: {response.status_code}")
            return None
        
        data = response.json()
        
        # Check for authentication errors
        if isinstance(data, dict) and data.get('message') in ['The token has been blacklisted', 'Unauthenticated.']:
            logger.error(f"❌ Authentication error for {brand_name}")
            return None
        
        # Extract totals from tableTotal
        if 'data' not in data or 'tableTotal' not in data['data']:
            logger.error(f"❌ Invalid response structure for {brand_name}")
            return None
        
        table_total = data['data']['tableTotal']
        
        # Extract opening and closing balances
        balances = {
            "opening": float(table_total.get("opening", "0.00")),
            "closing": float(table_total.get("closing", "0.00"))
        }
        
        logger.info(f"✅ Extracted Bank Report balances for {brand_name}: Opening={balances['opening']}, Closing={balances['closing']}")
        return balances
        
    except Exception as e:
        logger.error(f"❌ Error fetching Bank Report balances for {brand_name}: {e}")
        return None

async def _process_single_brand_column_ah(
    client: ReportDownloadClient,
    brand_info: Dict[str, Any],
    start_date: str,
    end_date: str,
    bank_report_semaphore: asyncio.Semaphore
) -> Dict[str, Any]:
    """Process a single brand for Column AH task (concurrent helper)"""
    brand = brand_info["brand"]
    branch_id = brand_info["branch_id"]
    row = brand_info["row"]
    
    try:
        # Fetch Bank Report opening/closing balances directly from API with semaphore
        async with bank_report_semaphore:
            balances = await download_bank_report_balances(
                client, str(branch_id), start_date, end_date, brand
            )
        
        if not balances:
            return {"brand": brand, "row": row, "status": "failed", "error": "Bank Report balances fetch failed", "batch_updates": None}
        
        # Prepare upload data for columns AI-AJ
        batch_updates = [
            {'range': f'AI{row}', 'values': [[balances.get("opening", 0.0)]]},
            {'range': f'AJ{row}', 'values': [[balances.get("closing", 0.0)]]}
        ]
        
        logger.info(f"✅ Prepared upload data for {brand} to row {row}")
        return {"brand": brand, "row": row, "status": "success", "error": None, "batch_updates": batch_updates}
        
    except Exception as e:
        logger.error(f"❌ Error processing {brand}: {e}")
        return {"brand": brand, "row": row, "status": "failed", "error": str(e), "batch_updates": None}

async def process_column_ah_task(
    worksheet,
    checked_brands: List[Dict[str, Any]],
    start_date: str,
    end_date: str,
    client: ReportDownloadClient
) -> Dict[str, Any]:
    """Process Column AH task: Download Bank Report balances and upload opening/closing to AI-AJ
    
    Returns:
        Dict with results: {"success": int, "failed": List[str], "details": Dict}
    """
    results = {"success": 0, "failed": [], "details": {}}
    
    # Create batches of 10 brands
    batch_size = 10
    batches = [checked_brands[i:i + batch_size] for i in range(0, len(checked_brands), batch_size)]
    
    # Map brand names to brand_info for easy lookup
    brand_info_map = {brand_info["brand"]: brand_info for brand_info in checked_brands}
    
    # Process each batch sequentially (highlight -> download -> upload -> uncheck)
    for batch_idx, batch_brands in enumerate(batches, 1):
        logger.info(f"🔄 Processing Column AH batch {batch_idx}/{len(batches)}: {len(batch_brands)} brand(s)")
        
        # Step 1: Highlight this batch yellow
        await highlight_brands_yellow(worksheet, batch_brands, "AH")
        
        # Step 2: Download data for brands in this batch concurrently
        bank_report_semaphore = asyncio.Semaphore(BANK_REPORT_SEMAPHORE_LIMIT)
        brand_results = await asyncio.gather(*[
            _process_single_brand_column_ah(client, brand_info, start_date, end_date, bank_report_semaphore)
            for brand_info in batch_brands
        ])
        
        # Step 3: Collect batch updates and track results for this batch
        batch_updates = []
        successful_brands = []
        failed_brands = []
        
        for result in brand_results:
            brand = result["brand"]
            row = result["row"]
            
            if result["status"] == "success":
                batch_updates.extend(result["batch_updates"])
                results["success"] += 1
                results["details"][brand] = {"status": "success"}
                successful_brands.append({"brand": brand, "row": row})
            else:
                results["failed"].append(brand)
                results["details"][brand] = {"status": "failed", "error": result["error"]}
                failed_brands.append({"brand": brand, "row": row})
                # Store full brand_info for retry
                if brand in brand_info_map:
                    results.setdefault("failed_brand_infos", []).append(brand_info_map[brand])
        
        # Step 4: Upload data for this batch
        await batch_update_with_error_handling(worksheet, batch_updates, batch_brands, results, "Column AH task")
        
        # Step 5: Highlight failed brands red for this batch
        if failed_brands:
            await highlight_brands_red(worksheet, failed_brands, "AH")
        
        # Step 6: Uncheck and unhighlight successful brands for this batch
        await uncheck_and_unhighlight_brands(worksheet, successful_brands, "AH", "Column AH task")
        
        # Step 7: If there were failures and more batches to process, re-login to refresh session
        if failed_brands and batch_idx < len(batches):
            logger.info(f"⚠️ Batch {batch_idx} had {len(failed_brands)} failure(s), re-logging in before next batch...")
            if not await relogin_client(client):
                logger.warning("⚠️ Re-login failed, continuing with current session")
    
    return results

# =========================
# MAIN WORKFLOW
# =========================

async def main():
    """Main closing workflow"""
    try:
        logger.info("🚀 Starting Closing Workflow...")
        
        # Initialize service account manager
        # Resolve service account paths relative to project root (parent of Closing/)
        if CLOSING_SERVICE_ACCOUNTS:
            project_root = Path(__file__).parent
            resolved_accounts = [
                str(project_root / account_path) if not os.path.isabs(account_path) else account_path
                for account_path in CLOSING_SERVICE_ACCOUNTS
            ]
            manager = ServiceAccountManager(resolved_accounts)
        else:
            logger.error("❌ No service accounts configured for closing workflow")
            return
        
        # Get closing sheet
        def _get_closing_sheet(client):
            spreadsheet = client.open_by_key(CLOSING_SHEET_ID)
            sheet_name = get_closing_sheet_name()
            try:
                worksheet = spreadsheet.worksheet(sheet_name)
            except gspread.exceptions.WorksheetNotFound:
                # Try previous month
                sheet_name = get_previous_month_sheet_name()
                worksheet = spreadsheet.worksheet(sheet_name)
            return worksheet, sheet_name
        
        worksheet, sheet_name = manager.execute_with_failover(_get_closing_sheet)
        logger.info(f"📋 Using sheet: {sheet_name}")
        
        # Get date range
        start_date, end_date = get_date_range_from_sheet(worksheet)
        logger.info(f"📅 Date range: {start_date} to {end_date}")
        
        # Check for checked brands BEFORE logging in (no point logging in if no work to do)
        checked_brands_g = get_checked_brands_from_column(worksheet, COLUMN_I_CHECKLIST, sheet_name)
        checked_brands_x = get_checked_brands_from_column(worksheet, COLUMN_V_CHECKLIST, sheet_name)
        checked_brands_ah = get_checked_brands_from_column(worksheet, COLUMN_AF_CHECKLIST, sheet_name)
        
        # If no checked brands in any column, exit early
        if not checked_brands_g and not checked_brands_x and not checked_brands_ah:
            logger.info("ℹ️ No checked brands found in any column. Exiting without login.")
            return
        
        # Initialize download client (only if there's work to do)
        client = ReportDownloadClient(
            system_name=CLOSING_BOT_ACCOUNT["system"],
            username=CLOSING_BOT_ACCOUNT["username"],
            password=CLOSING_BOT_ACCOUNT["password"],
            otp_url=CLOSING_BOT_ACCOUNT.get("otp_url")
        )
        
        # Login
        if not await client.login(DEFAULT_BRANCH_ID):
            logger.error("❌ Login failed")
            return
        
        # Part 1: Column G task
        if checked_brands_g:
            logger.info(f"📊 Processing {len(checked_brands_g)} brands for Column G task...")
            results_g = await process_column_g_task(worksheet, checked_brands_g, start_date, end_date, client)
            logger.info(f"✅ Column G task completed: {results_g['success']} success, {len(results_g['failed'])} failed")
        else:
            logger.info("ℹ️ No checked brands found in Column G")
            results_g = {"failed": [], "failed_brand_infos": []}
        
        # Part 2: Column X task
        if checked_brands_x:
            logger.info(f"📊 Processing {len(checked_brands_x)} brands for Column X task...")
            results_x = await process_column_x_task(worksheet, checked_brands_x, start_date, end_date, client)
            logger.info(f"✅ Column X task completed: {results_x['success']} success, {len(results_x['failed'])} failed")
        else:
            logger.info("ℹ️ No checked brands found in Column X")
            results_x = {"failed": [], "failed_brand_infos": []}
        
        # Part 3: Column AH task
        if checked_brands_ah:
            logger.info(f"📊 Processing {len(checked_brands_ah)} brands for Column AH task...")
            results_ah = await process_column_ah_task(worksheet, checked_brands_ah, start_date, end_date, client)
            logger.info(f"✅ Column AH task completed: {results_ah['success']} success, {len(results_ah['failed'])} failed")
        else:
            logger.info("ℹ️ No checked brands found in Column AH")
            results_ah = {"failed": [], "failed_brand_infos": []}
        
        # Retry failed brands (second chance)
        failed_brand_infos_g = results_g.get("failed_brand_infos", [])
        failed_brand_infos_x = results_x.get("failed_brand_infos", [])
        failed_brand_infos_ah = results_ah.get("failed_brand_infos", [])
        
        total_failures = len(failed_brand_infos_g) + len(failed_brand_infos_x) + len(failed_brand_infos_ah)
        
        if total_failures > 0:
            logger.info(f"🔄 Retrying {total_failures} failed brand(s) across all workflows...")
            
            # Re-login for fresh session
            await client.close()
            client = ReportDownloadClient(
                system_name=CLOSING_BOT_ACCOUNT["system"],
                username=CLOSING_BOT_ACCOUNT["username"],
                password=CLOSING_BOT_ACCOUNT["password"],
                otp_url=CLOSING_BOT_ACCOUNT.get("otp_url")
            )
            
            if not await client.login(DEFAULT_BRANCH_ID):
                logger.error("❌ Re-login failed, skipping retry")
            else:
                logger.info("✅ Re-login successful, starting retry...")
                
                # Retry Column G task for failed brands
                if failed_brand_infos_g:
                    logger.info(f"🔄 Retrying {len(failed_brand_infos_g)} failed brand(s) for Column G task...")
                    retry_results_g = await process_column_g_task(worksheet, failed_brand_infos_g, start_date, end_date, client)
                    # Update original results
                    results_g["success"] += retry_results_g["success"]
                    # Remove brands that succeeded in retry from failed list
                    for brand in retry_results_g.get("failed", []):
                        if brand in results_g["failed"]:
                            results_g["failed"].remove(brand)
                    logger.info(f"✅ Column G retry completed: {retry_results_g['success']} success, {len(retry_results_g['failed'])} still failed")
                
                # Retry Column X task for failed brands
                if failed_brand_infos_x:
                    logger.info(f"🔄 Retrying {len(failed_brand_infos_x)} failed brand(s) for Column X task...")
                    retry_results_x = await process_column_x_task(worksheet, failed_brand_infos_x, start_date, end_date, client)
                    # Update original results
                    results_x["success"] += retry_results_x["success"]
                    # Remove brands that succeeded in retry from failed list
                    for brand in retry_results_x.get("failed", []):
                        if brand in results_x["failed"]:
                            results_x["failed"].remove(brand)
                    logger.info(f"✅ Column X retry completed: {retry_results_x['success']} success, {len(retry_results_x['failed'])} still failed")
                
                # Retry Column AH task for failed brands
                if failed_brand_infos_ah:
                    logger.info(f"🔄 Retrying {len(failed_brand_infos_ah)} failed brand(s) for Column AH task...")
                    retry_results_ah = await process_column_ah_task(worksheet, failed_brand_infos_ah, start_date, end_date, client)
                    # Update original results
                    results_ah["success"] += retry_results_ah["success"]
                    # Remove brands that succeeded in retry from failed list
                    for brand in retry_results_ah.get("failed", []):
                        if brand in results_ah["failed"]:
                            results_ah["failed"].remove(brand)
                    logger.info(f"✅ Column AH retry completed: {retry_results_ah['success']} success, {len(retry_results_ah['failed'])} still failed")
        
        await client.close()
        logger.info("✅ Closing Workflow completed")
        
    except Exception as e:
        logger.error(f"❌ Error in closing workflow: {e}")
        raise

if __name__ == "__main__":
    asyncio.run(main())

