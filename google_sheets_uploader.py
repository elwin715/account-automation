import os
import pandas as pd
import requests
from datetime import datetime
from typing import Dict, Optional, Any, List
from logger import _ActiveLoggerProxy

from config import (
    BRAND_TO_SHEET_MAP,
    BRAND_TO_FULL_MAP,
    BRAND_TO_BRANCH_MAP,
    GOOGLE_SERVICE_ACCOUNT_FILE,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TELEGRAM_NOTIFICATIONS_ENABLED,
    TELEGRAM_TOPIC_ID,
    LOGS_DIR
)
from google_sheets import (
    check_balance_validation_cell,
    check_opening_balance_cell,
    get_brand_sheet_worksheet,
    insert_expenses_data_to_brand_sheet,
    ensure_sheet_has_enough_rows
)



log_path = LOGS_DIR
logger = _ActiveLoggerProxy(log_path)


def get_brand_timezone(brand_name: str) -> str:
    """Get the timezone for a given brand from the Master File Path."""
    try:
        # Import here to avoid circular imports
        from config import BRAND_TO_TIMEZONE_MAP
        return BRAND_TO_TIMEZONE_MAP.get(brand_name, "")
    except Exception:
        return ""


def extract_brand_from_filename(filename: str) -> Optional[str]:
    try:
        name_without_ext = filename.replace('.csv', '')
        parts = name_without_ext.split('_')
        
        if len(parts) >= 1:
            brand = parts[0]
            return brand
        return None
            
    except Exception as e:
        logger.error(f"Error extracting brand from filename: {e}")
        return None

def extract_all_transaction_amounts(csv_file_path: str) -> tuple:
    try:
        # Read CSV file once
        df = pd.read_csv(csv_file_path, header=0)
        
        # Check for required columns
        required_columns = ['Category', 'In', 'Out']
        missing_columns = [col for col in required_columns if col not in df.columns]
        if missing_columns:
            logger.error(f"❌ Transaction file missing required columns {missing_columns}: {csv_file_path}")
            return 0.0, 0.0, 0.0, 0.0, 0.0
        
        # Check if Transaction Status column exists
        has_status_column = 'Transaction Status' in df.columns
        
        # Filter for Completed transactions only (if column exists)
        if has_status_column:
            df = df[df['Transaction Status'] == 'Completed']
        else:
            logger.warning(f"⚠️ Transaction Status column not found, counting all transactions regardless of status")
        
        # Initialize all totals
        convert_currency_out = 0.0
        convert_currency_in = 0.0
        refund_wa_cash_total = 0.0
        wrong_transfer_total = 0.0
        refund_wt_cash_total = 0.0
        
        # Extract Convert Currency amounts (requires HQ bank filter)
        if 'Bank Name' in df.columns or 'Alias' in df.columns:
            # Filter: (Bank Name == "HQ" OR Alias == "HQ") AND Category == "Convert Currency"
            if 'Bank Name' in df.columns and 'Alias' in df.columns:
                convert_mask = (df['Category'] == 'Convert Currency') & ((df['Bank Name'] == 'HQ') | (df['Alias'] == 'HQ'))
            elif 'Bank Name' in df.columns:
                convert_mask = (df['Category'] == 'Convert Currency') & (df['Bank Name'] == 'HQ')
            else:
                convert_mask = (df['Category'] == 'Convert Currency') & (df['Alias'] == 'HQ')
            
            convert_currency_rows = df[convert_mask]
            if not convert_currency_rows.empty:
                convert_currency_out = float(convert_currency_rows['Out'].sum())
                convert_currency_in = float(convert_currency_rows['In'].sum())
        
        # Extract expenses amounts (Refund WA Cash, Wrong Transfer, Refund WT Cash)
        refund_wa_cash_rows = df[df['Category'] == 'Refund WA Cash']
        refund_wa_cash_total = float(refund_wa_cash_rows['In'].sum()) if not refund_wa_cash_rows.empty else 0.0
        
        wrong_transfer_rows = df[df['Category'] == 'Wrong Transfer']
        wrong_transfer_total = float(wrong_transfer_rows['Out'].sum()) if not wrong_transfer_rows.empty else 0.0
        
        refund_wt_cash_rows = df[df['Category'] == 'Refund WT Cash']
        refund_wt_cash_total = float(refund_wt_cash_rows['In'].sum()) if not refund_wt_cash_rows.empty else 0.0
        
        return convert_currency_out, convert_currency_in, refund_wa_cash_total, wrong_transfer_total, refund_wt_cash_total
        
    except Exception as e:
        logger.error(f"❌ Error processing transaction list: {e}")
        return 0.0, 0.0, 0.0, 0.0, 0.0

def upload_all_data_batch(csv_file_path: str, report_date: str, sheet_name: str = None) -> bool:
    """Upload all data for a single brand in one batch operation"""
    try:
        filename = os.path.basename(csv_file_path)
        brand = extract_brand_from_filename(filename)
        
        if not brand or brand not in BRAND_TO_SHEET_MAP:
            logger.warning(f"⚠️ Brand {brand} not found in BRAND_TO_SHEET_MAP")
            return False
        
        sheet_config = BRAND_TO_SHEET_MAP[brand]
        
        try:
            date_obj = datetime.strptime(report_date, "%Y-%m-%d")
            worksheet_name = f"{date_obj.day:02d}"
        except ValueError:
            logger.error(f"❌ Invalid date format: {report_date}")
            return False
        
        # Process CSV data: Read and select columns (pandas already handles headers)
        df = pd.read_csv(csv_file_path)
        
        if df.empty:
            logger.warning(f"⚠️ Empty CSV file: {filename}")
            return False
        
        # Select required columns only
        required_columns = ["bank_name", "owner_name", "currency", "opening", "closing",
                          "total_in", "total_out", "sales_in", "sales_in_count", "sales_out",
                          "sales_out_count", "sales_unclaim_in", "sales_claim_out",
                          "internal_transfer_in", "internal_transfer_out", "expenses_advanced_in",
                          "expenses_advanced_out_wa", "expenses_advanced_out_wt", "expenses_cashout_in", "expenses_cashout_out",
                          "expenses_remaining_in", "expenses_remaining_out", "fake_trx_in", "fake_trx_out"]
        
        available_columns = [col for col in required_columns if col in df.columns]
        df = df[available_columns].fillna("")
        
        # Add empty rows to fill the allocated range (116 rows: B4 to B120)
        TOTAL_ALLOCATED_ROWS = 116
        current_rows = len(df)
        
        if current_rows < TOTAL_ALLOCATED_ROWS:
            empty_rows_needed = TOTAL_ALLOCATED_ROWS - current_rows
            # Create empty rows with same column structure
            empty_row = [''] * len(df.columns)
            for _ in range(empty_rows_needed):
                df = pd.concat([df, pd.DataFrame([empty_row], columns=df.columns)], ignore_index=True)
        
        # Extract calculated values from transaction list (all in one pass)
        transaction_file = find_transaction_list_file_for_brand(brand, report_date)
        if transaction_file:
            convert_currency_out, convert_currency_in, refund_wa_cash_total, wrong_transfer_total, refund_wt_cash_total = extract_all_transaction_amounts(transaction_file)
        else:
            logger.warning(f"⚠️ No transaction file found for {brand} on {report_date}, setting all calculated values to 0")
            convert_currency_out, convert_currency_in = 0.0, 0.0
            refund_wa_cash_total, wrong_transfer_total, refund_wt_cash_total = 0.0, 0.0, 0.0
        
        
        # Use service account manager for batch upload
        from service_account_manager import get_service_account_manager
        manager = get_service_account_manager()
        
        def _perform_batch_upload(client):
            spreadsheet = client.open_by_key(sheet_config["sheet_id"])
            worksheet = spreadsheet.worksheet(worksheet_name)
            
            # Prepare all updates in one batch
            batch_updates = []
            
            # Upload data to Google Sheets
            if not df.empty:
                data_values = df.values.tolist()
                batch_updates.append({
                    'range': 'B4',
                    'values': data_values
                })
            
            # Add calculated values
            batch_updates.extend([
                {'range': 'AD165', 'values': [[convert_currency_in]]},
                {'range': 'AE165', 'values': [[convert_currency_out]]},
                {'range': 'Q156', 'values': [[refund_wa_cash_total]]},
                {'range': 'Q157', 'values': [[refund_wt_cash_total]]}
                # {'range': 'R157', 'values': [[wrong_transfer_total]]}
            ])
            
            # Execute all updates in one batch operation
            worksheet.batch_update(batch_updates)
            return True
        
        # Execute with automatic failover
        success = manager.execute_with_failover(_perform_batch_upload)
        
        if success:
            logger.info(f"✅ Batch upload successful for {brand} on {report_date}")
            return True
        else:
            logger.error(f"❌ Batch upload failed for {brand} on {report_date}")
            return False
            
    except Exception as e:
        logger.error(f"❌ Batch upload failed for {brand}: {e}")
        return False

