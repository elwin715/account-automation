import os
import time
import random
import socket
from datetime import datetime
from typing import Optional, List
from google.oauth2.service_account import Credentials
import gspread
from logger import _ActiveLoggerProxy
from config import REPORT_DOWNLOAD_RETRY_DELAY, LOGS_DIR

log_path = LOGS_DIR
logger = _ActiveLoggerProxy(log_path)

class ServiceAccountManager:
    """Manages multiple Google Service Accounts with automatic failover"""
    
    def __init__(self, service_account_files: List[str], account_indices: Optional[List[int]] = None):
        self.all_account_files = service_account_files
        # If account_indices provided, only use those accounts
        if account_indices:
            self.service_account_files = [service_account_files[i] for i in account_indices if i < len(service_account_files)]
        else:
            self.service_account_files = service_account_files
        self.current_account_index = 0
        self.account_quota_exceeded = set()  # Track accounts that hit quota limits
        self.account_errors = {}  # Track errors per account
        self.max_retry_attempts = 3
        self.quota_reset_time = 60 * 60  # 1 hour in seconds
        self.has_logged_current_account = False  # Track if we've logged current account
        
    def get_current_credentials(self) -> Optional[Credentials]:
        """Get credentials for the current active service account"""
        if self.current_account_index >= len(self.service_account_files):
            logger.error("❌ All service accounts have exceeded quota limits")
            return None
            
        credentials_file = self.service_account_files[self.current_account_index]
        
        if not os.path.exists(credentials_file):
            logger.error(f"❌ Service account file not found: {credentials_file}")
            return None
            
        try:
            credentials = Credentials.from_service_account_file(
                credentials_file,
                scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
            )
            # Only log on first use or when switching accounts
            if not self.has_logged_current_account:
                logger.info(f"🔐 Using service account: {credentials_file}")
                self.has_logged_current_account = True
            return credentials
        except Exception as e:
            logger.error(f"❌ Failed to load credentials from {credentials_file}: {e}")
            return None
    
    def get_current_client(self) -> Optional[gspread.Client]:
        """Get authenticated gspread client for current service account"""
        credentials = self.get_current_credentials()
        if not credentials:
            return None
            
        try:
            client = gspread.authorize(credentials)
            return client
        except Exception as e:
            logger.error(f"❌ Failed to authorize client: {e}")
            return None
    
    def handle_quota_error(self, error: Exception) -> bool:
        """Handle quota exceeded error and switch to next account"""
        error_msg = str(error).lower()
        
        if "quota exceeded" in error_msg or "429" in error_msg:
            current_file = self.service_account_files[self.current_account_index]
            logger.warning(f"⚠️ Quota exceeded for service account: {current_file}")
            
            # Mark current account as quota exceeded
            self.account_quota_exceeded.add(self.current_account_index)
            self.account_errors[self.current_account_index] = {
                "error": error,
                "timestamp": time.time()
            }
            
            # Switch to next available account
            return self._switch_to_next_account()
        
        return False
    
    def is_ssl_error(self, error: Exception) -> bool:
        """Detect if error is SSL/TLS/Network related"""
        error_msg = str(error).lower()
        error_type = type(error).__name__.lower()
        
        ssl_indicators = [
            'ssl', 'tls', 'eof', 'connection', 'unexpected_eof',
            'connectionpool', 'httpsconnectionpool', 'sslerror',
            'ssleoferror', 'protocol', 'handshake', 'certificate',
            'connectionerror', 'connectionreseterror', 'connectionabortederror',
            'connectionrefusederror', 'timeout'
        ]
        
        return any(indicator in error_msg or indicator in error_type for indicator in ssl_indicators)
    
    def is_rate_limit_error(self, error: Exception) -> bool:
        """Detect if error is API rate limiting related"""
        error_msg = str(error).lower()
        
        # Check for HTTP status codes in error message
        rate_limit_indicators = ['429', 'quota exceeded', 'rate limit', 'too many requests']
        server_error_indicators = ['500', '503', 'internal server error', 'service unavailable']
        permission_indicators = ['403', 'forbidden', 'permission denied']
        
        is_rate_limit = any(indicator in error_msg for indicator in rate_limit_indicators)
        is_server_error = any(indicator in error_msg for indicator in server_error_indicators)
        is_permission_error = any(indicator in error_msg for indicator in permission_indicators)
        
        return is_rate_limit or is_server_error or is_permission_error
    
    def log_ssl_error_diagnostics(self, error: Exception, operation_name: str):
        """Log detailed diagnostics for SSL errors"""
        logger.error(f"🔌 SSL Error in {operation_name}:")
        logger.error(f"   Error: {error}")
        logger.error(f"   Time: {datetime.now().isoformat()}")
        logger.error(f"   Service Account: {self.service_account_files[self.current_account_index]}")
        
        # Test DNS resolution
        try:
            result = socket.getaddrinfo('sheets.googleapis.com', 443)
            logger.info(f"   DNS Resolution: ✅ sheets.googleapis.com resolves to {len(result)} addresses")
        except Exception as dns_error:
            logger.error(f"   DNS Resolution: ❌ {dns_error}")
        
        # Test basic connectivity
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(5)
            result = sock.connect_ex(('sheets.googleapis.com', 443))
            sock.close()
            if result == 0:
                logger.info(f"   TCP Connection: ✅ Can reach sheets.googleapis.com:443")
            else:
                logger.error(f"   TCP Connection: ❌ Cannot reach sheets.googleapis.com:443 (error: {result})")
        except Exception as conn_error:
            logger.error(f"   TCP Connection: ❌ {conn_error}")
    
    def _switch_to_next_account(self) -> bool:
        """Switch to the next available service account"""
        # Find next account that hasn't exceeded quota
        for i in range(len(self.service_account_files)):
            next_index = (self.current_account_index + 1 + i) % len(self.service_account_files)
            
            # Skip accounts that have exceeded quota recently
            if next_index in self.account_quota_exceeded:
                # Check if quota reset time has passed
                error_info = self.account_errors.get(next_index, {})
                if error_info:
                    time_since_error = time.time() - error_info.get("timestamp", 0)
                    if time_since_error > self.quota_reset_time:
                        logger.info(f"🔄 Resetting quota status for account {next_index}")
                        self.account_quota_exceeded.discard(next_index)
                        del self.account_errors[next_index]
                    else:
                        continue
            
            # Found available account
            self.current_account_index = next_index
            current_file = self.service_account_files[self.current_account_index]
            logger.info(f"🔄 Switched to service account: {current_file}")
            self.has_logged_current_account = True  # Reset flag for new account
            return True
        
        # All accounts exceeded quota
        logger.error("❌ All service accounts have exceeded quota limits")
        return False
    
    def execute_with_failover(self, operation, *args, **kwargs):
        """Execute an operation with automatic failover on quota/rate limit errors and smart retry"""
        max_attempts = len(self.service_account_files)
        attempt = 0
        
        while attempt < max_attempts:
            try:
                # Get current client and pass it to the operation
                client = self.get_current_client()
                if not client:
                    raise RuntimeError("No valid Google Sheets client available")
                
                return operation(client, *args, **kwargs)
            except Exception as e:
                # Check if it's a network/SSL error or rate limit error
                if self.is_ssl_error(e) or self.is_rate_limit_error(e):
                    # Log diagnostics for SSL errors
                    if self.is_ssl_error(e):
                        self.log_ssl_error_diagnostics(e, operation.__name__ if hasattr(operation, '__name__') else 'operation')
                    
                    # Try smart retry logic (handles both error types with appropriate delays)
                    if self._handle_ssl_retry(e, attempt, max_attempts):
                        attempt += 1
                        continue
                    else:
                        # Retry failed, try quota failover (switch account)
                        if self.handle_quota_error(e):
                            attempt += 1
                            time.sleep(1)
                            continue
                        else:
                            raise e
                elif self.handle_quota_error(e):
                    # Quota exceeded: switch to next account
                    attempt += 1
                    time.sleep(1)  # Brief delay before retry
                    continue
                else:
                    # Other errors: don't retry, just raise
                    raise e
        
        raise Exception("All service accounts exhausted quota limits")
    
    def _handle_ssl_retry(self, error: Exception, current_attempt: int, max_attempts: int) -> bool:
        """Handle errors with smart retry logic based on error type"""
        max_retries = 3
        
        # Determine retry delay based on error type
        if self.is_rate_limit_error(error):
            # API rate limiting: Quick recovery (5s base delay)
            base_delay = 5
            error_type_label = "API Rate Limit"
            logger.warning(f"⚠️ {error_type_label} error detected")
        else:
            # Network/SSL errors: Longer recovery needed (30s base delay)
            base_delay = REPORT_DOWNLOAD_RETRY_DELAY  # 30 seconds
            error_type_label = "Network/SSL"
            logger.warning(f"⚠️ {error_type_label} error detected")
        
        # If we haven't exceeded retries, try again with delay
        if current_attempt < max_retries:
            # Add exponential backoff + randomization to prevent thundering herd
            exponential_multiplier = 1 + (current_attempt * 0.5)  # 1x, 1.5x, 2x
            delay = (base_delay * exponential_multiplier) + random.uniform(0, 5)
            
            logger.warning(f"⚠️ Retrying in {delay:.1f}s (attempt {current_attempt + 1}/{max_retries})")
            logger.info(f"📡 Using {base_delay}s base delay for {error_type_label} recovery")
            time.sleep(delay)
            return True  # Indicate we should retry
        else:
            logger.error(f"❌ Max retries ({max_retries}) exceeded for current service account")
            return False  # Retry failed, should try quota failover

# Global instance
service_account_manager = None

def initialize_service_account_manager(account_indices: Optional[List[int]] = None):
    """Initialize the global service account manager"""
    global service_account_manager
    from config import GOOGLE_SERVICE_ACCOUNTS
    service_account_manager = ServiceAccountManager(GOOGLE_SERVICE_ACCOUNTS, account_indices=account_indices)
        # Service account manager initialized

def initialize_service_account_manager_for_bot(bot_number: int):
    """Initialize service account manager with bot-specific accounts"""
    global service_account_manager
    from config import GOOGLE_SERVICE_ACCOUNTS, get_bot_service_accounts
    account_indices = get_bot_service_accounts(bot_number)
    service_account_manager = ServiceAccountManager(GOOGLE_SERVICE_ACCOUNTS, account_indices=account_indices)

def get_service_account_manager() -> ServiceAccountManager:
    """Get the global service account manager instance"""
    global service_account_manager
    if service_account_manager is None:
        initialize_service_account_manager()
    return service_account_manager