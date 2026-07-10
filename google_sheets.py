import asyncio
from concurrent.futures import ThreadPoolExecutor
from logger import _ActiveLoggerProxy
from typing import Any, Dict, Optional

import gspread
from google.oauth2.service_account import Credentials
from service_account_manager import get_service_account_manager
from config import LOGS_DIR


log_path = LOGS_DIR
logger = _ActiveLoggerProxy(log_path)
GOOGLE_SHEETS_SEMAPHORE = asyncio.Semaphore(5)


async def check_balance_validation_cell(
    spreadsheet_id: str,
    worksheet_name: str,
    cell: str = "AD128",
    credentials_file: Optional[str] = None,
    credentials_dict: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    async with GOOGLE_SHEETS_SEMAPHORE:
        try:
            if credentials_file:
                credentials = Credentials.from_service_account_file(
                    credentials_file,
                    scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
                )
            elif credentials_dict:
                credentials = Credentials.from_service_account_info(
                    credentials_dict,
                    scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
                )
            else:
                return {"success": False, "error": "Either credentials_file or credentials_dict must be provided"}
            
            loop = asyncio.get_event_loop()
            with ThreadPoolExecutor() as executor:
                result = await loop.run_in_executor(
                    executor,
                    _check_balance_cell_sync,
                    spreadsheet_id,
                    worksheet_name,
                    cell,
                    credentials
                )
            
            return result
            
        except Exception as e:
            logger.error("❌ Error checking balance validation cell %s: %s", cell, e)
            return {"success": False, "error": str(e), "cell_value": None, "is_valid": False}

def _check_balance_cell_sync(
    spreadsheet_id: str,
    worksheet_name: str,
    cell: str,
    credentials=None
) -> Dict[str, Any]:
    try:
        # Use service account manager for automatic failover
        manager = get_service_account_manager()
        
        def _perform_check(client):
            spreadsheet = client.open_by_key(spreadsheet_id)
            worksheet = spreadsheet.worksheet(worksheet_name)
            
            cell_value = worksheet.acell(cell).value
            is_valid = str(cell_value).strip().upper() == "TRUE"
            
            logger.info("📊 Balance check for %s: '%s' -> '%s' (Valid: %s)", cell, cell_value, str(cell_value).strip().upper(), is_valid)
            
            return {
                "success": True,
                "error": None,
                "cell_value": cell_value,
                "is_valid": is_valid
            }
        
        # Execute with automatic failover
        return manager.execute_with_failover(_perform_check)
        
    except Exception as e:
        logger.error("❌ Failed to check balance cell %s: %s", cell, e)
        return {
            "success": False,
            "error": str(e),
            "cell_value": None,
            "is_valid": False
        }

async def check_opening_balance_cell(
    spreadsheet_id: str,
    worksheet_name: str,
    cell: str = "E2",
    credentials_file: Optional[str] = None,
    credentials_dict: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    async with GOOGLE_SHEETS_SEMAPHORE:
        try:
            if credentials_file:
                credentials = Credentials.from_service_account_file(
                    credentials_file,
                    scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
                )
            elif credentials_dict:
                credentials = Credentials.from_service_account_info(
                    credentials_dict,
                    scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
                )
            else:
                return {"success": False, "error": "Either credentials_file or credentials_dict must be provided"}
            
            loop = asyncio.get_event_loop()
            with ThreadPoolExecutor() as executor:
                result = await loop.run_in_executor(
                    executor,
                    _check_opening_balance_cell_sync,
                    spreadsheet_id,
                    worksheet_name,
                    cell,
                    credentials
                )
            
            return result
            
        except Exception as e:
            logger.error("❌ Error checking opening balance cell %s: %s", cell, e)
            return {"success": False, "error": str(e), "cell_value": None, "is_valid": False}

def _check_opening_balance_cell_sync(
    spreadsheet_id: str,
    worksheet_name: str,
    cell: str,
    credentials=None
) -> Dict[str, Any]:
    try:
        # Use service account manager for automatic failover
        manager = get_service_account_manager()
        
        def _perform_check(client):
            spreadsheet = client.open_by_key(spreadsheet_id)
            worksheet = spreadsheet.worksheet(worksheet_name)
            
            cell_value = worksheet.acell(cell).value
            is_valid = str(cell_value).strip().upper() == "TRUE"
            
            logger.info("📊 Opening balance check for %s: '%s' -> '%s' (Valid: %s)", cell, cell_value, str(cell_value).strip().upper(), is_valid)
            
            return {
                "success": True,
                "error": None,
                "cell_value": cell_value,
                "is_valid": is_valid
            }
        
        # Execute with automatic failover
        return manager.execute_with_failover(_perform_check)
        
    except Exception as e:
        logger.error("❌ Failed to check opening balance cell %s: %s", cell, e)
        return {
            "success": False,
            "error": str(e),
            "cell_value": None,
            "is_valid": False
        }

def get_brand_sheet_worksheet(sheet_id: str, brand_name: str, credentials_file: str):
    """Get the worksheet for a specific brand from the brand's Google Sheet with failover support"""
    try:
        # Use service account manager for automatic failover
        manager = get_service_account_manager()
        
        def _perform_get_worksheet(client):
            spreadsheet = client.open_by_key(sheet_id)
            
            # Try to get the worksheet by brand name
            try:
                worksheet = spreadsheet.worksheet(brand_name)
                logger.info("✅ Found brand worksheet '%s' in sheet %s", brand_name, sheet_id)
                return worksheet
            except gspread.exceptions.WorksheetNotFound:
                logger.error("❌ Brand worksheet '%s' not found in sheet %s", brand_name, sheet_id)
                return None
        
        # Execute with automatic failover
        return manager.execute_with_failover(_perform_get_worksheet)
        
    except Exception as e:
        logger.error("❌ Failed to access brand sheet %s: %s", sheet_id, e)
        return None

def ensure_sheet_has_enough_rows(worksheet, required_rows):
    """Ensure the worksheet has enough rows for the data to be inserted"""
    try:
        current_rows = worksheet.row_count
        
        if current_rows < required_rows:
            rows_to_add = required_rows - current_rows
            logger.info(f"📏 Adding {rows_to_add} rows to worksheet (current: {current_rows}, required: {required_rows})")
            worksheet.add_rows(rows_to_add)
            logger.info(f"✅ Successfully added {rows_to_add} rows to worksheet")
            return True
        
        return True
        
    except Exception as e:
        logger.error(f"❌ Failed to ensure sheet has enough rows: {e}")
        return False

def insert_expenses_data_to_brand_sheet(
    sheet_id: str, 
    brand_name: str, 
    expenses_data: list, 
    start_row: int,
    credentials_file: str
) -> bool:
    """Insert expenses data into the brand's Google Sheet starting from the specified row"""
    try:
        # Get the brand worksheet
        worksheet = get_brand_sheet_worksheet(sheet_id, brand_name, credentials_file)
        if not worksheet:
            return False
        
        if not expenses_data:
            logger.warning("⚠️ No expenses data to insert for brand %s", brand_name)
            return True
        
        # Prepare batch update data for specific columns only
        batch_updates = []
        
        for row_idx, row_data in enumerate(expenses_data):
            current_row = start_row + row_idx
            
            # Add each column update to batch
            for column, value in row_data.items():
                batch_updates.append({
                    'range': f"{column}{current_row}",
                    'values': [[value]]
                })
        # Execute all updates in a single batch
        if batch_updates:
            worksheet.batch_update(batch_updates)
        
        logger.info("✅ Successfully inserted %d rows of expenses data for brand %s starting from row %d", 
                   len(expenses_data), brand_name, start_row)
        return True
        
    except Exception as e:
        logger.error("❌ Failed to insert expenses data for brand %s: %s", brand_name, e)
        return False