async def process_reports_directory(reports_dir: str = "reports", max_brands: int = None, report_date: str = None, brand_date_map: dict = None, checked_brands: list = None, sheet_name: str = None) -> Dict[str, bool]:
    # Support both old (report_date) and new (brand_date_map) formats for backward compatibility
    try:
        if not os.path.exists(GOOGLE_SERVICE_ACCOUNT_FILE):
            return {}
        
        results = {}
        csv_files = []
        
        # Filter files for checked brands
        for root, _, files in os.walk(reports_dir):
            for file in files:
                if file.endswith('.csv') and 'BankReport' in file:
                    brand = extract_brand_from_filename(file)
                    
                    # Check if this file matches any brand-date pair
                    file_matches = False
                    if brand_date_map:
                        # New format: check if brand is in map and date matches
                        # brand_date_map can be {"Brand": "date"} or {"Brand": ["date1", "date2"]}
                        if brand in brand_date_map:
                            date_value = brand_date_map[brand]
                            # Handle both single date string and list of dates
                            if isinstance(date_value, list):
                                # Check if any date in the list matches the filename
                                for date in date_value:
                                    if date in file:
                                        file_matches = True
                                        break
                            else:
                                # Single date string
                                if date_value in file:
                                    file_matches = True
                    elif report_date:
                        # Old format: check if date matches
                        if report_date in file:
                            file_matches = True
                    else:
                        # No date filter
                        file_matches = True
                    
                    if file_matches:
                        if checked_brands:
                            if brand and brand in checked_brands:
                                csv_files.append(os.path.join(root, file))
                        else:
                            if brand and brand in BRAND_TO_SHEET_MAP:
                                csv_files.append(os.path.join(root, file))
        
        if not csv_files:
            if checked_brands:
                if brand_date_map:
                    # Collect all dates (handle both list and single string)
                    all_dates = set()
                    for date_value in brand_date_map.values():
                        if isinstance(date_value, list):
                            all_dates.update(date_value)
                        else:
                            all_dates.add(date_value)
                    dates_str = ", ".join(sorted(all_dates))
                    logger.warning(f"⚠️ No CSV files found for dates {dates_str} for checked brands: {', '.join(checked_brands)}")
                else:
                    logger.warning(f"⚠️ No CSV files found for date {report_date} for checked brands: {', '.join(checked_brands)}")
            else:
                if brand_date_map:
                    # Collect all dates (handle both list and single string)
                    all_dates = set()
                    for date_value in brand_date_map.values():
                        if isinstance(date_value, list):
                            all_dates.update(date_value)
                        else:
                            all_dates.add(date_value)
                    dates_str = ", ".join(sorted(all_dates))
                    logger.warning(f"⚠️ No CSV files found for dates {dates_str}")
                else:
                    logger.warning(f"⚠️ No CSV files found for date {report_date}")
            return {}
        
        if max_brands and max_brands > 0:
            csv_files = csv_files[:max_brands]
        
        # Process files concurrently with semaphore limit
        import asyncio
        semaphore = asyncio.Semaphore(10)  # Max 5 concurrent uploads
        
        async def process_single_file(csv_file):
            async with semaphore:
                filename = os.path.basename(csv_file)
                brand = extract_brand_from_filename(filename)
                
                if not brand or brand not in BRAND_TO_SHEET_MAP:
                    logger.warning(f"⚠️ Brand {brand} not found in BRAND_TO_SHEET_MAP")
                    return filename, False
                
                try:
                    # Get date for this brand - extract from filename if brand_date_map has list
                    if brand_date_map and brand in brand_date_map:
                        date_value = brand_date_map[brand]
                        # Handle both single date string and list of dates
                        if isinstance(date_value, list):
                            # Extract date from filename (format: Brand_BankReport_YYYY-MM-DD.csv)
                            # Try to find which date in the list matches the filename
                            brand_date = None
                            for date in date_value:
                                if date in filename:
                                    brand_date = date
                                    break
                            if not brand_date:
                                logger.warning(f"⚠️ Could not extract date from filename {filename} for brand {brand}")
                                return filename, False
                        else:
                            # Single date string
                            brand_date = date_value
                    elif report_date:
                        brand_date = report_date
                    else:
                        logger.warning(f"⚠️ No date found for brand {brand}")
                        return filename, False
                    
                    # Process and upload bank report data (run in executor to avoid blocking event loop)
                    loop = asyncio.get_event_loop()
                    success = await loop.run_in_executor(None, upload_all_data_batch, csv_file, brand_date, sheet_name)
                    return filename, success
                except Exception as e:
                    logger.error(f"❌ Error processing bank report {filename}: {e}")
                    return filename, False
        
        # Execute all uploads concurrently
        tasks = [process_single_file(csv_file) for csv_file in csv_files]
        upload_results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # Process results
        for result in upload_results:
            if isinstance(result, Exception):
                logger.error(f"❌ Upload task failed: {result}")
            else:
                filename, success = result
                results[filename] = success
        
        return results
        
    except Exception as e:
        logger.error(f"Error during upload process: {e}")
        return {}

