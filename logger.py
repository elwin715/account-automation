import atexit
import logging
import logging.handlers
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

def restart_logging_on_error(bot_number=None, workflow_type=None) -> logging.Logger | None:
    """
    Tear down the current singleton and build a fresh one.
    Call this only when a *system-level* error (e.g., OSError/IOError while
    flushing or writing) makes the existing handlers unreliable.
    """
    try:
        # 1) Clear the instance for this bot — the next call to Logger() will rebuild it
        instance_key = f"{workflow_type}_{bot_number}" if bot_number else "default"
        if instance_key in Logger._instances:
            del Logger._instances[instance_key]

        # 2) Re-instantiate and return a working logger
        logger = Logger(bot_number=bot_number, workflow_type=workflow_type).get_logger()
        logger.info("Logging restarted after system error")
        return logger
    except Exception as e:             # noqa: BLE001
        # Absolute last-chance fallback
        print(f"[FATAL] Failed to restart logging: {e}", file=sys.stderr)
        return None

class ANSIFilter(logging.Filter):
    """Filter that automatically strips ANSI color codes from log messages."""
    
    def __init__(self):
        super().__init__()
        # ANSI escape sequence pattern
        self.ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    
    def filter(self, record):
        # Strip ANSI codes from the message
        if hasattr(record, 'msg') and isinstance(record.msg, str):
            record.msg = self.ansi_escape.sub('', record.msg)
        
        # Also strip from args if they exist
        if hasattr(record, 'args') and record.args:
            cleaned_args = []
            for arg in record.args:
                if isinstance(arg, str):
                    cleaned_args.append(self.ansi_escape.sub('', arg))
                else:
                    cleaned_args.append(arg)
            record.args = tuple(cleaned_args)
        
        return True

class ColorlessFormatter(logging.Formatter):
    """Custom formatter with additional ANSI code cleanup."""
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # ANSI escape sequence pattern
        self.ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    
    def format(self, record):
        # Format the record normally
        formatted = super().format(record)
        
        # Strip any remaining ANSI codes from the final formatted string
        return self.ansi_escape.sub('', formatted)

class DailyRotatingFileHandler(logging.handlers.TimedRotatingFileHandler):
    """
    Daily log file handler that guarantees the live (current) log file name
    always uses today's date: `{YYYYMMDD}_bot_{N}.log` or `{YYYYMMDD}.log`.

    Standard TimedRotatingFileHandler only renames the rotated backup file,
    which causes the live file to keep its original (start-day) name forever.
    This subclass updates baseFilename at every rollover so a new day always
    opens a new, correctly-named file without requiring a process restart.
    """

    def __init__(self, log_dir, bot_number=None, encoding='utf-8'):
        self._log_dir = Path(log_dir)
        self._bot_number = bot_number
        initial_file = self._build_filename()
        super().__init__(
            filename=str(initial_file),
            when='midnight',
            interval=1,
            backupCount=0,
            encoding=encoding,
        )

    def _build_filename(self):
        today = datetime.now().strftime('%Y%m%d')
        if self._bot_number:
            return self._log_dir / f"{today}_bot_{self._bot_number}.log"
        return self._log_dir / f"{today}.log"

    def doRollover(self):
        try:
            if self.stream:
                self.stream.close()
                self.stream = None
        except Exception:
            pass

        new_filename = self._build_filename()
        self.baseFilename = str(new_filename)

        current_time = int(time.time())
        self.rolloverAt = self.computeRollover(current_time)

        if not self.delay:
            self.stream = self._open()


class NoisePatternFilter(logging.Filter):
    """
    Drops idle-cycle 'zero-count' polling messages from the log file so the
    file stays signal-heavy. Attached ONLY to the file handler; the console
    handler keeps receiving everything for live debugging.

    Only messages that clearly carry no useful signal are dropped. Messages
    that include real counts (e.g. "Found 33 checked brands") are preserved.
    """

    _PATTERNS = (
        re.compile(r"Found 0 .*brands"),
        re.compile(r"Total found 0 .*brands"),
        re.compile(r"Found 0 assigned brands"),
    )

    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        for pattern in self._PATTERNS:
            if pattern.search(msg):
                return False
        return True


