#!/usr/bin/env python3
"""
Gemini Document Classifier - Main Entry Point

This script serves as the main entry point for the Gemini-centric document
classification system with RAG/CAG, Solana blockchain audit, and ElevenLabs TTS.
"""
import sys
from pathlib import Path

# Add src to path
sys.path.insert(0, str(Path(__file__).parent / 'src'))

from src.ui.app import run_server

if __name__ == '__main__':
    # Run Flask server (using port 5005 to avoid macOS AirPlay on 5000)
    run_server(host='0.0.0.0', port=5005, debug=True)