def find_expenses_file_for_brand(brand: str, report_date: str, workflow_type: str = "daily") -> Optional[str]:
    """Find expenses file for a specific brand and date - UPDATED for Payment Listing structure"""
    try:
        from config import BRAND_TO_CURRENCY_MAP, PAYMENT_LISTING_BASE_DIR
        
        # Try Payment Listing structure for team/usd workflows
        if workflow_type in ["team", "usd"]:
            brand_currency = BRAND_TO_CURRENCY_MAP.get(brand, "THB")
            subfolder = "Team Currency" if workflow_type == "team" else "USD"
            payment_listing_dir = os.path.join(PAYMENT_LISTING_BASE_DIR, brand_currency, brand, subfolder)
            
            if os.path.exists(payment_listing_dir):
                # File format: YYYYMMDD.xlsx
                date_filename = f"{report_date.replace('-', '')}.xlsx"
                file_path = os.path.join(payment_listing_dir, date_filename)
                if os.path.exists(file_path):
                    return file_path
        
        # Try Daily Report structure: reports/Expenses Report/2025-09-12/S5T/
        new_expenses_dir = os.path.join("reports", "Expenses Report", report_date, brand)
        
        if os.path.exists(new_expenses_dir):
            # Look for files in the brand-specific directory
            for file in os.listdir(new_expenses_dir):
                if file.endswith('.xlsx') and 'ExpensesReport' in file and report_date in file:
                    file_path = os.path.join(new_expenses_dir, file)
                    return file_path
        
        # FALLBACK: Try old folder structure for backward compatibility
        old_expenses_dir = os.path.join("reports", "Expenses Report", f"expenses_reports_{report_date}")
        
        if os.path.exists(old_expenses_dir):
            # Get the full brand name for filename matching
            from config import BRAND_TO_FULL_MAP
            full_brand = BRAND_TO_FULL_MAP.get(brand, brand)
            
            # Create variations of the brand name (space vs underscore)
            brand_variations = [
                full_brand,  # Original from sheet
                full_brand.replace(' ', '_'),  # Convert space to underscore
                full_brand.replace('_', ' '),  # Convert underscore to space
                brand  # Fallback to short brand name
            ]
            
            # Look for subdirectories (Expenses Report_TIMESTAMP)
            for subdir in os.listdir(old_expenses_dir):
                subdir_path = os.path.join(old_expenses_dir, subdir)
                if os.path.isdir(subdir_path):
                    # Look for files with any brand variation in the filename
                    for file in os.listdir(subdir_path):
                        if file.endswith('.xlsx') and 'Expenses' in file:
                            # Check if any brand variation matches
                            for brand_var in brand_variations:
                                if brand_var in file:
                                    file_path = os.path.join(subdir_path, file)
                                    return file_path
        
        logger.warning(f"⚠️ No expenses file found for {brand} on {report_date} in either folder structure")
        return None
    except Exception as e:
        logger.error(f"❌ Error finding expenses file for {brand}: {e}")
        return None

def find_transaction_list_file_for_brand(brand: str, report_date: str) -> Optional[str]:
    """Find transaction list file for a specific brand and date"""
    try:
        # Handle case where report_date might be a list (shouldn't happen, but defensive check)
        if isinstance(report_date, list):
            logger.error(f"❌ find_transaction_list_file_for_brand received list instead of string: {report_date}")
            # Use first date in list as fallback
            report_date = report_date[0] if report_date else ""
            if not report_date:
                return None
        
        # Use the short brand name directly (e.g., "2FT") instead of full name
        reports_dir = "reports"
        if os.path.exists(reports_dir):
            for root, _, files in os.walk(reports_dir):
                for file in files:
                    filename_without_ext = file.replace('.csv', '')
                    parts = filename_without_ext.split('_')
                    if (file.endswith('.csv') and 'Transaction' in file and
                        report_date in root and parts[0] == brand):
                        logger.info(f"✅ Found transaction list file: {os.path.join(root, file)}")
                        return os.path.join(root, file)
        else:
            logger.warning(f"⚠️ Reports directory does not exist: {reports_dir}")
        
        logger.warning(f"⚠️ No transaction list file found for {brand} on {report_date}")
        return None
    except Exception as e:
        logger.error(f"❌ Error finding transaction list file for {brand}: {e}")
        return None

async def check_balance_validation_for_brand(brand_name: str, report_date: str) -> Dict[str, Any]:
    try:
        if brand_name not in BRAND_TO_SHEET_MAP:
            logger.warning(f"⚠️ Brand {brand_name} not found in BRAND_TO_SHEET_MAP")
            return {"success": False, "error": f"Brand {brand_name} not configured"}
        
        sheet_config = BRAND_TO_SHEET_MAP[brand_name]
        
        try:
            date_obj = datetime.strptime(report_date, "%Y-%m-%d")
            worksheet_name = f"{date_obj.day:02d}"
        except ValueError:
            logger.error(f"❌ Invalid date format: {report_date}")
            return {"success": False, "error": f"Invalid date format: {report_date}"}
        
        opening_balance_result = await check_opening_balance_cell(
            spreadsheet_id=sheet_config["sheet_id"],
            worksheet_name=worksheet_name,
            cell="E2",
            credentials_file=GOOGLE_SERVICE_ACCOUNT_FILE
        )
        
        daily_balance_result = await check_balance_validation_cell(
            spreadsheet_id=sheet_config["sheet_id"],
            worksheet_name=worksheet_name,
            cell="AE161",
            credentials_file=GOOGLE_SERVICE_ACCOUNT_FILE
        )
        
        if not opening_balance_result["success"]:
            logger.error(f"❌ Failed to check opening balance for {brand_name}: {opening_balance_result['error']}")
            return opening_balance_result
        
        if not daily_balance_result["success"]:
            logger.error(f"❌ Failed to check daily balance for {brand_name}: {daily_balance_result['error']}")
            return daily_balance_result
        
        # Expenses validation is now handled separately in the main validation loop
        opening_failed = not opening_balance_result.get("is_valid", True)
        daily_failed = not daily_balance_result.get("is_valid", True)
        
        if opening_failed or daily_failed:
            return {
                "success": True,
                "is_valid": False,
                "has_errors": True,
                "opening_balance": opening_balance_result,
                "daily_balance": daily_balance_result,
                "expenses_errors": [],  # Will be populated by main validation loop
                "telegram_sent": False,  # Telegram will be sent by main validation loop
                "message": f"Balance validation failed for {brand_name}"
            }
        else:
            logger.info(f"✅ All validations passed for {brand_name}")
            return {
                "success": True,
                "is_valid": True,
                "opening_balance": opening_balance_result,
                "daily_balance": daily_balance_result,
                "expenses_errors": [],
                "telegram_sent": False,
                "message": f"All validations passed for {brand_name}"
            }
            
    except Exception as e:
        logger.error(f"❌ Error checking balance validation for {brand_name}: {e}")
        return {"success": False, "error": str(e), "is_valid": False}

