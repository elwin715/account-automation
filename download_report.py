import asyncio
import base64
import csv
import os
import random
import re
import urllib.parse
from typing import Optional, Dict

import httpx
import pandas as pd
import pyotp
from bs4 import BeautifulSoup

from logger import _ActiveLoggerProxy
from config import (
    BASE_URL, HEADERS, REQUEST_TIMEOUT,
    FOLLOW_REDIRECTS, DISABLE_HTTP2, AUTH_MODE,
    SESSION_REFRESH_TIMEOUT, DOWNLOAD_SEMAPHORE_LIMIT,
    get_system_config, BRAND_TO_BRANCH_MAP,
    get_headers_for_system, REPORT_DOWNLOAD_MAX_RETRIES,
    REPORT_DOWNLOAD_RETRY_DELAY, get_currency_id_for_brand, BRAND_TO_CURRENCY_MAP,
    LOGS_DIR
)

# =========================
# CONSTANTS
# =========================

USER_AGENTS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/121.0',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Edge/120.0.0.0 Safari/537.36',
]

REPORT_TYPES = {
    "bank": {
        "name": "BankReport",
        "endpoint": "/api/report/bank-report",
        "file_name": "BankReport",
        "multi_currency": False
    },
    "expenses": {
        "name": "Expenses Report", 
        "endpoint": "/api/bank/get-branch-bank-expenses-list",
        "file_name": "Expenses Report",
        "multi_currency": True
    },
    "transaction": {
        "name": "Transaction List",
        "endpoint": "/api/bank/get-branch-bank-transaction-list",
        "file_name": "TransactionList",
        "multi_currency": False
    }
}

_ATTR_NAMES = {"httponly", "secure", "samesite", "path", "domain", "expires", "max-age"}

# =========================
# LOGGING
# =========================

log_path = LOGS_DIR
logger = _ActiveLoggerProxy(log_path)

# =========================
# DOWNLOAD SEMAPHORE
# =========================