class SafeStreamHandler(logging.StreamHandler):
    """Stream handler that gracefully handles flush errors."""
    
    def emit(self, record):
        try:
            super().emit(record)
        except (OSError, IOError) as e:
            # Silently ignore flush errors - don't print to avoid recursion
            restart_logging_on_error()

            try:
                print(f"[SafeStreamHandler] Recovered from stream error: {e}",
                      file=sys.stderr)
            except Exception:
                pass
        except Exception:
            # Handle any other unexpected errors
            pass
    
    def flush(self):
        try:
            if self.stream and hasattr(self.stream, 'flush'):
                self.stream.flush()
        except (OSError, IOError):
            # Silently ignore flush errors
            pass
        except Exception:
            pass

class BotFilter(logging.Filter):
    """Add bot identifier to log records"""
    def __init__(self, bot_number=None, workflow_type=None):
        super().__init__()
        self.bot_number = bot_number
        self.workflow_type = workflow_type
    
    def filter(self, record):
        if self.bot_number:
            record.bot_id = f"[Bot {self.bot_number}]"
        else:
            record.bot_id = ""
        if self.workflow_type:
            record.workflow = f"[{self.workflow_type.upper()}]"
        else:
            record.workflow = ""
        return True

class Logger:
    """
    Thread-safe singleton logger with proper resource management and ANSI color handling.
    Supports bot-specific log files.
    
    Usage:
    ```python
    logger = Logger().get_logger()
    logger.info("This is a log entry.")
    
    # With bot number:
    logger = Logger(log_path, bot_number=1, workflow_type='daily').get_logger()
    ```
    """
    _instances = {}
    _lock = threading.Lock()

    def __new__(cls, log_path='Logs', bot_number=None, workflow_type=None):
        # Create unique key for this bot
        instance_key = f"{workflow_type}_{bot_number}" if bot_number else "default"
        
        if instance_key not in cls._instances:
            with cls._lock:
                if instance_key not in cls._instances:
                    instance = super(Logger, cls).__new__(cls)
                    instance._initialized = False
                    cls._instances[instance_key] = instance
        return cls._instances[instance_key]

    def __init__(self, log_path='Logs', bot_number=None, workflow_type=None):
        if not self._initialized:
            with self._lock:
                if not self._initialized:
                    self.log_path = Path(log_path).resolve()
                    self.log_path.mkdir(parents=True, exist_ok=True)
                    self.bot_number = bot_number
                    self.workflow_type = workflow_type
                    
                    self.logger = logging.getLogger(f"AppLogger_{bot_number}" if bot_number else "AppLogger")
                    self.logger.setLevel(logging.DEBUG)
                    
                    # Add ANSI filter to automatically strip color codes
                    ansi_filter = ANSIFilter()
                    self.logger.addFilter(ansi_filter)
                    
                    # Add bot identifier filter
                    bot_filter = BotFilter(bot_number=bot_number, workflow_type=workflow_type)
                    self.logger.addFilter(bot_filter)
                    
                    self.file_handler = None
                    self.console_handler = None
                    
                    # Register cleanup on exit
                    atexit.register(self._cleanup_handlers)
                    
                    self._set_handler()

                    self.logger.cycle_separator = self._cycle_separator

                    self._initialized = True

    def _cycle_separator(self, label=None):
        """Emit a visual separator between polling cycles.

        Prints a row of '-' at INFO level so it reaches the daily log file.
        Safe to call frequently; wrapped in try/except so a logging failure
        can never interrupt the monitoring loop.
        """
        try:
            line = "-" * 80
            if label:
                line = f"{line} {label}"
            self.logger.info(line)
        except Exception:
            pass

    def _set_handler(self):
        """Set up file and console handlers with proper error handling."""
        try:
            # Close and remove existing handlers safely
            self._cleanup_handlers()

            # Create DailyRotatingFileHandler that auto-switches the live
            # file name at midnight to `{YYYYMMDD_today}_bot_{N}.log`.
            try:
                self.file_handler = DailyRotatingFileHandler(
                    log_dir=self.log_path,
                    bot_number=self.bot_number,
                    encoding='utf-8',
                )

                # Keep the log file signal-heavy:
                #   - Only INFO and above go into the file (DEBUG stays on console).
                #   - NoisePatternFilter drops zero-count idle polling messages.
                self.file_handler.setLevel(logging.INFO)
                self.file_handler.addFilter(NoisePatternFilter())

                # Use color-stripping formatter for file output with bot identifier
                file_formatter = ColorlessFormatter("[%(asctime)s] [%(levelname)s] %(bot_id)s %(workflow)s - %(message)s")
                self.file_handler.setFormatter(file_formatter)
                self.logger.addHandler(self.file_handler)

            except (OSError, IOError) as e:
                print(f"Warning: Could not create file handler: {e}")
            
            # Create safe console handler
            try:
                self.console_handler = SafeStreamHandler(sys.stdout)
                # Use color-stripping formatter for console too with bot identifier
                console_formatter = ColorlessFormatter("[%(asctime)s] [%(levelname)s] %(bot_id)s %(workflow)s - %(message)s")
                self.console_handler.setFormatter(console_formatter)
                self.logger.addHandler(self.console_handler)
                
            except Exception as e:
                print(f"Warning: Could not create console handler: {e}")

        except Exception as e:
            print(f"Error in _set_handler: {e}")

    def _cleanup_handlers(self):
        """Safely close and remove all handlers."""
        try:
            # Remove all handlers and close file handlers
            for handler in self.logger.handlers[:]:
                try:
                    self.logger.removeHandler(handler)
                    if isinstance(handler, logging.FileHandler):
                        handler.close()
                    elif hasattr(handler, 'flush'):
                        # Try to flush other handlers safely
                        try:
                            handler.flush()
                        except:
                            pass
                except Exception as e:
                    # Continue cleanup even if individual handler fails
                    pass
            
            # Reset handler references
            self.file_handler = None
            self.console_handler = None
            
        except Exception as e:
            # Don't print error to avoid potential recursion
            pass

    def get_logger(self):
        """Get the logger instance."""
        try:
            return self.logger
        except Exception:
            # Return a basic logger as fallback
            return self._get_fallback_logger()

    def _get_fallback_logger(self):
        """Create a minimal fallback logger that won't fail."""
        try:
            fallback_logger = logging.getLogger("fallback")
            if not fallback_logger.handlers:
                # Use safe handler even for fallback
                safe_handler = SafeStreamHandler(sys.stdout)
                safe_formatter = ColorlessFormatter("[FALLBACK] %(message)s")
                safe_handler.setFormatter(safe_formatter)
                fallback_logger.addHandler(safe_handler)
                fallback_logger.setLevel(logging.INFO)
            return fallback_logger
        except Exception:
            # Last resort - return logger with no handlers
            return logging.getLogger("emergency")

    def __del__(self):
        """Cleanup when instance is destroyed."""
        try:
            self._cleanup_handlers()
        except:
            pass