def get_currency_for_brand(brand: str) -> str:
    """Get currency for a brand - uses cached BRAND_TO_CURRENCY_MAP first, then falls back to master sheet query"""
    try:
        # First, check cached currency mapping (loaded at workflow start)
        from config import BRAND_TO_CURRENCY_MAP
        if brand in BRAND_TO_CURRENCY_MAP:
            currency = BRAND_TO_CURRENCY_MAP[brand]
            if currency:
                return currency
        
        # If not in cache, query master sheet (fallback)
        from config import MASTER_CONFIG_SHEET_ID, get_master_sheet_names
        from service_account_manager import get_service_account_manager
        
        # Use service account manager for automatic failover
        manager = get_service_account_manager()
        
        def _perform_get_currency(client):
            spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
            
            # Try all master sheet names to find the brand
            master_sheet_names = get_master_sheet_names()
            for sheet_name in master_sheet_names:
                try:
                    worksheet = spreadsheet.worksheet(sheet_name)
                    
                    # Find the brand in column B (BRAND SHORT)
                    brand_cell = worksheet.find(brand, in_column=2)
                    if brand_cell:
                        # Get currency from column A (CURRENCY)
                        currency = worksheet.cell(brand_cell.row, 1).value
                        if currency:
                            logger.info(f"✅ Found currency {currency} for brand {brand} from master sheet")
                            return currency
                except Exception as e:
                    logger.debug(f"⚠️ Could not search in sheet {sheet_name}: {e}")
                    continue
            
            return None  # Brand not found
        
        # Execute with automatic failover
        currency = manager.execute_with_failover(_perform_get_currency)
        
        if currency:
            return currency
        
        logger.warning(f"⚠️ Brand {brand} not found in master sheet, using fallback")
        # Fallback to original logic if not found in master sheet
        return brand.split()[0] if ' ' in brand else brand[:3]
        
    except Exception as e:
        logger.error(f"❌ Error getting currency for brand {brand}: {e}")
        # Fallback to original logic if error occurs
        return brand.split()[0] if ' ' in brand else brand[:3]

def get_deposit_file_path(currency: str, brand: str, target_date: str, timezone: str = "", bo_type: str = "") -> str:
    """Get deposit list file path"""
    date_obj = datetime.strptime(target_date, "%Y-%m-%d")
    year = date_obj.year
    month = date_obj.month
    day = date_obj.day
    
    date_file = f"{year}{month:02d}{day:02d}.csv"
    
    # Use brand short name directly (from BRAND (SHORT) column)
    brand_folder = brand

    from config import REPORTS_DIR
    return os.path.join(REPORTS_DIR, "BO_Report", currency, brand_folder, "DEPOSIT LIST", date_file)

def get_withdrawal_file_path(currency: str, brand: str, target_date: str, timezone: str = "", bo_type: str = "") -> str:
    """Get withdrawal report file path"""
    date_obj = datetime.strptime(target_date, "%Y-%m-%d")
    year = date_obj.year
    month = date_obj.month
    day = date_obj.day
    
    date_file = f"{year}{month:02d}{day:02d}.csv"
    
    # Use brand short name directly (from BRAND (SHORT) column)
    brand_folder = brand

    from config import REPORTS_DIR
    return os.path.join(REPORTS_DIR, "BO_Report", currency, brand_folder, "WITHDRAWAL", date_file)


def extract_amount_from_file(file_path: str, bo_type: str = "IBS", is_deposit: bool = False) -> float:
    try:
        if not os.path.exists(file_path):
            logger.warning(f"⚠️ File not found: {file_path}")
            return 0.0
        
        df = pd.read_csv(file_path)
        
        # Special column logic for DEPOSIT files only
        if is_deposit:
            if bo_type == "IBS":
                # IBS Deposit uses "received_amount" column
                if "received_amount" in df.columns:
                    amount_column = "received_amount"
                    amount_column_flag = True
                else:
                    logger.warning(f"⚠️ Column 'received_amount' not found for IBS deposit in {file_path}")
                    return 0.0
            elif bo_type == "KZ":
                # KZ Deposit uses "Received Amount" column
                if "Received Amount" in df.columns:
                    amount_column = "Received Amount"
                    amount_column_flag = True
                else:
                    logger.warning(f"⚠️ Column 'Received Amount' not found for KZ deposit in {file_path}")
                    return 0.0
            else:
                # Other BO types (SS, TC, etc.) - use standard logic
                amount_column_flag = False
                amount_columns = ["Confirmed Amount", "AMOUNT", "Amount", "amount", "Deposited", "Paid Amount", "depositAmount"]
                for column in amount_columns:
                    if column in df.columns:
                        amount_column = column
                        amount_column_flag = True
                        break
                
                if not amount_column_flag:
                    logger.warning(f"⚠️ Column '{amount_columns}' not found in {file_path}")
                    return 0.0
        else:
            # WITHDRAWAL files - use standard logic for all BO types
            amount_column_flag = False
            amount_columns = ["Confirmed Amount", "AMOUNT", "Amount", "amount", "Deposited", "Paid Amount"]
            for column in amount_columns:
                if column in df.columns:
                    amount_column = column
                    amount_column_flag = True
                    break

            if not amount_column_flag:
                logger.warning(f"⚠️ Column '{amount_columns}' not found in {file_path}")
                return 0.0     

        # Exclude summary rows (rows with ID containing 'TOTAL', 'SUMMARY', etc.)
        if 'ID' in df.columns:
            # Filter out summary rows
            summary_mask = df['ID'].astype(str).str.contains('TOTAL|SUMMARY|TOTAL SUMMARY', case=False, na=False)
            df = df[~summary_mask]
            logger.info(f"📊 Excluded {summary_mask.sum()} summary row(s) from calculation")
        
        # For KZ BO, filter only completed transactions
        if bo_type == "KZ":
            if 'Status' in df.columns:
                original_count = len(df)
                df = df[df['Status'].astype(str).str.lower() == 'completed']
                filtered_count = original_count - len(df)
                logger.info(f"📊 KZ BO: Filtered out {filtered_count} non-completed transactions (keeping only 'completed' status)")
            else:
                logger.warning(f"⚠️ Column 'Status' not found in {file_path} for KZ BO - summing all rows")
        
        # Clean amount column - remove commas, convert to numeric, replace non-numeric with 0
        df[amount_column] = df[amount_column].astype(str).str.replace(',', '').str.replace('$', '').str.replace('€', '').str.replace('£', '')
        df[amount_column] = pd.to_numeric(df[amount_column], errors='coerce').fillna(0)
        
        # Sum all amounts
        total_amount = df[amount_column].sum()
        
        logger.info(f"✅ Total extracted amount: {round(total_amount, 2)} from {file_path} using column '{amount_column}' (BO type: {bo_type})")
        return round(float(total_amount), 2)
        
    except Exception as e:
        logger.error(f"❌ Error extracting amount from {file_path}: {e}")
        return 0.0


def insert_to_sum_sheet(sheet_id: str, target_date: str, deposit: float, withdrawal: float) -> bool:
    """Insert deposit and withdrawal amounts to SUM sheet using batch_update (single API call)"""
    try:
        from service_account_manager import get_service_account_manager
        manager = get_service_account_manager()
        
        def _perform_batch_insert(client):
            worksheet = get_brand_sheet_worksheet(sheet_id, "SUM", GOOGLE_SERVICE_ACCOUNT_FILE)
            if not worksheet:
                return False
            
            all_values = worksheet.get_all_values()
            target_row = None
            
            date_obj = datetime.strptime(target_date, "%Y-%m-%d")
            target_day = f"{date_obj.day:02d}"
            
            for row_idx, row in enumerate(all_values):
                if len(row) > 0 and row[0] == target_day:
                    target_row = row_idx + 1
                    break
            
            if target_row:
                # Batch update deposit and withdrawal in one API call
                batch_updates = [
                    {'range': f'L{target_row}', 'values': [[deposit]]},
                    {'range': f'M{target_row}', 'values': [[withdrawal]]}
                ]
                worksheet.batch_update(batch_updates)
                return True
            
            return False
        
        success = manager.execute_with_failover(_perform_batch_insert)
        return success
        
    except Exception as e:
        logger.error(f"Error inserting to SUM sheet: {e}")
        return False