# Create per event loop to avoid "bound to different event loop" errors
def get_download_semaphore():
    """Get or create semaphore for the current event loop"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # No running loop, create a new one (shouldn't happen in normal usage)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    
    # Store semaphore in event loop's context to reuse it
    if not hasattr(loop, '_download_semaphore'):
        loop._download_semaphore = asyncio.Semaphore(DOWNLOAD_SEMAPHORE_LIMIT)
    
    return loop._download_semaphore

# =========================
# UTILITY FUNCTIONS
# =========================

def get_otp_code_from_url(otp_url: str) -> str:
    """Convert OTP URL (migration or standard TOTP) to 6-digit 2FA code
    
    Flow:
    1. If migration URL → convert to TOTP URL
    2. Extract secret from TOTP URL
    3. Generate 6-digit code using pyotp
    """
    try:
        # Step 1: Convert migration URL to standard TOTP URL if needed
        if otp_url.startswith("otpauth-migration://"):
            from src.extract_otp_secrets import convert_migration_url_to_totp_url
            totp_url = convert_migration_url_to_totp_url(otp_url)
            logger.debug(f"🔄 Converted migration URL to TOTP URL")
        elif otp_url.startswith("otpauth://totp/"):
            totp_url = otp_url
        else:
            raise ValueError(f"Unsupported OTP URL format: {otp_url}")
        
        # Step 2: Extract secret from TOTP URL
        parsed = urllib.parse.urlparse(totp_url)
        params = urllib.parse.parse_qs(parsed.query)
        if 'secret' not in params:
            raise ValueError("No 'secret' parameter found in TOTP URL")
        
        secret = params['secret'][0]
        
        # Step 3: Generate 6-digit 2FA code
        totp = pyotp.TOTP(secret)
        code = totp.now()
        
        return code
        
    except Exception as e:
        logger.error(f"❌ Error generating 2FA code: {e}")
        raise

def _normalize_cookie_input(raw: str) -> Dict[str, str]:
    """Accept cookie input and return dict of cookie_name -> value"""
    cookies: Dict[str, str] = {}
    if not raw:
        return cookies

    lines = []
    for line in raw.replace("\r", "").split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.lower().startswith("set-cookie:"):
            line = line.split(":", 1)[1].strip()
        lines.append(line)

    if not lines:
        lines = [raw]

    parts = []
    for line in lines:
        parts.extend([p.strip() for p in line.split(";") if p.strip()])

    for part in parts:
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k_l = k.strip().lower()
        if k_l in _ATTR_NAMES:
            continue
        if k.strip() and (k.strip() not in cookies):
            cookies[k.strip()] = v.strip()
    return cookies

def _ensure_i18n_cookie(cookies: Dict[str, str]) -> None:
    if "i18n_redirected" not in cookies:
        cookies["i18n_redirected"] = "en"

def _add_cookies_to_jar(client: httpx.AsyncClient, cookies: Dict[str, str], base_url: str = None) -> None:
    """Insert cookies into the httpx cookie jar"""
    if base_url is None:
        base_url = BASE_URL
    cookie_domain = base_url.replace("https://", "").replace("http://", "")
    hosts = {cookie_domain}
    parts = cookie_domain.split(".", 1)
    if len(parts) == 2:
        hosts.add("." + parts[1])
    for k, v in cookies.items():
        for d in hosts:
            try:
                client.cookies.set(k, v, domain=d, path="/", secure=True)
            except Exception:
                client.cookies.set(k, v)

def _mk_headers(session_cookies: Dict[str, str], *, referer: Optional[str] = None, system_name: str = "4896") -> Dict[str, str]:
    """Base headers + cookies + optional referer/origin"""
    h = get_headers_for_system(system_name).copy()
    if referer:
        h["referer"] = referer
        system_config = get_system_config(system_name=system_name)
        h["origin"] = system_config["base_url"]
    h["X-Requested-With"] = "XMLHttpRequest"

    xsrf = session_cookies.get("XSRF-TOKEN") or session_cookies.get("xsrf-token")
    if xsrf:
        h["X-CSRF-TOKEN"] = urllib.parse.unquote(xsrf)

    auth = os.environ.get("AUTH_BEARER", "").strip()
    if auth:
        if not auth.lower().startswith("bearer "):
            auth = "Bearer " + auth
        h["Authorization"] = auth

    if session_cookies:
        h["Cookie"] = "; ".join(f"{k}={v}" for k, v in session_cookies.items())
    return h

def _extract_captcha(html: str) -> str:
    """Extract captcha from login page"""
    try:
        soup = BeautifulSoup(html or "", "html.parser")
        div = soup.find("div", class_="captchaText")
        if div:
            chars = [d.text.strip() for d in div.find_all("div") if d.text and d.text.strip()]
            if chars:
                text = "".join(chars)
                logger.info(f"✅ Captcha extracted: {text}")
                return text
        m = re.findall(r"[A-Z0-9]{4,6}", html or "")
        if m:
            logger.info(f"✅ Captcha guessed by pattern: {m[0]}")
            return m[0]
    except Exception as e:
        logger.warning(f"⚠️ Captcha parse error: {e}")
    logger.warning("⚠️ Could not extract captcha, using fallback 'ABCD'")
    return "ABCD"

# =========================
# MAIN CLIENT CLASS
# =========================

class ReportDownloadClient:
    """Unified client for downloading Bank Reports, Expenses Reports, and Transaction Lists"""
    
    def __init__(self, system_name: str = "4896", username: Optional[str] = None, password: Optional[str] = None, otp_url: Optional[str] = None):
        self.system_name = system_name
        self.system_config = get_system_config(system_name=system_name)
        
        # Use bot account credentials if provided, otherwise use default from config
        self.username = username if username else self.system_config.get("username")
        self.password = password if password else self.system_config.get("password")
        self.otp_url = otp_url if otp_url else self.system_config.get("otp_url")
        
        self.client: Optional[httpx.AsyncClient] = None
        self.session_cookies: Dict[str, str] = {}
        self.is_logged_in: bool = False
        
        self.user_agent = random.choice(USER_AGENTS)
        logger.info(f"🔧 Initialized for system: {system_name} ({self.system_config['base_url']})")
        
        self.system_branch_mapping = {}
        self.currency_id_to_name = {}
        self._session_lock = asyncio.Lock()  # Lock to prevent concurrent session refreshes
        
        # Determine bot number from username if possible (for session file naming)
        self.bot_number = None
        if username and username != self.system_config.get("username"):
            # Extract bot number from username or use a hash
            # For now, we'll use a simple approach: store bot number separately
            pass
        
        self._init_client()
        
        if self.system_name == "4896":
            cookie_source = os.getenv("SESSION_COOKIE", "").strip() or (globals().get("SESSION_COOKIE", "") or "").strip()
            if cookie_source:
                self.session_cookies.update(_normalize_cookie_input(cookie_source))

    def _init_client(self):
        """Initialize HTTP client with system-specific headers"""
        system_headers = get_headers_for_system(self.system_name)
        system_headers['user-agent'] = self.user_agent
        
        self.client = httpx.AsyncClient(
            headers=system_headers,
            timeout=REQUEST_TIMEOUT,
            follow_redirects=FOLLOW_REDIRECTS,
            http2=not DISABLE_HTTP2,
        )
        
        self.client.cookies.clear()
        self.session_cookies.clear()
        logger.info(f"🔍 Cleared all cookies for {self.system_name} system")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self.client:
            await self.client.aclose()
    
    async def close(self):
        """Close the HTTP client manually"""
        if self.client:
            await self.client.aclose()
            self.client = None

    # =========================
    # AUTHENTICATION
    # =========================
    
    async def login(self, branch_id: str) -> bool:
        """Login with credentials and establish session"""
        if self.is_logged_in:
            return True
        if not self.client:
            raise RuntimeError("HTTP client not initialised")

        auth_mode = os.getenv("AUTH_MODE", AUTH_MODE).lower()

        if auth_mode == "cookie":
            if not self.session_cookies:
                logger.error("❌ Cookie mode selected but no cookies provided. Set SESSION_COOKIE env var.")
                return False
            self.is_logged_in = True
            return True

        elif auth_mode == "credential":
            try:
                await self._login_with_credentials()
                self.is_logged_in = True
                return True
            except Exception as e:
                logger.error(f"❌ Login failed: {e}")
                return False

        else:  # auto mode
            if self.session_cookies:
                self.is_logged_in = True
                return True

            try:
                await self._login_with_credentials()
                self.is_logged_in = True
                return True
            except Exception as e:
                logger.error(f"❌ Login failed: {e}")
                return False 

    async def _login_with_credentials(self) -> None:
        """Perform login with username/password + 2FA"""
        assert self.client is not None
        
        base_url = self.system_config["base_url"]
        login_endpoint = self.system_config["login_endpoint"]
        username = self.username
        password = self.password
        requires_otp = self.system_config["requires_otp"]
        requires_captcha = self.system_config["requires_captcha"]
        
        logger.info(f"🔍 Getting login page...")
        login_page_resp = await self.client.get(f"{base_url}/")
        login_page_resp.raise_for_status()
        
        # Extract cookies from login page (XSRF-TOKEN is usually set here)
        for cookie_name, cookie_value in login_page_resp.cookies.items():
            self.session_cookies[cookie_name] = cookie_value
        
        # Also check client jar
        for cookie in self.client.cookies.jar:
            self.session_cookies[cookie.name] = cookie.value
        
        # Extract XSRF-TOKEN from HTML if not in cookies (Laravel/Express apps often put it in meta tag)
        if "XSRF-TOKEN" not in self.session_cookies and "xsrf-token" not in self.session_cookies:
            html_text = login_page_resp.text
            # Try meta tag: <meta name="csrf-token" content="...">
            csrf_match = re.search(r'<meta\s+name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
            if csrf_match:
                self.session_cookies["XSRF-TOKEN"] = csrf_match.group(1)
            else:
                # Try window.Laravel.csrfToken or similar
                csrf_match = re.search(r'(?:window\.(?:Laravel|app)\.csrfToken|csrfToken)\s*[:=]\s*["\']([^"\']+)["\']', html_text, re.IGNORECASE)
                if csrf_match:
                    self.session_cookies["XSRF-TOKEN"] = csrf_match.group(1)
        
        captcha = None
        if requires_captcha:
            captcha = _extract_captcha(login_page_resp.text)

        twofa_code = None
        if requires_otp:
            otp_url = self.otp_url
            if otp_url:
                try:
                    twofa_code = get_otp_code_from_url(otp_url)
                except Exception as e:
                    logger.warning(f"⚠️ Failed to generate real-time 2FA code: {e}")
            
            if not twofa_code:
                twofa_code = os.getenv("TWOFA_CODE", self.system_config.get("twofa_code"))
                if not twofa_code:
                    logger.warning("⚠️ No 2FA code provided, using placeholder '123456'")
                    twofa_code = "123456"
                else:
                    logger.info(f"🔐 Using manual 2FA code: {twofa_code}")
        else:
            logger.info("🔐 OTP not required for this system")
 
        # Build device_info from user agent
        user_agent_str = self.user_agent
        # Extract OS and browser info from user agent
        os_info = "Windows NT 10.0"  # Default, can be extracted from user_agent if needed
        browser_match = re.search(r'Chrome/([\d.]+)', user_agent_str)
        chrome_version = browser_match.group(1) if browser_match else "143.0.0.0"
        description = f"Chrome {chrome_version} ({os_info})"
        
        device_info = {
            "os": os_info,
            "description": description,
            "display": description,
            "user_agent": user_agent_str,
            "latitude": None,
            "longitude": None,
            "address": ""
        }
        
        login_payload = {
            "email": username,
            "password": password,
            "device_info": device_info
        }
        
        if requires_captcha and captcha:
            login_payload["captcha"] = captcha
            
        if requires_otp and twofa_code:
            #login_payload["2fa_code"] = input("Enter 2FA code: ")
            login_payload["2fa_code"] = twofa_code
            
        login_resp = await self.client.post(
            f"{base_url}{login_endpoint}",
            json=login_payload,
            headers={
                'accept': 'application/json',
                'accept-language': 'en-US,en;q=0.9',
                'content-type': 'application/json',
                'origin': base_url,
                'referer': f'{base_url}/',
                'user-agent': HEADERS['user-agent'],
                'X-Requested-With': 'XMLHttpRequest'
            },
            timeout=30
        )
        login_resp.raise_for_status()

        # Extract cookies from response (httpx stores them in response.cookies)
        for cookie_name, cookie_value in login_resp.cookies.items():
            self.session_cookies[cookie_name] = cookie_value
        
        # Check if XSRF-TOKEN is in login response cookies
        if "XSRF-TOKEN" in login_resp.cookies or "xsrf-token" in login_resp.cookies:
            xsrf_cookie = login_resp.cookies.get("XSRF-TOKEN") or login_resp.cookies.get("xsrf-token")
            self.session_cookies["XSRF-TOKEN"] = xsrf_cookie
        
        # Also extract from Set-Cookie headers directly (fallback)
        if "set-cookie" in login_resp.headers:
            set_cookie_headers = login_resp.headers.get_list("set-cookie") if hasattr(login_resp.headers, 'get_list') else [login_resp.headers.get("set-cookie", "")]
            for set_cookie_header in set_cookie_headers:
                if set_cookie_header:
                    # Check for XSRF-TOKEN in Set-Cookie header
                    if "XSRF-TOKEN" in set_cookie_header or "xsrf-token" in set_cookie_header:
                        xsrf_match = re.search(r'(?:XSRF-TOKEN|xsrf-token)=([^;]+)', set_cookie_header, re.IGNORECASE)
                        if xsrf_match:
                            xsrf_value = urllib.parse.unquote(xsrf_match.group(1).strip())
                            self.session_cookies["XSRF-TOKEN"] = xsrf_value
                    # Parse other cookies
                    cookie_match = re.search(r'([^=]+)=([^;]+)', set_cookie_header)
                    if cookie_match:
                        cookie_name = cookie_match.group(1).strip()
                        cookie_value = cookie_match.group(2).strip()
                        if cookie_name.lower() not in ['path', 'domain', 'expires', 'max-age', 'secure', 'httponly', 'samesite']:
                            self.session_cookies[cookie_name] = cookie_value
        
        # Also extract from client's cookie jar (in case httpx auto-stored them)
        for cookie in self.client.cookies.jar:
            self.session_cookies[cookie.name] = cookie.value

        try:
            login_data = login_resp.json()
            
            
            # Check if login succeeded (status=True AND no error)
            has_error = login_data.get("error")
            has_success = login_data.get("success") or login_data.get("status") == True
            
            if has_success and not has_error:
                logger.info(f"✅ Login successful for {self.system_name} system")
            else:
                error_msg = login_data.get("error") or login_data.get("message", "Unknown error")
                logger.error(f"❌ Login failed for {self.system_name} system: {error_msg}")
                raise RuntimeError(f"Login failed for {self.system_name} system: {error_msg}")
                
        except Exception as e:
            logger.error(f"❌ Failed to parse login response: {e}")
            raise RuntimeError(f"Login response is not valid JSON: {e}")

        if not self.session_cookies:
            logger.error(f"❌ Login succeeded but no cookies received from {self.system_name} system")
            raise RuntimeError(f"Login succeeded but no cookies received from {self.system_name} system")

        # httpx should have automatically stored cookies from login response
        # But ensure we have them in session_cookies dict and client jar
        _ensure_i18n_cookie(self.session_cookies)
        
        # Add cookies to jar if not already there (httpx may have auto-added them)
        for cookie_name, cookie_value in self.session_cookies.items():
            # Check if cookie already exists in jar
            existing = self.client.cookies.get(cookie_name)
            if not existing or existing != cookie_value:
                # Add to jar with proper domain
                _add_cookies_to_jar(self.client, {cookie_name: cookie_value}, self.system_config["base_url"])
        
        # Verify cookies
        jar_cookies = {cookie.name: cookie.value for cookie in self.client.cookies.jar}
        
        # Ensure critical cookies are present
        required_cookies = ['session']
        missing = [c for c in required_cookies if c not in self.session_cookies and c not in jar_cookies]
        if missing:
            logger.error(f"❌ CRITICAL: Missing required cookies: {missing}")
            raise RuntimeError(f"Missing required cookies after login: {missing}")
        
        # For accounts that require XSRF-TOKEN, try fetching it from dashboard page
        if "XSRF-TOKEN" not in self.session_cookies and "xsrf-token" not in self.session_cookies:
            try:
                dashboard_resp = await self.client.get(f"{base_url}/", timeout=10)
                
                if dashboard_resp.status_code == 200:
                    # Check cookies from dashboard page
                    for cookie_name, cookie_value in dashboard_resp.cookies.items():
                        if cookie_name in ["XSRF-TOKEN", "xsrf-token"]:
                            self.session_cookies[cookie_name] = cookie_value
                            _add_cookies_to_jar(self.client, {cookie_name: cookie_value}, base_url)
                    
                    # Also check client jar after dashboard visit
                    for cookie in self.client.cookies.jar:
                        if cookie.name in ["XSRF-TOKEN", "xsrf-token"]:
                            self.session_cookies[cookie.name] = cookie.value
                    
                    # Try extracting from HTML if still not found
                    if "XSRF-TOKEN" not in self.session_cookies and "xsrf-token" not in self.session_cookies:
                        html_text = dashboard_resp.text
                        csrf_match = re.search(r'<meta\s+name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
                        if csrf_match:
                            self.session_cookies["XSRF-TOKEN"] = csrf_match.group(1)
                        else:
                            csrf_match = re.search(r'(?:window\.(?:Laravel|app)\.csrfToken|csrfToken)\s*[:=]\s*["\']([^"\']+)["\']', html_text, re.IGNORECASE)
                            if csrf_match:
                                self.session_cookies["XSRF-TOKEN"] = csrf_match.group(1)
            except Exception as e:
                logger.warning(f"⚠️ Failed to fetch XSRF-TOKEN from dashboard: {e}")

    async def _renew_session(self) -> bool:
        """Refresh the session by re-authenticating (thread-safe with lock)"""
        async with self._session_lock:
            # Check if another task already refreshed while we were waiting
            if self.is_logged_in and self.session_cookies:
                # Quick validation that session still works
                try:
                    test_response = await self.client.get(f"{self.system_config['base_url']}/", timeout=5)
                    if test_response.status_code == 200:
                        logger.info("✅ Session already refreshed by another task")
                        return True
                except:
                    pass  # If validation fails, proceed with refresh
            
            logger.info("🔄 Refreshing expired session...")
            try:
                self.session_cookies.clear()
                self.is_logged_in = False
                
                try:
                    await asyncio.wait_for(self._login_with_credentials(), timeout=SESSION_REFRESH_TIMEOUT)
                    if not self.session_cookies:
                        logger.error("❌ Session refresh failed: No cookies received")
                        return False
                    
                    _add_cookies_to_jar(self.client, self.session_cookies, self.system_config["base_url"])
                    
                    # Test the refreshed session with a simple API call
                    try:
                        test_response = await self.client.get(f"{self.system_config['base_url']}/")
                        if test_response.status_code == 200:
                            self.is_logged_in = True
                            logger.info("✅ Session refreshed and validated successfully")
                            return True
                        else:
                            logger.error(f"❌ Session refresh failed validation: {test_response.status_code}")
                            return False
                    except Exception as e:
                        logger.error(f"❌ Session refresh validation failed: {e}")
                        return False
                    
                except asyncio.TimeoutError:
                    logger.error("❌ Session refresh timed out")
                    return False
                except Exception as e:
                    logger.error(f"❌ Session refresh failed during login: {e}")
                    return False
                    
            except Exception as e:
                logger.error(f"❌ Session refresh failed: {e}")
                return False

    # =========================
    # REPORT DOWNLOAD METHODS
    # =========================
    
    async def _download_report_pagination(self, report_type: str, report_date: str, report_config: dict) -> dict:
        """Unified pagination method for all report types"""
        try:
            logger.info(f"📊 Starting {report_config['name']} download...")
            
            if hasattr(self, 'system_branch_mapping') and self.system_branch_mapping:
                branch_mapping = self.system_branch_mapping
            else:
                branch_mapping = BRAND_TO_BRANCH_MAP
            
            branch_ids = []
            for brand_info in branch_mapping.values():
                if isinstance(brand_info, dict) and "branch_id" in brand_info:
                    branch_ids.append(brand_info["branch_id"])
                elif isinstance(brand_info, int):
                    branch_ids.append(brand_info)
            
            download_method = "export download" if report_type == "transaction" else "pagination download"
            logger.info(f"📋 Found {len(branch_ids)} brands for {report_config['name']} {download_method}")
            
            # Process transaction lists SEQUENTIALLY to avoid export collision
            if report_type == "transaction":
                logger.info("⚙️ Processing transaction lists sequentially (export-based method)")
                results = []
                for i, branch_id_num in enumerate(branch_ids):
                    try:
                        result = await self._download_single_report(report_type, report_date, str(branch_id_num), report_config)
                        results.append(result)
                        
                        # Always wait between brands to prevent rate limiting (even if current brand failed)
                        if i < len(branch_ids) - 1:
                            await asyncio.sleep(15)
                    except Exception as e:
                        results.append(e)
            else:
                # Process bank and expenses concurrently (works fine)
                download_tasks = []
                for branch_id_num in branch_ids:
                    download_task = self._download_single_report(report_type, report_date, str(branch_id_num), report_config)
                    download_tasks.append(download_task)
                
                results = await asyncio.gather(*download_tasks, return_exceptions=True)
            
            successful_downloads = 0
            failed_downloads = 0
            no_data_downloads = 0
            failed_branches = []
            no_data_branches = []
            details = {}
            
            for i, result in enumerate(results):
                branch_id = branch_ids[i]
                brand_name = self._get_brand_name(branch_id)
                
                if isinstance(result, Exception):
                    failed_downloads += 1
                    failed_branches.append(brand_name)
                    details[brand_name] = {"status": "failed", "error": str(result)}
                    logger.error(f"❌ {report_config['name']} failed for {brand_name}: {str(result)}")
                elif result == "NO_DATA":
                    successful_downloads += 1
                    no_data_downloads += 1
                    no_data_branches.append(brand_name)
                    details[brand_name] = {"status": "no_data", "error": None}
                elif result:
                    successful_downloads += 1
                    details[brand_name] = {"status": "success", "error": None}
                else:
                    failed_downloads += 1
                    failed_branches.append(brand_name)
                    details[brand_name] = {"status": "failed", "error": "Download returned False"}
                    logger.error(f"❌ {report_config['name']} download failed for {brand_name}")
            
            if failed_downloads > 0:
                logger.info(f"{report_config['name']} completed with some failures")
                logger.info(f"Missing reports for: {', '.join(failed_branches)}")
            if no_data_downloads > 0:
                logger.info(f"No data for: {', '.join(no_data_branches)}")
            
            return {
                "success": successful_downloads > 0,
                "total": len(branch_ids),
                "successful": successful_downloads,
                "failed": failed_branches,
                "no_data": no_data_branches,
                "details": details
            }
            
        except Exception as e:
            logger.error(f"❌ Error in {report_config['name']} pagination method: {str(e)}")
            return {"success": False, "total": 0, "successful": 0, "failed": [], "details": {"error": str(e)}}

    async def _download_single_report(self, report_type: str, report_date: str, branch_id: str, report_config: dict) -> bool:
        """Download a single report for a specific branch"""
        try:
            if report_type == "transaction":
                return await self._download_transaction_export(report_date, branch_id, report_config)
            elif report_config.get('multi_currency', False):
                # Get workflow_type from client attribute (set in main.py)
                workflow_type = getattr(self, 'expenses_workflow_type', 'daily')
                return await self._download_expenses_with_currencies(report_date, branch_id, report_config, workflow_type)
            else:
                return await self._download_single_currency_report(report_type, report_date, branch_id, report_config)
                
        except Exception as e:
            logger.error(f"❌ Error downloading {report_config['name']} for branch {branch_id}: {str(e)}")
            return False


    async def _download_expenses_with_currencies(self, report_date: str, branch_id: str, report_config: dict, workflow_type: str = "daily") -> bool:
        """Download expenses report for brand's currency and/or USD
        
        Args:
            workflow_type: "daily" (both currencies), "team" (team currency only), "usd" (USD only)
        """
        try:
            branch_id_str = str(branch_id)
            brand_name = self._get_brand_name(branch_id_str)
            
            # Get brand's currency ID from config mapping
            brand_currency_id = get_currency_id_for_brand(brand_name)
            
            if not brand_currency_id:
                from config import BRAND_TO_CURRENCY_ID_MAP
                logger.warning(f"⚠️ No currency ID found for brand '{brand_name}' (branch_id: {branch_id_str})")
                
                # Check case-insensitive match
                for key in BRAND_TO_CURRENCY_ID_MAP.keys():
                    if key.upper() == brand_name.upper():
                        brand_currency_id = BRAND_TO_CURRENCY_ID_MAP[key]
                        break
                
                if not brand_currency_id:
                    logger.warning(f"⚠️ Creating empty report for brand {brand_name}")
                    return await self._save_empty_expenses(branch_id, report_date, workflow_type)
            
            # Determine which currencies to download based on workflow type
            USD_CURRENCY_ID = 143
            
            if workflow_type == "team":
                # Team Expenses: ONLY brand currency
                currency_ids = [brand_currency_id]
                logger.info(f"📋 Branch {branch_id} ({brand_name}): downloading TEAM expenses (currency {brand_currency_id} only)")
            elif workflow_type == "usd":
                # HQ USD: ONLY USD
                currency_ids = [USD_CURRENCY_ID]
                logger.info(f"📋 Branch {branch_id} ({brand_name}): downloading USD expenses (currency {USD_CURRENCY_ID} only)")
            else:
                # Daily Report: Brand currency + USD (default behavior)
                currency_ids = [brand_currency_id, USD_CURRENCY_ID]
                logger.info(f"📋 Branch {branch_id} ({brand_name}): downloading expenses for currencies {currency_ids} (brand currency + USD)")
            
            # Populate currency name mapping for the currencies we're using
            brand_currency_name = BRAND_TO_CURRENCY_MAP.get(brand_name, "THB")  # Get from config, default to THB
            self.currency_id_to_name[brand_currency_id] = brand_currency_name
            self.currency_id_to_name[USD_CURRENCY_ID] = "USD"
            
            combined_data = []
            currencies_with_data = []
            
            for currency_id in currency_ids:
                try:
                    # Download with retry until complete
                    data = await self._download_expenses_with_retry(branch_id, currency_id, report_date)
                    
                    # Add delay after each currency download (except the last one)
                    if currency_ids.index(currency_id) < len(currency_ids) - 1:
                        await asyncio.sleep(2.0)  # Delay to prevent rate limiting
                    
                    if data is None:
                        logger.error(f"❌ Failed to download complete data for branch {branch_id}, currency {currency_id}")
                        continue
                    elif data and len(data) > 0:
                        for record in data:
                            record['currency_id'] = currency_id
                            record['currency'] = self._get_currency_name(currency_id)
                        
                        combined_data.extend(data)
                        currencies_with_data.append(currency_id)
                        
                except Exception as e:
                    logger.warning(f"⚠️ Error fetching currency {currency_id} for branch {branch_id}: {e}")
                    continue
            
            if combined_data:
                return await self._save_combined_expenses(branch_id, combined_data, currencies_with_data, report_date, workflow_type)
            else:
                return await self._save_empty_expenses(branch_id, report_date, workflow_type)
                
        except Exception as e:
            logger.error(f"❌ Error in _download_expenses_with_currencies for branch {branch_id}: {str(e)}")
            return False

    async def _download_single_currency_report(self, report_type: str, report_date: str, branch_id: str, report_config: dict) -> bool:
        """Download single currency report (bank) with retry logic"""
        max_retries = REPORT_DOWNLOAD_MAX_RETRIES
        base_delay = REPORT_DOWNLOAD_RETRY_DELAY
        
        for attempt in range(max_retries):
            try:
                if report_type == "bank":
                    payload = {
                        "branch_id": str(branch_id),
                        "page": 1,
                        "paginate": 100,
                        "sort": "id,desc",
                        "limit": 1000,
                        "status": [0, 1],
                        "from_date": report_date,
                        "to_date": report_date
                    }
                else:
                    logger.error(f"❌ Unsupported report type: {report_type}")
                    return False
                
                async with get_download_semaphore():
                    # Build headers - httpx will send cookies from jar automatically
                    # We only need to add CSRF token and other headers
                    headers = _mk_headers(
                        self.session_cookies,
                        referer=f"{self.system_config['base_url']}/",
                        system_name=self.system_name
                    )
                    
                    # Remove Cookie header - let httpx send from jar to avoid duplicates
                    if "Cookie" in headers:
                        del headers["Cookie"]
                    
                    response = await self.client.post(
                        f"{self.system_config['base_url']}{report_config['endpoint']}",
                        json=payload,
                        headers=headers,
                        timeout=REQUEST_TIMEOUT
                    )
                
                if response.status_code != 200:
                    if attempt < max_retries - 1:
                        delay = base_delay * (2 ** attempt)
                        logger.warning(f"⚠️ API call failed for branch {branch_id}: {response.status_code}. Retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                        await asyncio.sleep(delay)
                        continue
                    else:
                        logger.error(f"❌ API call failed for branch {branch_id}: {response.status_code}")
                        logger.error(f"❌ PAYLOAD MISMATCH for {report_type} - Check payload: {payload}")
                        return False
                
                data = response.json()
                
                # Check for authentication errors
                if isinstance(data, dict):
                    if data.get('message') in ['The token has been blacklisted', 'Unauthenticated.']:
                        if attempt < max_retries - 1:
                            logger.warning(f"⚠️ Authentication error for branch {branch_id}: {data.get('message')}. Refreshing session and retrying (attempt {attempt + 1}/{max_retries})")
                            if await self._renew_session():
                                await asyncio.sleep(2)
                                continue
                            else:
                                delay = base_delay * (2 ** attempt)
                                await asyncio.sleep(delay)
                                continue
                        else:
                            logger.error(f"❌ Re-authentication failed for branch {branch_id} after {max_retries} attempts")
                            return False
                
                # Parse response for bank report
                if 'data' not in data or 'list' not in data['data']:
                    if attempt < max_retries - 1:
                        delay = base_delay * (2 ** attempt)
                        logger.warning(f"⚠️ Invalid response structure for branch {branch_id}. Retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                        await asyncio.sleep(delay)
                        continue
                    else:
                        logger.error(f"❌ Invalid response structure for branch {branch_id}")
                        logger.error(f"❌ PAYLOAD MISMATCH for bank - Check payload: {payload}")
                        return False
                
                report_data = data['data']['list']
                pagination = data['data'].get('pagination', {})
                
                # Handle pagination
                if pagination:
                    last_page = pagination.get('last_page', 1)
                    if last_page > 1:
                        for page in range(2, last_page + 1):
                            payload['page'] = page
                            page_response = await self.client.post(
                                f"{self.system_config['base_url']}{report_config['endpoint']}",
                                json=payload,
                                timeout=REQUEST_TIMEOUT
                            )
                            if page_response.status_code == 200:
                                page_data = page_response.json()
                                if 'data' in page_data and 'list' in page_data['data']:
                                    report_data.extend(page_data['data']['list'])
                            
                            if page < last_page:
                                delay = random.uniform(1, 3)
                                await asyncio.sleep(delay)
                
                if report_data:
                    brand_name = self._get_brand_name(branch_id)
                    folder_structure = self._create_folders(report_type, report_date, brand_name)
                    csv_filename = f"{brand_name}_{report_config['file_name']}_{report_date}.csv"
                    csv_path = os.path.join(folder_structure, csv_filename)
                    
                    logger.info(f"💾 Saving {len(report_data)} records to: {csv_path}")
                    success_csv = await self._save_csv(report_data, csv_path)
                    if success_csv:
                        logger.info(f"💾 {report_config['name']} saved: {csv_path}")
                        return True
                    else:
                        logger.error(f"❌ Failed to save {report_config['name']} for branch {branch_id}")
                        return False
                else:
                    logger.info(f"No {report_config['name']} Records for branch {branch_id} on {report_date}")
                    brand_name = self._get_brand_name(branch_id)
                    folder_structure = self._create_folders(report_type, report_date, brand_name)
                    csv_filename = f"{brand_name}_{report_config['file_name']}_{report_date}.csv"
                    csv_path = os.path.join(folder_structure, csv_filename)
                    
                    empty_data = []
                    success_csv = await self._save_csv(empty_data, csv_path)
                    if success_csv:
                        logger.info(f"✅ Empty {report_config['name']} CSV created for {brand_name} (no data)")
                        return "NO_DATA"
                    else:
                        logger.error(f"❌ Failed to create empty CSV for {brand_name}")
                        return False
                        
            except Exception as e:
                if attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt)
                    logger.warning(f"⚠️ Exception downloading {report_config['name']} for branch {branch_id}: {e}. Retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                    await asyncio.sleep(delay)
                    continue
                else:
                    logger.error(f"❌ Max retries exceeded for {report_config['name']} - branch {branch_id}: {str(e)}")
                    return False
        
        return False

    # =========================
    # TRANSACTION EXPORT-BASED DOWNLOAD
    # =========================

    async def _download_transaction_export(self, report_date: str, branch_id: str, report_config: dict) -> bool:
        """Download transaction list using export method"""
        try:
            brand_name = self._get_brand_name(branch_id)
            logger.info(f"📊 Starting export-based download for {brand_name} (branch {branch_id})")
            
            existing_export_ids = await self._get_export_baseline(branch_id)
            logger.info(f"📋 Baseline: {len(existing_export_ids)} existing exports for branch {branch_id}")
            
            # FinBook requires branch_id as string, 4896 requires integer
            branch_id_value = str(branch_id) if self.system_name == "finbook" else int(branch_id)
            
            export_payload = {
                "branch_id": branch_id_value,
                "see_all": 1,
                "list_key": "list",
                "file_name": "AllTransactionList",
                "export": 1,
                "is_all": 1,
                "paginate": 10,
                "sort": "id,desc",
                "from_date": f"{report_date} 00:00:00",
                "to_date": f"{report_date} 23:59:59"
            }
            
            # Retry logic for "Too Many Attempts" error
            max_retries = REPORT_DOWNLOAD_MAX_RETRIES
            base_delay = REPORT_DOWNLOAD_RETRY_DELAY
            retry_delays = [base_delay * (i + 1) for i in range(max_retries)]
            trigger_data = None
            
            for attempt in range(max_retries):
                async with get_download_semaphore():
                    trigger_response = await self.client.post(
                        f"{self.system_config['base_url']}{report_config['endpoint']}",
                        json=export_payload,
                        timeout=REQUEST_TIMEOUT
                    )
                
                if trigger_response.status_code != 200:
                    logger.error(f"❌ Export trigger failed for branch {branch_id}: {trigger_response.status_code}")
                    return False
                
                trigger_data = trigger_response.json()
                
                if trigger_data.get("success"):
                    logger.info(f"✅ Export triggered for branch {branch_id}")
                    break
                
                error_msg = trigger_data.get("message", "Unknown error")
                
                # Check for "Unauthenticated" error - refresh session and retry
                if "Unauthenticated" in error_msg:
                    if attempt < max_retries - 1:
                        logger.warning(f"⚠️ Session expired for branch {branch_id}, refreshing session and retrying (attempt {attempt + 2}/{max_retries})")
                        session_renewed = await self._renew_session()
                        if session_renewed:
                            await asyncio.sleep(2)
                            continue
                        else:
                            logger.error(f"❌ Session renewal failed for branch {branch_id}")
                            return False
                    else:
                        logger.error(f"❌ Export trigger failed after {max_retries} attempts for branch {branch_id}: {error_msg}")
                        return False
                
                # Check for "Too Many Attempts" error
                elif "Too Many Attempts" in error_msg:
                    if attempt < max_retries - 1:
                        wait_time = retry_delays[attempt]
                        logger.warning(f"⚠️ Too Many Attempts for branch {branch_id}, waiting {wait_time}s before retry {attempt + 2}/{max_retries}")
                        await asyncio.sleep(wait_time)
                        
                        # Refresh session after long wait to prevent expiration
                        logger.info(f"🔄 Refreshing session after {wait_time}s wait to prevent expiration...")
                        session_renewed = await self._renew_session()
                        if not session_renewed:
                            logger.error(f"❌ Session renewal failed for branch {branch_id}")
                            return False
                        
                        continue
                    else:
                        logger.error(f"❌ Export trigger failed after {max_retries} attempts for branch {branch_id}: {error_msg}")
                        return False
                else:
                    logger.error(f"❌ Export trigger unsuccessful for branch {branch_id}: {error_msg}")
                    return False
            
            if not trigger_data or not trigger_data.get("success"):
                logger.error(f"❌ Export trigger failed for branch {branch_id}")
                return False
            
            export_id = await self._poll_export_list(branch_id, existing_export_ids)
            if not export_id:
                logger.error(f"❌ Export not found for branch {branch_id}")
                return False
            
            download_info = await self._trigger_export_download(branch_id, export_id)
            
            if not download_info:
                logger.error(f"❌ Could not trigger download for branch {branch_id}")
                return False
            
            # Decode and save file
            base64_content = download_info.get('base64')
            if not base64_content:
                logger.error(f"❌ No base64 content in download info for branch {branch_id}")
                return False
            
            try:
                # Extract base64 from data URI if needed
                if base64_content.startswith('data:') and 'base64,' in base64_content:
                    base64_content = base64_content.split('base64,', 1)[1]
                
                # Clean and decode
                base64_content = re.sub(r'\s+', '', base64_content)
                base64_content = re.sub(r'[^A-Za-z0-9+/=]', '', base64_content)
                
                # Add padding if needed
                missing_padding = len(base64_content) % 4
                if missing_padding:
                    base64_content += '=' * (4 - missing_padding)
                
                file_content = base64.b64decode(base64_content)
                
            except Exception as e:
                logger.error(f"❌ Failed to decode base64 for branch {branch_id}: {str(e)}")
                return False
            
            # Save as CSV
            folder_structure = self._create_folders("transaction", report_date, brand_name)
            csv_filename = f"{brand_name}_TransactionList_{report_date}.csv"
            csv_path = os.path.join(folder_structure, csv_filename)
            
            try:
                import io
                file_extension = download_info.get('file_extension', 'xlsx')
                
                if file_extension == 'xlsx':
                    try:
                        df = pd.read_excel(io.BytesIO(file_content), engine='openpyxl')
                        
                        # Verify brand and date before saving
                        
                        if not df.empty:
                            id_column = None
                            for col in df.columns:
                                if col.upper() in ['ID', 'TRANSACTION ID', 'TXN ID']:
                                    id_column = col
                                    break
                            
                            if id_column:
                                if not self._verify_brand_and_date(df, id_column, brand_name, report_date):
                                    logger.error(f"❌ BRAND/DATE MISMATCH: Expected {brand_name} + {report_date}")
                                    logger.error(f"   Export ID: {export_id}, Branch ID: {branch_id}")
                                    logger.error(f"   First 3 IDs: {df[id_column].head(3).tolist()}")
                                    logger.error(f"   FILE NOT SAVED - Data integrity protected")
                                    return False
                                logger.info(f"✅ Brand and date verified: {brand_name} + {report_date}")
                        
                        # Save CSV with proper quoting to prevent parsing errors
                        # Fields with commas need to be quoted, otherwise they cause "Expected X fields, saw Y" errors
                        import csv
                        df.to_csv(
                            csv_path, 
                            index=False, 
                            encoding='utf-8-sig',
                            quoting=csv.QUOTE_MINIMAL,  # Quote fields that contain commas/quotes
                            escapechar=None  # Use double quotes for escaping
                        )
                        logger.info(f"✅ Transaction list saved: {csv_path}")
                        return True
                    except Exception:
                        logger.warning(f"⚠️ Excel conversion failed, trying alternative encodings...")
                
                for encoding in ['utf-8', 'utf-8-sig', 'latin-1', 'cp1252', 'iso-8859-1']:
                    try:
                        text_content = file_content.decode(encoding)
                        with open(csv_path, 'w', encoding='utf-8-sig', newline='') as f:
                            f.write(text_content)
                        logger.info(f"✅ Transaction list saved: {csv_path}")
                        return True
                    except (UnicodeDecodeError, Exception):
                        continue
                
                with open(csv_path, 'wb') as f:
                    f.write(file_content)
                logger.warning(f"⚠️ Saved as binary: {csv_path}")
                return True
                
            except Exception as e:
                logger.error(f"❌ Failed to save file for branch {branch_id}: {str(e)}")
                return False
            
        except Exception as e:
            logger.error(f"❌ Error in export-based transaction download for branch {branch_id}: {str(e)}")
            return False

    async def _get_export_baseline(self, branch_id: str) -> set:
        """Get existing export IDs before triggering"""
        try:
            # FinBook requires branch_id as string, 4896 requires integer
            branch_id_value = str(branch_id) if self.system_name == "finbook" else int(branch_id)
            
            list_payload = {
                "branch_id": branch_id_value,
                "page": 1,
                "paginate": 10,
                "sort": "id,desc",
                "dropdown": ["export_report_name", "all_admin"],
                "limit": 50
            }
            
            existing_export_ids = set()
            async with get_download_semaphore():
                baseline_response = await self.client.post(
                    f"{self.system_config['base_url']}/api/report/export-report",
                    json=list_payload,
                    timeout=REQUEST_TIMEOUT
                )
            
            if baseline_response.status_code == 200:
                baseline_data = baseline_response.json()
                baseline_exports = baseline_data.get("list", [])
                
                for export in baseline_exports:
                    if export.get("report_name") == "AllTransactionList":
                        existing_export_ids.add(export.get("id"))
            
            logger.info(f"📋 Baseline: {len(existing_export_ids)} existing exports for branch {branch_id}")
            return existing_export_ids
            
        except Exception as e:
            logger.error(f"❌ Error getting export baseline: {str(e)}")
            return set()

    async def _poll_export_list(self, branch_id: str, existing_export_ids: set, max_wait: int = 90, poll_interval: int = 4):
        """Poll export list until new report appears"""
        try:
            import time
            # FinBook requires branch_id as string, 4896 requires integer
            branch_id_value = str(branch_id) if self.system_name == "finbook" else int(branch_id)
            
            list_payload = {
                "branch_id": branch_id_value,
                "page": 1,
                "paginate": 10,
                "sort": "id,desc",
                "dropdown": ["export_report_name", "all_admin"],
                "limit": 50
            }
            
            start_time = time.time()
            
            # Initial wait: exports typically take 15-20 seconds to process
            # Wait 15 seconds before first check to reduce API requests
            logger.info(f"⏳ Waiting 15s before polling export list for branch {branch_id}...")
            await asyncio.sleep(15)
            
            poll_count = 0
            while time.time() - start_time < max_wait:
                poll_count += 1
                elapsed = int(time.time() - start_time)
                
                async with get_download_semaphore():
                    list_response = await self.client.post(
                        f"{self.system_config['base_url']}/api/report/export-report",
                        json=list_payload,
                        timeout=REQUEST_TIMEOUT
                    )
                
                if list_response.status_code != 200:
                    logger.warning(f"⚠️ Poll #{poll_count} failed for branch {branch_id} at {elapsed}s: HTTP {list_response.status_code}")
                    await asyncio.sleep(poll_interval)
                    continue
                
                list_data = list_response.json()
                
                # Check for authentication errors FIRST (before accessing "list")
                if list_data.get("message") == "Unauthenticated." or list_data.get("expired") == True:
                    logger.warning(f"⚠️ Session expired during polling for branch {branch_id} at {elapsed}s")
                    logger.info(f"🔄 Refreshing session and retrying poll...")
                    
                    session_renewed = await self._renew_session()
                    if session_renewed:
                        logger.info(f"✅ Session refreshed, continuing polling for branch {branch_id}")
                        await asyncio.sleep(2)  # Brief delay after refresh
                        continue
                    else:
                        logger.error(f"❌ Session renewal failed during polling for branch {branch_id}")
                        return None
                
                exports = list_data.get("list", [])
                
                # Count relevant exports
                transaction_exports = [e for e in exports if e.get("report_name") == "AllTransactionList"]
                new_exports = [e for e in transaction_exports if e.get("id") not in existing_export_ids]
                
                # Find NEW exports (not in baseline) that are completed
                for export in new_exports:
                    export_id = export.get("id")
                    status = export.get("completed")
                    is_downloadable = export.get("is_downloadable")
                    
                    logger.info(f"📋 Export {export_id}: status='{status}', downloadable={is_downloadable}")
                    
                    if status == "Completed" and is_downloadable == 1:
                        logger.info(f"✅ Found ready export {export_id} after {elapsed}s ({poll_count} polls)")
                        return export_id
                    elif status != "Completed":
                        logger.info(f"⏳ Export {export_id} still processing (status: {status})")
                
                await asyncio.sleep(poll_interval)
            
            elapsed = int(time.time() - start_time)
            logger.error(f"❌ Timeout after {elapsed}s ({poll_count} polls) for branch {branch_id}")
            return None
            
        except Exception as e:
            logger.error(f"❌ Error polling export list for branch {branch_id}: {str(e)}")
            return None

    async def _trigger_export_download(self, branch_id: str, export_id: int):
        """Trigger download for a specific export ID"""
        try:
            logger.info(f"📥 Triggering download for export {export_id}, branch {branch_id}...")
            
            # FinBook requires branch_id as string, 4896 requires integer
            branch_id_value = str(branch_id) if self.system_name == "finbook" else int(branch_id)
            
            download_payload = {
                "branch_id": branch_id_value,
                "id": export_id
            }
            
            async with get_download_semaphore():
                download_response = await self.client.post(
                    f"{self.system_config['base_url']}/api/report/download-export-report",
                    json=download_payload,
                    timeout=REQUEST_TIMEOUT
                )
            
            if download_response.status_code != 200:
                logger.error(f"❌ Download trigger failed for branch {branch_id}, export {export_id}: HTTP {download_response.status_code}")
                return None
            
            download_data = download_response.json()
            
            if download_data.get("data"):
                file_size = len(str(download_data["data"].get("base64", "")))
                logger.info(f"✅ Download response received: ~{file_size} chars for export {export_id}")
                return download_data["data"]
            
            logger.error(f"❌ No download data in response for branch {branch_id}, export {export_id}")
            logger.error(f"❌ Response structure: {list(download_data.keys())}")
            return None
            
        except Exception as e:
            logger.error(f"❌ Error triggering download for branch {branch_id}, export {export_id}: {str(e)}")
            return None

    async def _get_expenses_preview(self, branch_id: str, currency_id: int, report_date: str) -> int:
        """Get total record count before downloading actual data with retry logic"""
        payload = {
            "branch_id": str(branch_id),
            "page": 1,
            "paginate": 1,  # Just get 1 record to get total
            "sort": "id,desc",
            "limit": 1000,
            "currency_id": currency_id,
            "category_id": None,
            "from_date": report_date,
            "to_date": report_date
        }
        
        max_retries = REPORT_DOWNLOAD_MAX_RETRIES
        base_delay = REPORT_DOWNLOAD_RETRY_DELAY
        
        for attempt in range(max_retries):
            try:
                async with get_download_semaphore():
                    response = await self.client.post(
                        f"{self.system_config['base_url']}{REPORT_TYPES['expenses']['endpoint']}",
                        json=payload,
                        timeout=REQUEST_TIMEOUT
                    )
                
                if response.status_code != 200:
                    if attempt < max_retries - 1:
                        delay = base_delay * (2 ** attempt)
                        logger.warning(f"⚠️ Preview API call failed for branch {branch_id}, currency {currency_id}: {response.status_code}. Retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                        await asyncio.sleep(delay)
                        continue
                    else:
                        logger.warning(f"⚠️ Preview API call failed for branch {branch_id}, currency {currency_id}: {response.status_code}")
                        return 0
                
                data = response.json()
                
                # Check for "Too Many Attempts" error - retry
                if data.get('message') == 'Too Many Attempts.':
                    if attempt < max_retries - 1:
                        delay = base_delay * (2 ** attempt)
                        logger.warning(f"⚠️ Rate limited in preview for branch {branch_id}, currency {currency_id}. Retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                        await asyncio.sleep(delay)
                        continue
                    else:
                        logger.error(f"❌ Max retries exceeded for preview - branch {branch_id}, currency {currency_id}. Still rate limited.")
                        return 0
                
                # Check for "Unauthenticated" error - refresh session and retry
                if data.get('message') == 'Unauthenticated.':
                    if attempt < max_retries - 1:
                        logger.warning(f"⚠️ Session expired in preview for branch {branch_id}, currency {currency_id}. Refreshing session and retrying (attempt {attempt + 1}/{max_retries})")
                        await self._renew_session()
                        await asyncio.sleep(2)
                        continue
                    else:
                        logger.error(f"❌ Max retries exceeded for preview - branch {branch_id}, currency {currency_id}. Session refresh failed.")
                        return 0
                
                # Process successful response
                total = data.get("data", {}).get("pagination", {}).get("total", 0)

                # Check for API errors or unexpected response
                if not data.get("success") and not data.get("status") and total == 0:
                    if attempt < max_retries - 1:
                        delay = base_delay * (2 ** attempt)
                        logger.warning(f"⚠️ Unexpected response structure for branch {branch_id}, currency {currency_id}. Retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                        await asyncio.sleep(delay)
                        continue
                    else:
                        logger.error(f"❌ PAYLOAD MISMATCH for branch {branch_id}, currency {currency_id} - Check payload: {payload}")
                        return 0
                
                return total
                
            except Exception as e:
                if attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt)
                    logger.warning(f"⚠️ Exception in preview for branch {branch_id}, currency {currency_id}: {e}. Retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                    await asyncio.sleep(delay)
                    continue
                else:
                    logger.error(f"❌ Max retries exceeded for preview - branch {branch_id}, currency {currency_id}: {e}")
                    return 0
        
        return 0

    async def _download_expenses_data(self, branch_id: str, currency_id: int, report_date: str) -> list:
        """Download expenses data for specific currency"""
        payload = {
            "branch_id": str(branch_id),
            "page": 1,
            "paginate": 1000,  # Get all records
            "sort": "id,desc",
            "limit": 1000,
            "currency_id": currency_id,
            "category_id": None,
            "from_date": report_date,
            "to_date": report_date
        }
        
        max_retries = REPORT_DOWNLOAD_MAX_RETRIES
        base_delay = REPORT_DOWNLOAD_RETRY_DELAY
        
        for attempt in range(max_retries):
            try:
                def _extract_report_data(response_json: dict) -> list:
                    data_section = response_json.get("data", {})
                    if isinstance(data_section, dict):
                        report_data = data_section.get("list", [])
                        if not report_data:
                            report_data = data_section.get("data", [])
                        if not report_data:
                            report_data = data_section.get("results", [])
                        if not report_data:
                            report_data = data_section.get("items", [])
                    else:
                        report_data = data_section if isinstance(data_section, list) else []

                    if not report_data:
                        if 'list' in response_json:
                            report_data = response_json['list']
                        elif 'results' in response_json:
                            report_data = response_json['results']
                        elif 'items' in response_json:
                            report_data = response_json['items']
                        elif 'expenses' in response_json:
                            report_data = response_json['expenses']
                    return report_data

                async with get_download_semaphore():
                    response = await self.client.post(
                        f"{self.system_config['base_url']}{REPORT_TYPES['expenses']['endpoint']}",
                        json=payload,
                        timeout=REQUEST_TIMEOUT
                    )
                
                if response.status_code != 200:
                    logger.warning(f"⚠️ Expenses API call failed for branch {branch_id}, currency {currency_id}: {response.status_code}")
                    return []
                
                data = response.json()
                
                # Check for "Too Many Attempts" error
                if data.get('message') == 'Too Many Attempts.':
                    if attempt < max_retries - 1:
                        delay = base_delay * (2 ** attempt)
                        logger.warning(f"⚠️ Rate limited for branch {branch_id}, currency {currency_id}. Retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                        await asyncio.sleep(delay)
                        continue
                    else:
                        logger.error(f"❌ Max retries exceeded for branch {branch_id}, currency {currency_id}. Still rate limited.")
                        return []
                
                # Check for "Unauthenticated" error - refresh session and retry
                if data.get('message') == 'Unauthenticated.':
                    if attempt < max_retries - 1:
                        logger.warning(f"⚠️ Session expired for branch {branch_id}, currency {currency_id}. Refreshing session and retrying (attempt {attempt + 1}/{max_retries})")
                        await self._renew_session()
                        await asyncio.sleep(2)
                        continue
                    else:
                        logger.error(f"❌ Max retries exceeded for branch {branch_id}, currency {currency_id}. Session refresh failed.")
                        return []
                
                # Process successful response (page 1)
                report_data = _extract_report_data(data)
                
                # Check if response format is unexpected (possible payload mismatch)
                if not report_data and not data.get("success") and not data.get("status"):
                    logger.error(f"❌ PAYLOAD MISMATCH for branch {branch_id}, currency {currency_id} - Check payload: {payload}")

                # Handle pagination for expenses (some brands exceed 1000 records)
                pagination = data.get("data", {}).get("pagination", {}) if isinstance(data.get("data", {}), dict) else {}
                last_page = pagination.get("last_page", 1)
                try:
                    last_page = int(last_page)
                except (TypeError, ValueError):
                    last_page = 1

                if last_page > 1:
                    for page in range(2, last_page + 1):
                        page_payload = payload.copy()
                        page_payload["page"] = page

                        async with get_download_semaphore():
                            page_response = await self.client.post(
                                f"{self.system_config['base_url']}{REPORT_TYPES['expenses']['endpoint']}",
                                json=page_payload,
                                timeout=REQUEST_TIMEOUT
                            )

                        if page_response.status_code != 200:
                            raise RuntimeError(f"Expenses page {page} API call failed: {page_response.status_code}")

                        page_data = page_response.json()
                        if page_data.get('message') in ['Too Many Attempts.', 'Unauthenticated.']:
                            raise RuntimeError(f"Expenses page {page} failed: {page_data.get('message')}")

                        page_records = _extract_report_data(page_data)
                        if page_records:
                            report_data.extend(page_records)

                return report_data
                
            except Exception as e:
                if attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt)
                    logger.warning(f"⚠️ Exception for branch {branch_id}, currency {currency_id}: {e}. Retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                    await asyncio.sleep(delay)
                    continue
                else:
                    logger.error(f"❌ Max retries exceeded for branch {branch_id}, currency {currency_id}: {e}")
                    return []
        
        return []

    async def _download_expenses_with_retry(self, branch_id: str, currency_id: int, report_date: str) -> list:
        """Download expenses data with retry until complete"""
        # 1. Get expected count
        expected_count = await self._get_expenses_preview(branch_id, currency_id, report_date)
        
        if expected_count == 0:
            logger.info(f"ℹ️ No data for branch {branch_id}, currency {currency_id}")
            return []
    
        max_retries = REPORT_DOWNLOAD_MAX_RETRIES
        for attempt in range(max_retries):
            try:
                # 2. Download actual data
                actual_data = await self._download_expenses_data(branch_id, currency_id, report_date)
                
                # 3. Check if complete
                if len(actual_data) == expected_count:
                    logger.info(f"✅ Complete: {len(actual_data)}/{expected_count} records for branch {branch_id}, currency {currency_id}")
                    return actual_data
                else:
                    delay = REPORT_DOWNLOAD_RETRY_DELAY * (2 ** attempt)
                    logger.warning(f"⚠️ Incomplete: {len(actual_data)}/{expected_count} records for branch {branch_id}, currency {currency_id}. Retrying... (attempt {attempt + 1}/{max_retries})")
                    await asyncio.sleep(delay)
                    
            except Exception as e:
                if attempt < max_retries - 1:
                    delay = REPORT_DOWNLOAD_RETRY_DELAY * (2 ** attempt)
                    logger.warning(f"⚠️ Exception downloading branch {branch_id}, currency {currency_id}: {e}. Retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                    await asyncio.sleep(delay)
                    continue
                else:
                    logger.error(f"❌ Max retries exceeded for branch {branch_id}, currency {currency_id}: {e}")
                    return None
        
        logger.error(f"❌ Failed to download complete data for branch {branch_id}, currency {currency_id} after {max_retries} attempts")
        return None

    def _get_currency_name(self, currency_id: int) -> str:
        """Get currency name from ID using dynamic mapping from API"""
        if self.currency_id_to_name:
            return self.currency_id_to_name.get(currency_id, f"CURRENCY_{currency_id}")
        else:
            logger.warning(f"⚠️ Currency mapping not loaded, returning ID: {currency_id}")
            return f"CURRENCY_{currency_id}"

    async def _save_combined_expenses(self, branch_id: str, combined_data: list, currencies_with_data: list, report_date: str, workflow_type: str = "daily") -> bool:
        """Save combined multi-currency expenses data"""
        try:
            brand_name = self._get_brand_name(branch_id)
            
            # Determine folder structure based on workflow type
            if workflow_type in ["team", "usd"]:
                # Payment Listing folder structure
                folder_structure = self._create_payment_listing_folders(brand_name, workflow_type, report_date)
                # Simple date filename for Payment Listing
                excel_filename = f"{report_date.replace('-', '')}.xlsx"
            else:
                # Daily Report: use existing folder structure
                folder_structure = self._create_folders("expenses", report_date, brand_name)
                excel_filename = f"{brand_name}_ExpensesReport_{report_date}.xlsx"
            
            excel_path = os.path.join(folder_structure, excel_filename)
            
            if os.path.exists(excel_path):
                try:
                    with open(excel_path, 'r+b'):
                        pass
                    logger.info(f"🔄 File exists, will overwrite: {excel_path}")
                except PermissionError:
                    import time
                    timestamp = int(time.time())
                    excel_filename = f"{brand_name}_ExpensesReport_{report_date}_{timestamp}.xlsx"
                    excel_path = os.path.join(folder_structure, excel_filename)
                    logger.warning(f"⚠️ Original file locked, saving as: {excel_filename}")
            
            df = pd.DataFrame(combined_data)
            df.to_excel(excel_path, index=False)
            
            logger.info(f"💾 Combined expenses report saved: {excel_path}")
            return True
            
        except PermissionError as e:
            logger.error(f"❌ Permission denied saving expenses file: {e}")
            logger.error(f"❌ File may be open in Excel or another program: {excel_path}")
            return False
        except Exception as e:
            logger.error(f"❌ Error saving combined expenses: {e}")
            return False

    async def _save_empty_expenses(self, branch_id: str, report_date: str, workflow_type: str = "daily") -> bool:
        """Save empty expenses file"""
        try:
            brand_name = self._get_brand_name(branch_id)
            
            # Determine folder structure based on workflow type
            if workflow_type in ["team", "usd"]:
                # Payment Listing folder structure
                folder_structure = self._create_payment_listing_folders(brand_name, workflow_type, report_date)
                # Simple date filename for Payment Listing
                excel_filename = f"{report_date.replace('-', '')}.xlsx"
            else:
                # Daily Report: use existing folder structure
                folder_structure = self._create_folders("expenses", report_date, brand_name)
                excel_filename = f"{brand_name}_ExpensesReport_{report_date}.xlsx"
            
            excel_path = os.path.join(folder_structure, excel_filename)
            
            if os.path.exists(excel_path):
                try:
                    with open(excel_path, 'r+b'):
                        pass
                    logger.info(f"🔄 File exists, will overwrite: {excel_path}")
                except PermissionError:
                    import time
                    timestamp = int(time.time())
                    excel_filename = f"{brand_name}_ExpensesReport_{report_date}_{timestamp}.xlsx"
                    excel_path = os.path.join(folder_structure, excel_filename)
                    logger.warning(f"⚠️ Original file locked, saving as: {excel_filename}")
            
            empty_df = pd.DataFrame(columns=[
                'id', 'branch_bank_id', 'bank_name', 'owner_name', 'expenses_date_time', 
                'category', 'sub_category', 'currency', 'amount_in', 'amount_out', 
                'created', 'document', 'remark', 'currency_id'
            ])
            empty_df.to_excel(excel_path, index=False)
            
            logger.info(f"✅ Empty expenses report created: {excel_path}")
            return "NO_DATA"
            
        except PermissionError as e:
            logger.error(f"❌ Permission denied creating empty expenses file: {e}")
            logger.error(f"❌ File may be open in Excel or another program: {excel_path}")
            return False
        except Exception as e:
            logger.error(f"❌ Error creating empty expenses file: {e}")
            return False

    # =========================
    # MAIN ORCHESTRATOR
    # =========================
    
    async def run(self, report_type: str, report_date: str, branch_id: str = "1") -> dict:
        """Main method to run report download for specified type"""
        try:
            if report_type not in REPORT_TYPES:
                logger.error(f"❌ Invalid report type: {report_type}")
                return {"success": False, "total": 0, "successful": 0, "failed": [], "details": {"error": f"Invalid report type: {report_type}"}}
                
            report_config = REPORT_TYPES[report_type]
            
            if not await self.login(branch_id):
                return {"success": False, "total": 0, "successful": 0, "failed": [], "details": {"error": "Login failed"}}

            return await self._download_report_pagination(report_type, report_date, report_config)
                
        except Exception as e:
            logger.error(f"❌ Error in run method: {str(e)}")
            return {"success": False, "total": 0, "successful": 0, "failed": [], "details": {"error": str(e)}}

    # =========================
    # UTILITY FUNCTIONS
    # =========================
    
    def _get_brand_name(self, branch_id: str) -> str:
        """Get brand name from branch ID using system-specific mapping"""
        try:
            if hasattr(self, 'system_branch_mapping') and self.system_branch_mapping:
                branch_mapping = self.system_branch_mapping
            else:
                branch_mapping = BRAND_TO_BRANCH_MAP
            
            for brand_name, brand_info in branch_mapping.items():
                if isinstance(brand_info, dict) and "branch_id" in brand_info:
                    if str(brand_info["branch_id"]) == str(branch_id):
                        return brand_name
                elif isinstance(brand_info, int):
                    if str(brand_info) == str(branch_id):
                        return brand_name
            
            logger.warning(f"⚠️ Brand name not found for branch ID {branch_id} in {self.system_name} system, using branch ID as fallback")
            return f"Branch_{branch_id}"
            
        except Exception as e:
            logger.error(f"❌ Error getting brand name for branch {branch_id}: {str(e)}")
            return f"Branch_{branch_id}"

    def _create_folders(self, report_type: str, report_date: str, brand_name: str) -> str:
        """Create folder structure: reports > Report Type > Date > Brand Name"""
        try:
            base_folder = "reports"
            
            if report_type == "bank":
                report_type_folder = "Bank Report"
            elif report_type == "expenses":
                report_type_folder = "Expenses Report"
            elif report_type == "transaction":
                report_type_folder = "Transaction List"
            else:
                report_type_folder = report_type.title()
            
            date_folder = report_date
            brand_folder = brand_name
            
            full_path = os.path.join(base_folder, report_type_folder, date_folder, brand_folder)
            
            os.makedirs(full_path, exist_ok=True)
            
            return full_path
            
        except Exception as e:
            logger.error(f"❌ Error creating folder structure: {str(e)}")
            fallback_path = os.path.join("reports", report_type, report_date)
            os.makedirs(fallback_path, exist_ok=True)
            return fallback_path
    
    def _create_payment_listing_folders(self, brand_name: str, workflow_type: str, report_date: str) -> str:
        """Create Payment Listing folder structure: reports/Payment Listing/{Currency}/{Brand}/{Team Currency|USD}/
        
        Args:
            brand_name: Brand short name (e.g., "GT", "N8Y")
            workflow_type: "team" or "usd"
            report_date: Report date (not used in path, kept for compatibility)
        """
        try:
            from config import BRAND_TO_CURRENCY_MAP, PAYMENT_LISTING_BASE_DIR
            
            # Get brand's currency (e.g., "THB", "VND")
            brand_currency = BRAND_TO_CURRENCY_MAP.get(brand_name, "THB")
            
            # Determine subfolder based on workflow type
            if workflow_type == "team":
                subfolder = "Team Currency"
            else:  # usd
                subfolder = "USD"
            
            # Build path: reports/Payment Listing/{Currency}/{Brand}/{Subfolder}/
            full_path = os.path.join(PAYMENT_LISTING_BASE_DIR, brand_currency, brand_name, subfolder)
            
            os.makedirs(full_path, exist_ok=True)
            
            logger.debug(f"📁 Created Payment Listing folder: {full_path}")
            return full_path
            
        except Exception as e:
            logger.error(f"❌ Error creating Payment Listing folder structure: {str(e)}")
            # Fallback to simple structure
            fallback_path = os.path.join("reports", "Payment Listing", brand_name)
            os.makedirs(fallback_path, exist_ok=True)
            return fallback_path

    async def _save_csv(self, data: list, file_path: str) -> bool:
        """Save data as CSV file"""
        try:
            if not data:
                logger.info("📝 Creating empty CSV file with headers only")
                with open(file_path, 'w', newline='', encoding='utf-8-sig') as csvfile:
                    writer = csv.writer(csvfile)
                    writer.writerow(['No data available for this date'])
                logger.info(f"✅ Empty CSV file created: {file_path}")
                return True
            
            normalized_data = []
            for record in data:
                if isinstance(record, dict):
                    normalized_data.append(record)
                else:
                    if hasattr(record, '__dict__'):
                        normalized_data.append(record.__dict__)
                    else:
                        normalized_data.append({'data': str(record)})
            
            if not normalized_data:
                logger.error("❌ No valid data to save after normalization")
                return False
            
            fieldnames = list(normalized_data[0].keys()) if normalized_data else []
            
            for record in normalized_data:
                for field in fieldnames:
                    if field not in record:
                        record[field] = ""
            
            with open(file_path, 'w', newline='', encoding='utf-8-sig') as csvfile:
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(normalized_data)
            
            logger.info(f"✅ CSV file saved successfully: {file_path}")
            return True
            
        except Exception as e:
            logger.error(f"❌ Error saving CSV file {file_path}: {str(e)}")
            return False
    
    def _verify_brand_and_date(self, df: pd.DataFrame, id_column: str, expected_brand: str, report_date: str = None) -> bool:
        """Verify that transaction IDs start with the correct brand prefix (brand verification only)"""
        try:
            # Special exception cases where brand name differs from transaction ID prefix
            exception_cases = {
                "GM": "GJM"   # GM brand uses GJM prefix in transaction IDs
            }
            
            # Check if this is a known exception case
            expected_brand_upper = expected_brand.upper().strip()
            if expected_brand_upper in exception_cases:
                brand_code = exception_cases[expected_brand_upper]
            else:
                # Remove spaces from brand name (transaction IDs don't have spaces)
                # e.g., "A8T 2" becomes "A8T2" for verification
                brand_code = expected_brand_upper.replace(" ", "")
            
            sample_size = min(10, len(df))
            matches = 0
            
            for idx in range(sample_size):
                transaction_id = str(df.iloc[idx][id_column]).upper().strip()
                # Check if transaction ID starts with the brand code
                if transaction_id.startswith(brand_code):
                    matches += 1
            
            # Require at least 80% of samples to match
            match_rate = matches / sample_size if sample_size > 0 else 0
            
            if match_rate >= 0.8:
                logger.info(f"✅ Brand verification passed: {brand_code} ({match_rate*100:.0f}% match)")
                return True
            else:
                logger.error(f"❌ Brand verification failed: Expected brand prefix {brand_code}, only {match_rate*100:.0f}% matched")
                return False
            
        except Exception as e:
            logger.error(f"❌ Error verifying brand: {e}")
            return False

