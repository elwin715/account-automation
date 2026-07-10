import os
import pandas as pd
import re
from typing import Dict, Any, List, Optional
from config import (
    MASTER_CONFIG_SHEET_ID,
    LOGS_DIR
)
from service_account_manager import get_service_account_manager
from logger import _ActiveLoggerProxy

log_path = LOGS_DIR
logger = _ActiveLoggerProxy(log_path)


class ExpensesValidator:
    """Validates transaction lists by comparing Category and Remark columns"""
    
    def __init__(self):
        self.validation_rules = self._load_validation_rules()
        self.bank_pg_mappings = self._load_bank_pg_mappings()
        self.obvious_mismatch_pairs = [
            ("wrong approve", "wrong transfer"),
            ("wrong transfer", "wrong approve"),
            ("refund wrong approve", "wrong transfer"),
            ("refund wrong transfer", "wrong approve"),
            ("gift", "wrong transfer"),
            ("gift", "wrong approve")
        ]
    
    
    def _load_validation_rules(self) -> Dict[str, Any]:
        """Load validation rules from config"""
        return {
            "Transaction Cost": {
                "type": "rounding_validation",
                "amount_column": "Amount Out",
                "min_amount": 0.01,
                "max_amount": 0.05,
                "expected_category": "Rounding"
            },
            "Wrong Approve": {
                "type": "text_match",
                "expected_keywords": ["wrong", "approve"],
                "abbreviations": ["W.A.", "WA", "wa", "wrong approve"]
            },
            "Wrong Transfer": {
                "type": "text_match",
                "expected_keywords": ["wrong", "transfer"],
                "abbreviations": ["W.T.", "WT", "wt", "wrong transfer"]
            },
            "Refund Wrong Approve": {
                "type": "text_match",
                "expected_keywords": ["refund", "wrong", "approve"],
                "abbreviations": ["Refund WA", "RWA", "refund wa"]
            },
            "Refund Wrong Transfer": {
                "type": "text_match",
                "expected_keywords": ["refund", "wrong", "transfer"],
                "abbreviations": ["Refund WT", "RWT", "refund wt"]
            },
            "Gift": {
                "type": "text_match",
                "expected_keywords": ["gift"],
                "abbreviations": ["GIFT", "gift", "Gift"]
            },
            "Transaction Cost - Gateway Charges": {
                "type": "bank_pg_validation",
                "expected_type": "PG"
            },
            "Transaction Cost - Bank Charges": {
                "type": "bank_pg_validation",
                "expected_type": "BANK"
            },
            "Transaction Cost - Deposit Charges": {
                "type": "reverse_text_match",
                "remark_keywords": ["deposit", "DP", "dp", "DC", "dc", "deposit charge", "deposit charges"],
                "expected_category": "Transaction Cost"
            },
            "Transaction Cost - Withdrawal Charges": {
                "type": "reverse_text_match",
                "remark_keywords": ["withdrawal", "WD", "wd", "WC", "wc", "withdrawal charge", "withdrawal charges", "withdraw fee"],
                "expected_category": "Transaction Cost"
            },
            "Transaction Cost - Settlement Charges": {
                "type": "reverse_text_match",
                "remark_keywords": ["settlement", "SC", "sc", "settlement charge", "settlement charges"],
                "expected_category": "Transaction Cost"
            },
            "Transaction Cost - Bank Charges (Remark)": {
                "type": "reverse_text_match",
                "remark_keywords": ["bank charge", "bank charges", "BC", "bc"],
                "expected_category": "Transaction Cost"
            }
        }
    
    def validate_brand_expenses(self, brand_name: str, report_date: str) -> List[Dict[str, Any]]:
        """Simple validation for a single brand's transaction list"""
        try:
            # 1. Find the brand's transaction list file
            file_path = self._find_brand_transaction_list_file(brand_name, report_date)
            if not file_path:
                return []
            
            # 2. Validate the file
            file_results = self._validate_single_file(file_path, brand_name)
            
            # 3. Return errors
            return file_results.get("errors", [])
            
        except Exception as e:
            logger.error(f"❌ Error validating expenses for {brand_name}: {str(e)}")
            return []
    
    def _find_brand_transaction_list_file(self, brand_name: str, report_date: str) -> Optional[str]:
        """Find transaction list file for a specific brand and date"""
        try:
            reports_dir = "reports"
            if os.path.exists(reports_dir):
                for root, _, files in os.walk(reports_dir):
                    for file in files:
                        if (file.endswith('.csv') and 'Transaction' in file and 
                            report_date in root and brand_name in file):
                            return os.path.join(root, file)
            
            return None
            
        except Exception as e:
            logger.error(f"❌ Error finding transaction list file for {brand_name}: {e}")
            return None
    
    def _validate_single_file(self, file_path: str, brand_name: str) -> Dict[str, Any]:
        """Validate single file"""
        try:
            df = pd.read_csv(file_path, header=0)
            
            if df.empty:
                return {"total_rows": 0, "errors": [], "brand": brand_name}
            
            errors = []
            total_rows = len(df)
            
            # Process each row
            for index, row in df.iterrows():
                row_errors = self._validate_row(row, index + 2)  # +2 for CSV row number (header row 1 + 0-indexed data)
                errors.extend(row_errors)
            
            return {
                "total_rows": total_rows,
                "errors": errors,
                "has_errors": len(errors) > 0,
                "brand": brand_name
            }
            
        except Exception as e:
            # Silently skip files that can't be processed
            return {
                "total_rows": 0,
                "errors": [],
                "has_errors": False,  # Don't count file read errors as validation errors
                "brand": brand_name
            }
    
    def _validate_row(self, row: pd.Series, row_number: int) -> List[Dict[str, Any]]:
        """Validate single row - only validate configured categories"""
        errors = []
        
        try:
            # Handle both old and new column formats
            category_col = 'Category' if 'Category' in row.index else 'category'
            remark_col = 'Remark' if 'Remark' in row.index else 'remark'
            amount_out_col = 'Out' if 'Out' in row.index else ('Amount Out' if 'Amount Out' in row.index else 'amount_out')
            bank_name_col = 'Bank Name' if 'Bank Name' in row.index else ('Alias' if 'Alias' in row.index else 'bank_name')
            
            # Check if required columns exist
            if category_col not in row or remark_col not in row:
                return errors  # Skip validation if columns don't exist
            
            category = str(row.get(category_col, '')).strip()
            remark = str(row.get(remark_col, '')).strip()
            
            if not category or category == 'nan':
                return errors
            
            # FIRST: Validate category-to-remark for Transaction Cost (applies to ALL rows)
            category_remark_errors = self._validate_category_to_remark(category, remark, row_number)
            errors.extend(category_remark_errors)
            
            # THEN: Only validate other rules for configured categories
            if not self._is_configured_category(category):
                return errors  # Skip validation for unconfigured categories
            
            # Check if this is any Transaction Cost category
            if category.startswith("Transaction Cost"):
                # First check rounding and gateway charges validation
                validation_error = self._validate_transaction_cost_rounding(row, row_number)
                if validation_error:
                    errors.append(validation_error)
                
                # Then check bank/PG validation for specific Transaction Cost categories
                if category in ["Transaction Cost - Gateway Charges", "Transaction Cost - Bank Charges"]:
                    rule_data = self.validation_rules.get(category, {})
                    expected_type = rule_data.get("expected_type", "")
                    
                    if expected_type:
                        bank_name = str(row.get(bank_name_col, '')).strip()
                        
                        # Check if Bank Name is empty
                        if not bank_name or bank_name == 'nan':
                            errors.append({
                                "row": row_number,
                                "category": category,
                                "bank_name": bank_name,
                                "error_type": "bank_name_empty",
                                "expected": "Bank Name is empty"
                            })
                        else:
                            # Check bank/PG matching
                            if not self._validate_bank_pg_matching(row, row_number, expected_type):
                                # Determine the specific error type
                                bank_list = [bank.upper() for bank in self.bank_pg_mappings["BANK"]]
                                pg_list = [pg.upper() for pg in self.bank_pg_mappings["PG"]]
                                bank_name_upper = bank_name.upper()
                                
                                if bank_name_upper not in bank_list and bank_name_upper not in pg_list:
                                    # Check fuzzy matching
                                    found = False
                                    for bank in self.bank_pg_mappings["BANK"]:
                                        if bank_name_upper in bank.upper() or bank.upper() in bank_name_upper:
                                            found = True
                                            break
                                    if not found:
                                        for pg in self.bank_pg_mappings["PG"]:
                                            if bank_name_upper in pg.upper() or pg.upper() in bank_name_upper:
                                                found = True
                                                break
                                    

                                    if not found:
                                            errors.append({
                                                "row": row_number,
                                                "category": category,
                                                "bank_name": bank_name,
                                                "error_type": "bank_name_not_found",
                                                "expected": "Category should be Transaction Cost - Gateway Charges or Transaction Cost - Bank Charges"
                                            })
                                    else:
                                        # Suggest the OPPOSITE category
                                        suggested_category = "Bank Charges" if expected_type == "PG" else "Gateway Charges"
                                        errors.append({
                                            "row": row_number,
                                            "category": category,
                                            "bank_name": bank_name,
                                            "error_type": "bank_pg_type_mismatch",
                                            "expected": f"Category should be Transaction Cost - {suggested_category}"
                                        })
                                else:
                                    # Suggest the OPPOSITE category
                                    suggested_category = "Bank Charges" if expected_type == "PG" else "Gateway Charges"
                                    errors.append({
                                        "row": row_number,
                                        "category": category,
                                        "bank_name": bank_name,
                                        "error_type": "bank_pg_type_mismatch",
                                        "expected": f"Category should be Transaction Cost - {suggested_category}"
                                    })
            elif category in ["Gift", "Wrong Approve", "Wrong Transfer", "Refund Wrong Approve", "Refund Wrong Transfer"] :
                # For other configured categories, validate category-remark matching
                if not self._validate_category_remark(category, remark):
                    errors.append({
                        "row": row_number,
                        "category": category,
                        "remark": remark,
                        "error_type": "category_remark_mismatch",
                        "expected": f"Remark should be related to '{category}'"
                    })
            else:
                pass
            
        except Exception as e:
            logger.error(f"❌ Error validating row {row_number}: {e}")
            errors.append({
                "row": row_number,
                "error": f"Row validation error: {e}"
            })
        
        return errors
    
    def _is_configured_category(self, category: str) -> bool:
        """Check if category is configured in validation rules"""
        configured_categories = list(self.validation_rules.keys())
        
        # Check for exact match first
        if category in configured_categories:
            return True
        
        # Special case: Check if category starts with "Transaction Cost"
        if category.startswith("Transaction Cost") and "Transaction Cost" in configured_categories:
            return True
        
        # Check for partial matches for other categories
        for configured_category in configured_categories:
            if configured_category != "Transaction Cost" and (configured_category in category or category in configured_category):
                return True
        
        return False
    
    def _validate_transaction_cost_rounding(self, row: pd.Series, row_number: int) -> Optional[Dict[str, Any]]:
        try:
            # Handle both old and new column formats
            category_col = 'Category' if 'Category' in row.index else 'category'
            category = str(row.get(category_col, '')).strip()
            
            # Exception cases: Skip validation for these specific categories
            exception_categories = [
                "Transaction Cost - Freeze Account Write Off (Current)",
                "Transaction Cost - ROA"
            ]
            if category in exception_categories:
                return None  # Skip validation for exception categories
            
            amount_out_col = 'Out' if 'Out' in row.index else ('Amount Out' if 'Amount Out' in row.index else 'amount_out')
            amount_in_col = 'In' if 'In' in row.index else ('Amount In' if 'Amount In' in row.index else 'amount_in')
            remark_col = 'Remark' if 'Remark' in row.index else 'remark'
            
            # Get amount from both Out and In columns, calculate absolute value
            amount_out = float(row.get(amount_out_col, 0))
            amount_in = float(row.get(amount_in_col, 0))
            # Calculate absolute value - take the maximum of absolute values from both columns
            # (typically only one column has a non-zero value)
            abs_amount = max(abs(amount_out), abs(amount_in))
            # For error reporting, use the non-zero amount (or Out if both are zero)
            amount = amount_out if amount_out != 0 else amount_in
            
            remark = str(row.get(remark_col, '')).strip()
            remark_lower = remark.lower()
            
            # Check if amount is within ±0.05 (inclusive)
            if abs_amount <= 0.05:
                # If remark contains "floating", category should be "Rounding"
                if 'floating' in remark_lower:
                    if category != 'Rounding':
                        return {
                            "row": row_number,
                            "category": category,
                            "amount": amount,
                            "remark": remark,
                            "error_type": "transaction_cost_rounding_validation",
                            "expected": f"Category should be 'Rounding' for amounts within ±0.05 with remark containing 'floating' (amount: {amount})"
                        }
            else:
                # Amount is outside ±0.05, category should be "Transaction Cost - Gateway Charges"
                if category != 'Transaction Cost - Gateway Charges':
                    return {
                        "row": row_number,
                        "category": category,
                        "amount": amount,
                        "remark": remark,
                        "error_type": "transaction_cost_gateway_charges_validation",
                        "expected": f"Category should be 'Transaction Cost - Gateway Charges' for amounts outside ±0.05 (amount: {amount})"
                    }
            
            # Validation passed
            return None
            
        except (ValueError, TypeError) as e:
            # If amount can't be converted to float, consider it valid (skip validation)
            return None
    
    def _validate_category_remark(self, category: str, remark: str) -> bool:
        """Validate category-remark matching with fuzzy logic"""
        try:
            category_lower = category.lower()
            remark_lower = remark.lower()
            
            # First check for obvious mismatches
            if self._is_obvious_mismatch(category_lower, remark_lower):
                return False
            
            # Check if remark is related to category using fuzzy matching
            return self._is_related_to_category(category_lower, remark_lower)
            
        except Exception:
            return True  # If error occurs, consider it valid to avoid false positives
    
    def _validate_category_to_remark(self, category: str, remark: str, row_number: int) -> List[Dict[str, Any]]:
        """Validate that Transaction Cost categories have remarks with relevant keywords"""
        errors = []
        
        try:
            # Check if category starts with "Transaction Cost -"
            if not category.startswith("Transaction Cost -"):
                return errors  # Only validate Transaction Cost categories
            
            # Exception cases: Skip validation for these specific categories
            exception_categories = [
                "Transaction Cost - Freeze Account Write Off (Current)",
                "Transaction Cost - ROA"
            ]
            if category in exception_categories:
                return errors  # Skip validation for exception categories
            
            remark_lower = remark.lower()
            
            # Collect all keywords from reverse_text_match rules
            all_keywords = []
            for rule_name, rule_data in self.validation_rules.items():
                if rule_data.get("type") == "reverse_text_match":
                    remark_keywords = rule_data.get("remark_keywords", [])
                    all_keywords.extend(remark_keywords)
            
            # Check if remark contains at least one of the keywords
            found_keyword = False
            for keyword in all_keywords:
                if keyword.lower() in remark_lower:
                    found_keyword = True
                    break
            
            # If no keyword found, it's an error
            if not found_keyword:
                errors.append({
                    "row": row_number,
                    "category": category,
                    "remark": remark,
                    "error_type": "category_remark_mismatch",
                    "expected": "Remark should contain relevant keywords (deposit, withdrawal, settlement, bank charge, etc.)"
                })
            
            return errors
            
        except Exception as e:
            logger.error(f"❌ Error validating category-to-remark for row {row_number}: {e}")
            return []
    
    def _is_obvious_mismatch(self, category: str, remark: str) -> bool:
        """Check for obvious mismatches like Wrong Approve → Wrong Transfer"""
        # First check if this is a correction remark - don't flag those
        if self._is_correction_remark(remark):
            return False
        
        for cat, rem in self.obvious_mismatch_pairs:
            if cat in category and rem in remark:
                return True
        return False
    
    def _is_correction_remark(self, remark: str) -> bool:
        """Check if remark describes a correction process"""
        correction_indicators = [
            "created by", "corrected from", "originally", 
            "was", "initially", "changed from"
        ]
        remark_lower = remark.lower()
        return any(indicator in remark_lower for indicator in correction_indicators)
    
    def _is_related_to_category(self, category: str, remark: str) -> bool:
        """Check if remark is related to category using fuzzy matching"""
        # Extract key terms from category
        category_keywords = self._extract_keywords(category)
        
        # Check for exact keyword matches first
        for keyword in category_keywords:
            if keyword in remark:
                return True
        
        # Basic substring matching
        for keyword in category_keywords:
            if len(keyword) > 3 and keyword in remark:
                return True
        
        # Check abbreviations
        for rule_name, rule_data in self.validation_rules.items():
            if rule_name.lower() in category:
                abbreviations = rule_data.get("abbreviations", [])
                for abbr in abbreviations:
                    if abbr.lower() in remark:
                        return True
        
        return False
    
    def _load_bank_pg_mappings(self) -> Dict[str, List[str]]:
        """Load BANK and PG lists from Google Sheet"""
        try:
            service_account_manager = get_service_account_manager()
            
            def _get_bank_pg_data(client):
                spreadsheet = client.open_by_key(MASTER_CONFIG_SHEET_ID)
                worksheet = spreadsheet.worksheet("PG/BANK")
                return worksheet.get_all_values()
            
            all_data = service_account_manager.execute_with_failover(_get_bank_pg_data)
            
            if len(all_data) < 2:
                logger.error("❌ PG/BANK sheet has insufficient data")
                return {"BANK": [], "PG": []}
            
            bank_list = []
            pg_list = []
            
            # Skip header row (row 1) and process data
            for row in all_data[1:]:
                if len(row) >= 2:
                    bank_name = row[0].strip() if row[0] else ""
                    pg_name = row[1].strip() if row[1] else ""
                    
                    if bank_name:
                        bank_list.append(bank_name)
                    if pg_name:
                        pg_list.append(pg_name)
            
            logger.info(f"✅ Loaded {len(bank_list)} banks and {len(pg_list)} payment gateways from PG/BANK sheet")
            
            return {
                "BANK": bank_list,
                "PG": pg_list
            }
            
        except Exception as e:
            logger.error(f"❌ Error loading BANK/PG mappings: {e}")
            return {"BANK": [], "PG": []}
    
    def _validate_bank_pg_matching(self, row: pd.Series, row_number: int, expected_type: str) -> bool:
        """Validate Bank Name matches expected type (BANK or PG)"""
        try:
            # Handle both old and new column formats
            bank_name_col = 'Bank Name' if 'Bank Name' in row.index else ('Alias' if 'Alias' in row.index else 'bank_name')
            bank_name = str(row.get(bank_name_col, '')).strip()
            
            # Check if Bank Name is empty
            if not bank_name or bank_name == 'nan':
                return False
            
            # Check if Bank Name exists in either BANK or PG lists
            bank_list = [bank.upper() for bank in self.bank_pg_mappings["BANK"]]
            pg_list = [pg.upper() for pg in self.bank_pg_mappings["PG"]]
            bank_name_upper = bank_name.upper()
            
            # Check exact match first
            if bank_name_upper in bank_list:
                actual_type = "BANK"
            elif bank_name_upper in pg_list:
                actual_type = "PG"
            else:
                # Basic substring matching
                bank_match = False
                pg_match = False
                
                for bank in self.bank_pg_mappings["BANK"]:
                    if bank_name_upper in bank.upper() or bank.upper() in bank_name_upper:
                        bank_match = True
                        break
                for pg in self.bank_pg_mappings["PG"]:
                    if bank_name_upper in pg.upper() or pg.upper() in bank_name_upper:
                        pg_match = True
                        break
                
                if bank_match and pg_match:
                    # Ambiguous match - consider it invalid
                    return False
                elif bank_match:
                    actual_type = "BANK"
                elif pg_match:
                    actual_type = "PG"
                else:
                    # Bank Name not found in either list
                    return False
            
            # Check if actual type matches expected type
            return actual_type == expected_type
            
        except Exception as e:
            logger.error(f"❌ Error validating bank/PG matching for row {row_number}: {e}")
            return False
    
    def _extract_keywords(self, text: str) -> List[str]:
        """Extract key terms from text for fuzzy matching"""
        # Remove common words and extract meaningful terms
        common_words = {"the", "and", "or", "to", "of", "in", "for", "with", "by"}
        words = re.findall(r'\b\w+\b', text.lower())
        keywords = [word for word in words if len(word) > 2 and word not in common_words]
        return keywords