async def process_bo_data_for_date_multiple(brand_date_map: dict, checked_brands: list) -> bool:
    """Process BO data for multiple dates (brand_date_map format) - ASYNC with concurrency
    
    brand_date_map can be:
    - {"Brand": "date"} (single date string)
    - {"Brand": ["date1", "date2"]} (list of dates)
    """
    try:
        import asyncio
        
        # Deduplicate brands to avoid processing same brand multiple times
        unique_brands = list(set(checked_brands)) if checked_brands else []
        
        # Create list of brand-date pairs to process
        brand_date_pairs = []
        for brand in unique_brands:
            if brand in brand_date_map:
                date_value = brand_date_map[brand]
                # Handle both single date string and list of dates
                if isinstance(date_value, list):
                    for target_date in date_value:
                        brand_date_pairs.append((target_date, brand))
                else:
                    brand_date_pairs.append((date_value, brand))
        
        if not brand_date_pairs:
            return False
        
        # Process concurrently with semaphore limit (max 5 concurrent)
        semaphore = asyncio.Semaphore(10)
        
        async def process_single_brand_date(target_date: str, brand: str):
            async with semaphore:
                try:
                    return await _process_bo_data_for_date_single(target_date, [brand])
                except Exception as e:
                    logger.error(f"❌ Error processing BO data for {brand} on {target_date}: {e}")
                    return False
        
        # Execute all uploads concurrently
        tasks = [process_single_brand_date(target_date, brand) for target_date, brand in brand_date_pairs]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # Count successes (exclude exceptions)
        success_count = sum(1 for result in results if result is True)
        return success_count > 0
        
    except Exception as e:
        logger.error(f"❌ Error in process_bo_data_for_date_multiple: {e}")
        return False

async def process_bo_data_for_date(target_date: str, checked_brands: list) -> bool:
    """Process BO data for a single date (backward compatibility wrapper)"""
    return await _process_bo_data_for_date_single(target_date, checked_brands)

async def _process_bo_data_for_date_single(target_date: str, checked_brands: list) -> bool:
    try:
        logger.info(f"📊 Processing BO data for {target_date} ({len(checked_brands)} brands)")
        
        success_count = 0
        
        for brand in checked_brands:
            logger.info(f"🔍 Processing brand: {brand}")
            if brand not in BRAND_TO_BRANCH_MAP:
                logger.warning(f"⚠️ Brand {brand} not found in BRAND_TO_BRANCH_MAP")
                continue
            
            brand_info = BRAND_TO_BRANCH_MAP[brand]
            bo_type = brand_info.get("bo_type", "")
            
            if not bo_type:
                logger.warning(f"⚠️ No BO type found for brand {brand}")
                continue
            
            if bo_type not in ["IBS", "KZ", "SS", "TC"]:
                logger.info(f"⏭️ Skipping brand {brand} with unsupported BO type: {bo_type}")
                continue
            
            if brand not in BRAND_TO_SHEET_MAP:
                logger.warning(f"⚠️ Brand {brand} not found in BRAND_TO_SHEET_MAP")
                continue
            
            sheet_config = BRAND_TO_SHEET_MAP[brand]
            sheet_id = sheet_config["sheet_id"]
            
            currency = get_currency_for_brand(brand)
            
            # Get timezone for this brand
            timezone = get_brand_timezone(brand)
            
            # Get deposit and withdrawal file paths based on timezone and BO type
            deposit_file_path = get_deposit_file_path(currency, brand, target_date, timezone, bo_type)
            withdrawal_file_path = get_withdrawal_file_path(currency, brand, target_date, timezone, bo_type)
            
            logger.info(f"🔍 Looking for deposit file: {deposit_file_path}")
            logger.info(f"🔍 Looking for withdrawal file: {withdrawal_file_path}")
            
            # Extract amounts from both files (pass bo_type and file type to determine which column to use)
            deposit_amount = extract_amount_from_file(deposit_file_path, bo_type, is_deposit=True)
            withdrawal_amount = extract_amount_from_file(withdrawal_file_path, bo_type, is_deposit=False)
            
            logger.info(f"📊 Extracted - Deposit: {deposit_amount}, Withdrawal: {withdrawal_amount}")
            
            success = insert_to_sum_sheet(sheet_id, target_date, deposit_amount, withdrawal_amount)
            
            if success:
                success_count += 1
        
        logger.info(f"✅ BO processing completed: {success_count}/{len(checked_brands)} brands successful")
        return success_count > 0
        
    except Exception as e:
        logger.error(f"❌ Error in process_bo_data_for_date: {e}")
        return False

async def process_sales_unclaim_claim_for_date_multiple(brand_date_map: dict, checked_brands: list) -> bool:
    """Process Sales Unclaim/Claim for multiple dates (brand_date_map format) - ASYNC with concurrency
    
    brand_date_map can be:
    - {"Brand": "date"} (single date string)
    - {"Brand": ["date1", "date2"]} (list of dates)
    """
    try:
        import asyncio
        
        # Deduplicate brands to avoid processing same brand multiple times
        unique_brands = list(set(checked_brands)) if checked_brands else []
        
        # Create list of brand-date pairs to process
        brand_date_pairs = []
        for brand in unique_brands:
            if brand in brand_date_map:
                date_value = brand_date_map[brand]
                # Handle both single date string and list of dates
                if isinstance(date_value, list):
                    for target_date in date_value:
                        brand_date_pairs.append((target_date, brand))
                else:
                    brand_date_pairs.append((date_value, brand))
        
        if not brand_date_pairs:
            return False
        
        # Process concurrently with semaphore limit (max 5 concurrent)
        semaphore = asyncio.Semaphore(10)
        
        async def process_single_brand_date(target_date: str, brand: str):
            async with semaphore:
                try:
                    return await _process_sales_unclaim_claim_for_date_single(target_date, [brand])
                except Exception as e:
                    logger.error(f"❌ Error processing Sales Unclaim/Claim for {brand} on {target_date}: {e}")
                    return False
        
        # Execute all uploads concurrently
        tasks = [process_single_brand_date(target_date, brand) for target_date, brand in brand_date_pairs]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # Count successes (exclude exceptions)
        success_count = sum(1 for result in results if result is True)
        return success_count > 0
        
    except Exception as e:
        logger.error(f"❌ Error in process_sales_unclaim_claim_for_date_multiple: {e}")
        return False

async def process_sales_unclaim_claim_for_date(target_date: str, checked_brands: list) -> bool:
    """Process Sales Unclaim/Claim for a single date (backward compatibility wrapper)"""
    return await _process_sales_unclaim_claim_for_date_single(target_date, checked_brands)

