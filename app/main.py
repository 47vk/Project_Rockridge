"""Entry point for the server:  python -m uvicorn app.main:app"""
from .application import create_app

app = create_app()
