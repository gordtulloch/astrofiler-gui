#!/bin/bash
# AstroFiler Desktop Launcher for macOS
# This script launches AstroFiler from any location

# Get the directory where this script is located and go to parent
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Change to the AstroFiler directory (parent of install folder)
cd "$SCRIPT_DIR/.."

# Check if virtual environment exists
if [ ! -f ".venv/bin/activate" ]; then
    # Show error dialog on macOS
    osascript -e 'tell application "System Events" to display dialog "AstroFiler virtual environment not found. Please run install_macos.sh first to set up AstroFiler." with title "AstroFiler Error" buttons {"OK"} default button "OK"'
    exit 1
fi

# Activate virtual environment
echo "$(date '+%Y-%m-%d %H:%M:%S') - launch_astrofiler_macos.sh - INFO - Starting AstroFiler application via launch script" >> astrofiler.log
source .venv/bin/activate
if [ $? -ne 0 ]; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') - launch_astrofiler_macos.sh - ERROR - Failed to activate virtual environment" >> astrofiler.log
    osascript -e 'tell application "System Events" to display dialog "Failed to activate virtual environment." with title "AstroFiler Error" buttons {"OK"} default button "OK"'
    exit 1
fi

# Run AstroFiler
python astrofiler.py

# If AstroFiler exits with an error, show the error
if [ $? -ne 0 ]; then
    osascript -e 'tell application "System Events" to display dialog "AstroFiler exited with an error. Check the terminal for details." with title "AstroFiler Error" buttons {"OK"} default button "OK"'
fi