async def _process_sales_unclaim_claim_for_date_single(target_date: str, checked_brands: list) -> bool:
    try:
        logger.info(f"📊 Processing Sales Unclaim/Claim for {target_date} ({len(checked_brands)} brands)")
        
        success_count = 0
        
        for brand in checked_brands:
            if brand not in BRAND_TO_SHEET_MAP:
                logger.warning(f"⚠️ Brand {brand} not found in BRAND_TO_SHEET_MAP")
                continue
            
            transaction_file = find_transaction_list_file_for_brand(brand, target_date)
            if not transaction_file:
                logger.warning(f"⚠️ No transaction file found for {brand} on {target_date}")
                continue
            
            try:
                df = pd.read_csv(transaction_file)
                
                required_columns = ['Category', 'Transaction Status']
                if not all(col in df.columns for col in required_columns):
                    logger.warning(f"⚠️ Missing required columns in transaction file for {brand}")
                    continue
                
                # Filter: (Category == "Sales Claim" OR "Sales Unclaim") AND (Status == "Completed" OR "Pending")
                mask = (
                    (df['Category'].isin(['Sales Claim', 'Sales Unclaim'])) &
                    (df['Transaction Status'].isin(['Completed', 'Pending']))
                )
                filtered_df = df[mask]
                
                if filtered_df.empty:
                    logger.info(f"ℹ️ No Sales Unclaim/Claim data for {brand} on {target_date}")
                    continue
                
                # Exclude "Linked Bar" column if it exists
                if 'Linked Bank' in filtered_df.columns:
                    filtered_df = filtered_df.drop(columns=['Linked Bank'])
                
                sheet_config = BRAND_TO_SHEET_MAP[brand]
                sheet_id = sheet_config["sheet_id"]
                
                worksheet = get_brand_sheet_worksheet(sheet_id, "UNCLAIM", GOOGLE_SERVICE_ACCOUNT_FILE)
                if not worksheet:
                    logger.error(f"❌ Could not access UNCLAIM sheet for {brand}")
                    continue
                
                # Find last filled row (minimum row 5)
                # Only check columns A-M (indices 0-12) for UNCLAIM data
                all_values = worksheet.get_all_values()
                last_row = 4
                
                for row_idx in range(len(all_values) - 1, 4, -1):
                    row = all_values[row_idx]
                    # Only check first 13 columns (A-M, indices 0-12)
                    unclaim_data_columns = row[:13] if len(row) >= 13 else row
                    if any(cell.strip() for cell in unclaim_data_columns if cell.strip() and not cell.strip().startswith('#')):
                        last_row = row_idx + 1
                        break
                
                start_row = last_row + 1
                if start_row < 5:
                    start_row = 5
                
                # Prepare data for upload - only first 13 columns (A-M)
                # Take only first 13 columns to ensure we stay within A-M range
                if len(filtered_df.columns) > 13:
                    filtered_df = filtered_df.iloc[:, :13]
                
                # Replace NaN values with empty strings to make data JSON-compliant
                # (JSON doesn't support NaN, Infinity, or -Infinity)
                filtered_df = filtered_df.fillna("")
                
                data_values = filtered_df.values.tolist()
                end_row = start_row + len(data_values) - 1
                
                # Batch update
                from service_account_manager import get_service_account_manager
                manager = get_service_account_manager()
                
                def _perform_upload(client):
                    spreadsheet = client.open_by_key(sheet_id)
                    unclaim_sheet = spreadsheet.worksheet("UNCLAIM")
                    
                    # Specify exact range A:M to prevent overflow to other columns
                    batch_updates = [{
                        'range': f'A{start_row}:M{end_row}',
                        'values': data_values
                    }]
                    
                    unclaim_sheet.batch_update(batch_updates)
                    return True
                
                success = manager.execute_with_failover(_perform_upload)
                
                if success:
                    logger.info(f"✅ Uploaded {len(data_values)} Sales Unclaim/Claim rows for {brand}")
                    success_count += 1
                else:
                    logger.error(f"❌ Failed to upload Sales Unclaim/Claim for {brand}")
                    
            except Exception as e:
                logger.error(f"❌ Error processing Sales Unclaim/Claim for {brand}: {e}")
                continue
        
        logger.info(f"✅ Sales Unclaim/Claim processing completed: {success_count}/{len(checked_brands)} brands successful")
        # Return True even if no data found (empty sales data is normal, not an error)
        return True
        
    except Exception as e:
        logger.error(f"❌ Error in process_sales_unclaim_claim_for_date: {e}")
        return False

def find_last_filled_row(worksheet) -> int:
    try:
        all_values = worksheet.get_all_values()
        
        last_row = 10
        
        for row_idx in range(len(all_values) - 1, 9, -1):
            row = all_values[row_idx]
            
            key_columns = [1, 3, 5, 9, 10]
            
            has_data = False
            for col in key_columns:
                if col < len(row):
                    cell_value = row[col].strip()
                    if cell_value and not cell_value.startswith('#'):
                        has_data = True
                        break
            
            if has_data:
                last_row = row_idx + 1
                break
        
        logger.info(f"📊 Found last filled row: {last_row} (actual data starts from row 11)")
        return last_row
        
    except Exception as e:
        logger.error(f"❌ Error finding last filled row: {e}")
        return 10

def _normalize_header_text(text: str) -> str:
    return " ".join(str(text or "").strip().lower().split())

def _column_index_to_letter(col_idx_1_based: int) -> str:
    result = ""
    n = col_idx_1_based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = chr(65 + rem) + result
    return result

def resolve_payment_listing_columns(worksheet) -> Dict[str, str]:
    """Resolve payment listing columns by headers (safe fallback to fixed columns)."""
    fallback_columns = {
        "date": "B",
        "payment_method": "D",
        "currency": "E",
        "amount_expenses": "F",
        "description": "J",
        "category": "K",
    }
    try:
        expected_headers = {
            "date": "date",
            "payment_method": "payment method",
            "currency": "currency",
            "amount_expenses": "amount of expenses",
            "description": "description",
            "category": "category",
        }

        # Prefer row 7, then scan 6-8.
        candidate_rows = [7, 6, 8]
        for header_row in candidate_rows:
            row_values = worksheet.row_values(header_row)
            if not row_values:
                continue

            normalized_to_col = {}
            for idx, cell in enumerate(row_values, start=1):
                normalized = _normalize_header_text(cell)
                if normalized:
                    normalized_to_col[normalized] = _column_index_to_letter(idx)

            resolved = {}
            for key, expected in expected_headers.items():
                if expected in normalized_to_col:
                    resolved[key] = normalized_to_col[expected]

            if len(resolved) == len(expected_headers):
                logger.info(f"✅ Using header-based Payment Listing mapping from row {header_row}: {resolved}")
                return resolved

        logger.warning("⚠️ Could not resolve full Payment Listing headers from rows 6-8, using fixed column fallback")
        return fallback_columns
    except Exception as e:
        logger.warning(f"⚠️ Failed to resolve Payment Listing headers, using fixed column fallback: {e}")
        return fallback_columns