class _ActiveLoggerProxy:
    """
    Lazy proxy that forwards every logging call to whichever bot-specific
    logger is currently active (i.e. the Logger instance created with a
    bot_number in main.py).

    Modules like download_report.py and google_sheets_uploader.py create
    their logger at *import time*, before main.py has set up the bot logger.
    By using this proxy instead of a direct Logger reference, their log
    records are forwarded at *call time* to the correct bot logger — so all
    detail appears in `YYYYMMDD_bot_N.log` alongside the orchestration logs.

    Falls back to the default (no-bot) Logger if no bot-specific instance
    has been created yet (e.g. when a module is run standalone).

    Usage (one line change per module):
        logger = _ActiveLoggerProxy(log_path)
    All existing logger.info / logger.error / logger.warning / etc. calls
    continue to work without any other changes.
    """

    def __init__(self, log_path: str):
        self._log_path = log_path

    def _resolve(self):
        """Return the active bot logger, or the default if none exists."""
        for key, instance in Logger._instances.items():
            if key != "default" and hasattr(instance, 'logger'):
                return instance.logger
        return Logger(self._log_path).get_logger()

    def debug(self, msg, *args, **kwargs):
        self._resolve().debug(msg, *args, **kwargs)

    def info(self, msg, *args, **kwargs):
        self._resolve().info(msg, *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        self._resolve().warning(msg, *args, **kwargs)

    def error(self, msg, *args, **kwargs):
        self._resolve().error(msg, *args, **kwargs)

    def exception(self, msg, *args, **kwargs):
        self._resolve().exception(msg, *args, **kwargs)

    def critical(self, msg, *args, **kwargs):
        self._resolve().critical(msg, *args, **kwargs)

    def log(self, level, msg, *args, **kwargs):
        self._resolve().log(level, msg, *args, **kwargs)

    def isEnabledFor(self, level):
        return self._resolve().isEnabledFor(level)

    def getEffectiveLevel(self):
        return self._resolve().getEffectiveLevel()
