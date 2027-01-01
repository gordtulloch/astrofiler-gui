#!/bin/bash
# AstroFiler Desktop Launcher for Linux
# This script launches AstroFiler from any location

# Get the directory where this script is located and go to parent
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Change to the AstroFiler directory (parent of install folder)
cd "$SCRIPT_DIR/.."

# Verify we're in the right directory
if [ ! -f "astrofiler.py" ]; then
    echo "Error: Could not find astrofiler.py in the expected location."
    echo "Current directory: $(pwd)"
    echo "Script directory: $SCRIPT_DIR"
    read -p "Press Enter to exit..."
    exit 1
fi

# Check if virtual environment exists
if [ ! -f ".venv/bin/activate" ]; then
    echo "Error: AstroFiler virtual environment not found."
    echo "Please run install.sh first to set up AstroFiler."
    echo
    read -p "Press Enter to exit..."
    exit 1
fi

echo "Starting AstroFiler..."
echo "$(date '+%Y-%m-%d %H:%M:%S') - launch_astrofiler.sh - INFO - Starting AstroFiler application via launch script" >> astrofiler.log

# Activate virtual environment
source .venv/bin/activate
if [ $? -ne 0 ]; then
    echo "Error: Failed to activate virtual environment."
    echo "$(date '+%Y-%m-%d %H:%M:%S') - launch_astrofiler.sh - ERROR - Failed to activate virtual environment" >> astrofiler.log
    read -p "Press Enter to exit..."
    exit 1
fi

# Run AstroFiler
python astrofiler.py

# If AstroFiler exits with an error, show the error
if [ $? -ne 0 ]; then
    echo
    echo "AstroFiler exited with an error."
    echo "Error code: $?"
    read -p "Press Enter to exit..."
fi