def find_last_filled_row_by_columns(worksheet, key_column_letters: List[str]) -> int:
    """Find last filled row using provided key columns (data starts from row 11)."""
    try:
        all_values = worksheet.get_all_values()
        last_row = 10

        key_columns = []
        for col_letter in key_column_letters:
            col_letter = (col_letter or "").strip().upper()
            if not col_letter:
                continue
            col_idx = 0
            for ch in col_letter:
                if "A" <= ch <= "Z":
                    col_idx = col_idx * 26 + (ord(ch) - 64)
            if col_idx > 0:
                key_columns.append(col_idx - 1)  # to 0-based

        if not key_columns:
            return find_last_filled_row(worksheet)

        for row_idx in range(len(all_values) - 1, 9, -1):
            row = all_values[row_idx]
            has_data = False
            for col in key_columns:
                if col < len(row):
                    cell_value = row[col].strip()
                    if cell_value and not cell_value.startswith('#'):
                        has_data = True
                        break
            if has_data:
                last_row = row_idx + 1
                break

        logger.info(f"📊 Found last filled row: {last_row} (actual data starts from row 11)")
        return last_row
    except Exception as e:
        logger.error(f"❌ Error finding last filled row by columns: {e}")
        return find_last_filled_row(worksheet)

GATEWAY_CHARGE_CATEGORY = "TRANSACTION COST - GATEWAY CHARGES"


def _group_gateway_charge_rows(mapped_data: list) -> list:
    """Sum gateway charge rows that share date, payment method, currency, category, and remark."""
    other_rows = []
    groups = {}
    for row in mapped_data:
        if row.get("category") != GATEWAY_CHARGE_CATEGORY:
            other_rows.append(row)
            continue
        key = (
            row.get("date", ""),
            row.get("payment_method", ""),
            row.get("currency", ""),
            row.get("category", ""),
            row.get("remark", ""),
        )
        amount = float(row.get("amount_expenses", 0) or 0)
        if key not in groups:
            groups[key] = dict(row)
            groups[key]["amount_expenses"] = amount
        else:
            groups[key]["amount_expenses"] += amount
    return other_rows + list(groups.values())


async def process_expenses_reports_for_date(target_date: str, checked_expenses_brands: list) -> bool:
    try:
        logger.info(f"📊 Processing Expenses Report for {target_date} ({len(checked_expenses_brands)} brands)")
        
        success_count = 0
        
        for checked_brand in checked_expenses_brands:
            brand = checked_brand["brand"]
            sheet_id = checked_brand["sheet_id"]
            day = checked_brand["day"]
            workflow_type = checked_brand.get("workflow_type", "daily")
            
            # Check if sheet_id is missing (defensive check)
            if not sheet_id:
                logger.error(f"❌ Skipping {brand} - sheet ID is missing (K1 or K2 not configured in master sheet)")
                continue
            
            # 1. Find the brand's expenses file directly
            brand_expenses_file = find_expenses_file_for_brand(brand, target_date, workflow_type)
            
            if not brand_expenses_file:
                logger.warning(f"⚠️ No expenses file found for {brand} on {target_date} (workflow: {workflow_type})")
                continue
            
            try:
                df = pd.read_excel(brand_expenses_file, header=0)
                
                if df.empty:
                    # Empty file means download succeeded but no data exists - this is a successful completion
                    logger.info(f"ℹ️ No expenses data for {brand} on {target_date} (workflow: {workflow_type}) - treating as successful completion")
                    success_count += 1
                    continue
                
                # Note: No longer automatically removing last row as it might contain actual data
                
                # Handle both old and new column formats
                expenses_date_col = 'Expenses D & T' if 'Expenses D & T' in df.columns else 'expenses_date_time'
                bank_name_col = 'Bank Name' if 'Bank Name' in df.columns else 'bank_name'
                owner_name_col = 'Owner Name' if 'Owner Name' in df.columns else 'owner_name'
                currency_col = 'Currency' if 'Currency' in df.columns else 'currency'
                amount_out_col = 'Amount Out' if 'Amount Out' in df.columns else 'amount_out'
                amount_in_col = 'Amount In' if 'Amount In' in df.columns else 'amount_in'
                category_col = 'Category' if 'Category' in df.columns else 'category'
                remark_col = 'Remark' if 'Remark' in df.columns else 'remark'
                
                # Column names determined dynamically for old/new formats
                
                mapped_data = []
                for _, row in df.iterrows():
                    # Extract date only from expenses date column (remove time) and convert to dd/mm/yyyy format
                    date_time_val = str(row.get(expenses_date_col, '')) if pd.notna(row.get(expenses_date_col, '')) else ''
                    if ' ' in date_time_val:
                        date_part = date_time_val.split(' ')[0]  # Get date part (yyyy-mm-dd)
                        try:
                            # Parse yyyy-mm-dd and convert to dd/mm/yyyy
                            from datetime import datetime
                            parsed_date = datetime.strptime(date_part, '%Y-%m-%d')
                            date_val = parsed_date.strftime('%d/%m/%Y')
                        except ValueError:
                            date_val = date_part  # Fallback to original if parsing fails
                    else:
                        date_val = date_time_val
                    
                    # Combine Bank Name + Owner Name for payment method
                    bank_name = str(row.get(bank_name_col, '')) if pd.notna(row.get(bank_name_col, '')) else ''
                    owner_name = str(row.get(owner_name_col, '')) if pd.notna(row.get(owner_name_col, '')) else ''
                    payment_method = f"{bank_name} {owner_name}".strip()
                    
                    currency = str(row.get(currency_col, '')) if pd.notna(row.get(currency_col, '')) else ''
                    
                    amount_out_raw = row.get(amount_out_col, 0) or 0
                    amount_in_raw = row.get(amount_in_col, 0) or 0
                    
                    try:
                        amount_out = float(amount_out_raw) if pd.notna(amount_out_raw) else 0.0
                        amount_in = float(amount_in_raw) if pd.notna(amount_in_raw) else 0.0
                    except (ValueError, TypeError):
                        amount_out = 0.0
                        amount_in = 0.0
                    
                    amount_expenses = amount_out - amount_in
                    
                    # Format description as "(Category) Remark - Bank Name Owner Name"
                    category = str(row.get(category_col, '')) if pd.notna(row.get(category_col, '')) else ''
                    remark = str(row.get(remark_col, '')) if pd.notna(row.get(remark_col, '')) else ''
                    description = f"({category}) {remark} - {bank_name} {owner_name}".strip()
                    
                    category_caps = category.upper() if category else ''
                    
                    row_data = {
                        'date': date_val,
                        'payment_method': payment_method,
                        'currency': currency,
                        'amount_expenses': amount_expenses,
                        'description': description,
                        'category': category_caps,
                        'remark': remark,
                    }
                    
                    mapped_data.append(row_data)
                
                # Replace all "FPAY" (case-insensitive) with "FP" in all string fields
                import re
                for row_data in mapped_data:
                    for key, value in row_data.items():
                        if isinstance(value, str):
                            row_data[key] = re.sub(r'(?i)fpay', 'FP', value)
                    
                    # Uppercase Description field
                    if 'description' in row_data and isinstance(row_data['description'], str):
                        row_data['description'] = row_data['description'].upper()
                    if 'remark' in row_data and isinstance(row_data['remark'], str):
                        row_data['remark'] = row_data['remark'].upper()

                mapped_data = _group_gateway_charge_rows(mapped_data)

                if not mapped_data:
                    continue
                
                # Always use brand name as sheet tab name (both Team and USD workflows upload to same tab)
                sheet_tab_name = brand
                
                worksheet = get_brand_sheet_worksheet(sheet_id, sheet_tab_name, GOOGLE_SERVICE_ACCOUNT_FILE)
                if not worksheet:
                    continue

                # Resolve destination columns by header (safe fallback to fixed columns)
                target_columns = resolve_payment_listing_columns(worksheet)
                mapped_data_for_insert = []
                for row_data in mapped_data:
                    mapped_data_for_insert.append({
                        target_columns["date"]: row_data.get("date", ""),
                        target_columns["payment_method"]: row_data.get("payment_method", ""),
                        target_columns["currency"]: row_data.get("currency", ""),
                        target_columns["amount_expenses"]: row_data.get("amount_expenses", ""),
                        target_columns["description"]: row_data.get("description", ""),
                        target_columns["category"]: row_data.get("category", ""),
                    })
                
                # Find last filled row and append new data
                last_filled_row = find_last_filled_row_by_columns(
                    worksheet,
                    [
                        target_columns["date"],
                        target_columns["payment_method"],
                        target_columns["currency"],
                        target_columns["amount_expenses"],
                        target_columns["description"],
                        target_columns["category"],
                    ],
                )
                start_row = last_filled_row + 1
                
                if start_row < 11:
                    start_row = 11
                
                required_rows = start_row + len(mapped_data) - 1
                if not ensure_sheet_has_enough_rows(worksheet, required_rows):
                    logger.error(f"❌ Failed to ensure sheet has enough rows for brand {brand}")
                    continue
                
                success = insert_expenses_data_to_brand_sheet(
                    sheet_id, sheet_tab_name, mapped_data_for_insert, start_row, GOOGLE_SERVICE_ACCOUNT_FILE
                )
                
                if success:
                    success_count += 1
                else:
                    logger.error(f"❌ Failed to insert expenses data for {brand}")
                    
            except Exception as e:
                logger.error(f"❌ Error processing expenses for brand {brand}: {e}")
                continue
        
        logger.info(f"✅ Expenses Report processing completed: {success_count}/{len(checked_expenses_brands)} brands successful")
        return success_count > 0
        
    except Exception as e:
        logger.error(f"❌ Error in process_expenses_reports_for_date: {e}")
        return False

