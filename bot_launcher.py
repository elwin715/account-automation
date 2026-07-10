import sys
import os
import subprocess
import time
from typing import Dict, Any, List

from logger import Logger
from config import (
    LOGS_DIR,
    read_bot_status_sheet
)

log_path = LOGS_DIR
logger = Logger(log_path, bot_number=None, workflow_type="launcher").get_logger()




def encode_assignments_for_cli(assignments: List[Dict[str, Any]]) -> str:
    """Encode assignments as CLI argument
    
    Examples:
        [{"currency": "THB", "split": "THB-1", "amount": 16}] -> "THB-1:16"
        [{"currency": "MYR", "split": "MYR-1"}] -> "MYR-1"
        Multiple: "THB-1:16|THB-2:16" or "MYR-1|PHP-1|BDT-1"
    """
    encoded = []
    for assignment in assignments:
        split = assignment["split"]
        if "amount" in assignment:
            # Has amount -> include it (e.g., "THB-1:16")
            encoded.append(f"{split}:{assignment['amount']}")
        else:
            # No amount -> split only (e.g., "MYR-1")
            encoded.append(split)
    return "|".join(encoded)


def launch_bot_worker(bot_number: int, workflow: str = "daily"):
    """Launch a single bot worker in a new window
    
    Bot will read its assignments from BOT STATUS sheet at runtime
    """
    
    script_dir = os.path.dirname(os.path.abspath(__file__))
    main_py = os.path.join(script_dir, "main.py")
    
    cmd = [
        sys.executable,
        main_py,
        "--workflow", workflow,
        "--bot-number", str(bot_number)
    ]
    
    # Assignments are now read from BOT STATUS sheet by main.py
    # No need to pass them via CLI arguments (always in sync with sheet)
    
    # Credentials are now read from config.py via get_bot_account(bot_number)
    # No need to pass them via CLI arguments (more secure)
    
    # Determine window title
    if workflow == "expenses":
        window_title = f"ACC Expenses Bot {bot_number}"
    else:
        window_title = f"ACC Daily Bot {bot_number}"
    
    # Launch in new window (Windows)
    import platform
    if platform.system() == "Windows":
        # Use a persistent batch file name (reusable across runs)
        bat_filename = f"run_bot_{bot_number}.bat"
        bat_path = os.path.join(script_dir, bat_filename)
        
        # Create/overwrite the batch file
        with open(bat_path, 'w') as bat_file:
            bat_file.write('@echo off\n')
            bat_file.write(f'TITLE {window_title}\n')
            bat_file.write('REM Set the path to your Python interpreter and script\n')
            
            # Set SCRIPT_PATH to main.py
            bat_file.write(f'set SCRIPT_PATH={main_py}\n')
            
            # Build command line arguments (excluding python and script path)
            # In batch files, ^ is the escape character for special characters like |, &, etc.
            escaped_args = []
            for arg in cmd[2:]:  # Skip 'python' and 'main.py' from cmd list
                # Escape special batch file characters
                escaped_arg = arg.replace('^', '^^').replace('|', '^|').replace('&', '^&').replace('<', '^<').replace('>', '^>')
                # Wrap in quotes if it contains spaces
                if ' ' in escaped_arg:
                    escaped_args.append(f'"{escaped_arg}"')
                else:
                    escaped_args.append(escaped_arg)
            
            args_str = ' '.join(escaped_args)
            bat_file.write(f'python "%SCRIPT_PATH%" {args_str}\n')
            bat_file.write('TIMEOUT /T 21600\n')
        
        # Launch the batch file in a new console
        process = subprocess.Popen(
            ['cmd', '/c', 'start', 'cmd', '/k', bat_path],
            cwd=script_dir
        )
    else:
        # For non-Windows, just run in background
        process = subprocess.Popen(cmd)
    
    logger.info(f"✅ Launched Bot {bot_number} ({window_title}) (PID: {process.pid if hasattr(process, 'pid') else 'N/A'})")
    return process

def run_master_orchestrator():
    """Master orchestrator mode: Read BOT STATUS and launch all bots (1-5)"""
    logger.info("🎯 Running in MASTER ORCHESTRATOR mode")
    logger.info("=" * 80)
    
    # Initialize service account manager
    from service_account_manager import initialize_service_account_manager
    initialize_service_account_manager()
    
    # Step 1: Read BOT STATUS sheet for Bots 1-4 (daily workflow with currency splits)
    logger.info("📊 Reading BOT STATUS sheet for daily workflow bots (1-4)...")
    bot_assignments_map = {}  # bot_number -> assignments
    for bot_num in range(1, 5):  # Bots 1-4
        assignments = read_bot_status_sheet(bot_num)
        if assignments:
            bot_assignments_map[bot_num] = assignments
            logger.info(f"   ✅ Bot {bot_num}: {len(assignments)} currency-splits assigned")
            for assignment in assignments:
                if "amount" in assignment:
                    logger.info(f"      - {assignment['split']} (amount: {assignment['amount']})")
                else:
                    logger.info(f"      - {assignment['split']} (all brands)")
    
    if not bot_assignments_map:
        logger.error("❌ No bot assignments found in BOT STATUS sheet")
        sys.exit(1)
    
    # Step 2: Launch Bots 1-4 (daily workflow) with their assignment rules
    logger.info("=" * 80)
    logger.info(f"🚀 Launching {len(bot_assignments_map)} daily workflow bots...")
    logger.info("=" * 80)
    
    processes = []
    for bot_num, assignments in bot_assignments_map.items():
        # Log assignments for visibility (bot will read from sheet at runtime)
        assignments_str = encode_assignments_for_cli(assignments)
        logger.info(f"🚀 Launching Daily Bot {bot_num} (assignments from BOT STATUS: {assignments_str})")
        
        process = launch_bot_worker(bot_num, workflow="daily")
        processes.append((bot_num, process))
        
        # Stagger launches to reduce initial collisions
        if bot_num < 4:
            logger.info(f"⏳ Waiting 10 seconds before launching next bot...")
            time.sleep(10)
    
    # Step 3: Launch Bot 5 (expenses workflow - no assignments needed)
    logger.info("⏳ Waiting 10 seconds before launching expenses bot...")
    time.sleep(10)
    
    logger.info("=" * 80)
    logger.info(f"🚀 Launching Bot 5 (Expenses workflow)...")
    logger.info("=" * 80)
    
    process = launch_bot_worker(5, workflow="expenses")
    processes.append((5, process))
    
    logger.info("=" * 80)
    logger.info(f"✅ Successfully launched {len(processes)} bots!")
    logger.info(f"   - Bots 1-4: Daily workflow with currency splits")
    logger.info(f"   - Bot 5: Expenses workflow (all expenses brands)")
    logger.info("ℹ️ Each bot is running in its own window with continuous monitoring.")
    logger.info("ℹ️ Master orchestrator will now exit. Check individual bot windows for progress.")
    logger.info("=" * 80)

def main():
    """Main entry point for bot launcher - runs orchestrator mode only"""
    run_master_orchestrator()


if __name__ == "__main__":
    main()

