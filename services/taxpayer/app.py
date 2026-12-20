from pathlib import Path

from fastapi.staticfiles import StaticFiles

from filewize.api import app

app.mount("/", StaticFiles(directory=Path(__file__).parent / "ui", html=True), name="taxpayer-ui")