def send_simple_telegram_message(message: str) -> bool:
    """Send a plain Telegram message using the configured bot."""
    if not TELEGRAM_NOTIFICATIONS_ENABLED:
        return False

    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "message_thread_id": TELEGRAM_TOPIC_ID,
            "text": message
        }
        response = requests.post(url, json=payload, timeout=30)
        if response.status_code == 200:
            logger.info(f"📱 Telegram message sent")
            return True
        logger.error(f"❌ Failed to send Telegram message (status {response.status_code}): {response.text}")
        return False
    except Exception as exc:
        logger.error(f"❌ Error sending Telegram message: {exc}")
        return False

def update_bot_status_dashboard(
    bot_status: str,
    current_workflow: str = "Idle",
    processing_brands: str = "",
    processing_date: str = "",
    pending_brands: str = "",
    sheet_name: str = None,
    bot_number: int = None
) -> bool:
    """Update BOT STATUS tab in master sheet"""
    try:
        from config import MASTER_CONFIG_SHEET_ID
        from service_account_manager import get_service_account_manager
        
        manager = get_service_account_manager()
        
        def _update_dashboard(client):
            spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
            
            # Get BOT STATUS worksheet (must exist, created manually)
            status_worksheet = spreadsheet.worksheet("BOT STATUS")
            
            current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            
            if bot_number and 1 <= bot_number <= 5:
                # Update bot-specific section
                # Bot 1: rows 8-13, Bot 2: rows 16-21, Bot 3: rows 24-29, Bot 4: rows 32-37, Bot 5: rows 40-45
                # Each bot section = 8 rows (1 header + 6 data + 1 empty)
                # Data starts at: row 8 for Bot 1, then +8 for each subsequent bot
                row_offset = 8 + (bot_number - 1) * 8
                
                updates = [
                    {'range': f'B{row_offset}', 'values': [[bot_status]]},           # Bot Status
                    {'range': f'B{row_offset + 1}', 'values': [[current_time]]},     # Last Activity
                    {'range': f'B{row_offset + 2}', 'values': [[current_workflow]]}, # Current Workflow
                    {'range': f'B{row_offset + 3}', 'values': [[processing_brands]]}, # Processing Brands
                    {'range': f'B{row_offset + 4}', 'values': [[processing_date]]},  # Processing Date
                    {'range': f'B{row_offset + 5}', 'values': [[pending_brands]]}    # Pending Brands
                ]
            else:
                # Backward compatible: update B1-B6
                updates = [
                    {'range': 'B1', 'values': [[bot_status]]},
                    {'range': 'B2', 'values': [[current_time]]},
                    {'range': 'B3', 'values': [[current_workflow]]},
                    {'range': 'B4', 'values': [[processing_brands]]},
                    {'range': 'B5', 'values': [[processing_date]]},
                    {'range': 'B6', 'values': [[pending_brands]]}
                ]
            
            status_worksheet.batch_update(updates)
            return True
        
        return manager.execute_with_failover(_update_dashboard)
    except Exception as e:
        logger.error(f"❌ Error updating bot status dashboard: {e}")
        return False

def update_bot_summary() -> bool:
    """Update BOT SUMMARY section (rows 1-5) by reading all bot sections"""
    try:
        from config import MASTER_CONFIG_SHEET_ID
        from service_account_manager import get_service_account_manager
        
        manager = get_service_account_manager()
        
        def _update_summary(client):
            spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
            status_worksheet = spreadsheet.worksheet("BOT STATUS")
            
            # Read all bot sections (rows 7-44)
            all_bot_data = []
            for bot_num in range(1, 6):
                row_offset = 6 + (bot_num - 1) * 4
                try:
                    bot_status = status_worksheet.cell(row_offset, 2).value or ""
                    bot_workflow = status_worksheet.cell(row_offset + 2, 2).value or "Idle"
                    all_bot_data.append({
                        "bot": bot_num,
                        "status": bot_status,
                        "workflow": bot_workflow
                    })
                except Exception:
                    all_bot_data.append({
                        "bot": bot_num,
                        "status": "",
                        "workflow": "Idle"
                    })
            
            # Calculate summary
            running_count = sum(1 for bot in all_bot_data if "🟢" in bot["status"] or "🟡" in bot["status"])
            idle_count = sum(1 for bot in all_bot_data if bot["workflow"] == "Idle")
            
            current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            
            # Update summary section (rows 1-5)
            updates = [
                {'range': 'B1', 'values': [[f"{running_count}/5 Running"]]},
                {'range': 'B2', 'values': [[f"{idle_count}/5 Idle"]]},
                {'range': 'B3', 'values': [[current_time]]},  # Last Summary Update
            ]
            
            status_worksheet.batch_update(updates)
            return True
        
        return manager.execute_with_failover(_update_summary)
    except Exception as e:
        logger.error(f"❌ Error updating bot summary: {e}")
        return False